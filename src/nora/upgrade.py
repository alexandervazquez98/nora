"""`nora upgrade` engine — issue #60 / PR-2 of #60 umbrella (RFC #60).

Automates the operator-facing upgrade procedure documented in
``OPERATIONS.md`` § Update procedure. Mirrors the phases the
shell procedure does by hand, plus a pre-flight backup and a
post-upgrade smoke test, so a wedged ``nora upgrade`` is recoverable
via automatic rollback.

Public surface (consumed by ``src/nora/__main__.py::_dispatch_upgrade``):

* Exceptions: ``UpgradeError``, ``PreFlightError``, ``BackupError``,
  ``UpgradeFailed``, ``SmokeFailed``.
* Result dataclasses: ``PreFlightResult``, ``UpgradeResult``.
* Engine functions: ``preflight``, ``create_backup``, ``restore_backup``,
  ``run_upgrade``, ``verify_install_smoke``.

Design invariants (frozen in
``odd/tasks/installer-upgrade-and-doctor.md``):

* **D2** — backup lives at ``/var/lib/nora/upgrades/<timestamp>/``,
  root-owned ``0700``, persistent across upgrades.
* **D3** — rollback is automatic on phase failure; operator-initiated
  downgrade to a prior version is manual
  (``nora upgrade --ref <known-good-sha>``).
* **D8** — arg pattern mirrors ``nora prompt sync`` (sub-command +
  argparse + explicit exit codes 0/1/2).
* **D9** — headless-only; ``--json`` for machine consumers, no TUI.

Process model:

* Every subprocess call goes through the ``runner=`` injection seam
  with default ``subprocess.run``. Tests stub ``runner`` with a
  ``MagicMock`` so the engine runs without shelling out.
* Subprocess argv lists are constructed explicitly — never
  ``shell=True``.
* Path composition uses ``pathlib.Path``; never string concatenation.

Smoke test integration:

* ``scripts/verify-install.sh --json --strict`` is the same engine
  ``nora doctor`` (PR-3) will reuse. ``run_upgrade`` calls it after
  the upgrade so a FAIL/WARN in the smoke report triggers rollback.
"""

from __future__ import annotations

import fcntl
import json
import logging
import os
import shlex
import shutil
import signal
import subprocess
import sys
import threading
import time
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass, field
from functools import partial
from pathlib import Path
from typing import IO, Any, Final

logger = logging.getLogger("nora.upgrade")

# Type alias for the subprocess injection seam. Matches
# ``subprocess.run``'s public signature; tests can stub with a
# ``MagicMock`` returning ``subprocess.CompletedProcess`` instances.
Runner = Callable[..., subprocess.CompletedProcess[str]]

# Phase names appear in ``UpgradeResult.phases_completed`` and in the
# ``UpgradeFailed.phase`` payload. Keep them stable — operators grep
# the audit log for these strings.
PHASE_PREFLIGHT: Final[str] = "preflight"
PHASE_BACKUP: Final[str] = "backup"
PHASE_CHECKOUT: Final[str] = "git_checkout"
PHASE_UV_SYNC: Final[str] = "uv_sync"
PHASE_SIGN_CATALOG: Final[str] = "sign_catalog"
PHASE_RESTART: Final[str] = "systemctl_restart"
PHASE_SMOKE: Final[str] = "verify_install_smoke"

# Signals that end a session: Ctrl-C, a dropped SSH connection, `kill`.
SESSION_SIGNALS: Final = (signal.SIGINT, signal.SIGHUP, signal.SIGTERM)

UV_SYNC: Final[list[str]] = ["uv", "sync", "--frozen"]
RESTART: Final[list[str]] = ["systemctl", "restart", "nora-mcp"]

# Refs that exist only while an upgrade is unfinished. They let a retry
# after a crash continue, and still roll back to the original version.
UPGRADE_FROM: Final[str] = "refs/nora/upgrade-from"
UPGRADE_TO: Final[str] = "refs/nora/upgrade-to"
UPGRADE_AT: Final[str] = "refs/nora/upgrade-at"  # HEAD when the last attempt began

# How long a git command that outlived a crash may still hold the index.
INDEX_LOCK_WAIT_SECONDS: float = 10.0


# ---------------------------------------------------------------------------
# Exceptions
# ---------------------------------------------------------------------------


class UpgradeError(Exception):
    """Base class for every ``nora upgrade`` failure.

    Catch this in the dispatcher if you want a single try/except that
    covers every error class below. Catch the more specific subclasses
    when you need to differentiate (e.g. smoke failures carry the full
    report; backup failures carry no backup path).
    """


class PreFlightError(UpgradeError):
    """Pre-flight could not resolve the target ref.

    Carries the failing command's stderr in the message so the
    operator can grep the audit log for the original failure (e.g.
    ambiguous ref, branch missing from ``origin``).
    """


class BackupError(UpgradeError):
    """Backup creation or restore failed.

    Distinguishes from ``UpgradeFailed`` because no automatic rollback
    is possible — the backup itself never landed on disk, so the
    dispatcher must surface the failure and let the operator intervene
    manually.
    """


class UpgradeFailed(UpgradeError):
    """A mutating phase failed; automatic rollback was attempted.

    Carries the failing phase name so the audit log can attribute the
    failure, and the backup path so the operator can inspect what was
    restored. ``backup_path`` is ``None`` when ``--no-backup`` was set;
    code and dependencies are rolled back anyway.
    """

    def __init__(self, phase: str, backup_path: Path | None, message: str) -> None:
        super().__init__(message)
        self.phase = phase
        self.backup_path = backup_path


class SmokeFailed(UpgradeError):
    """Post-upgrade smoke test reported a FAIL or WARN.

    Carries the parsed ``verify-install.sh --json`` report so the
    operator can drill into which check failed. The dispatcher
    triggers automatic rollback on this error.
    """

    def __init__(self, report: dict[str, Any], message: str) -> None:
        super().__init__(message)
        self.report = report


# ---------------------------------------------------------------------------
# Result dataclasses
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class PreFlightResult:
    """Outcome of ``preflight()``.

    ``noop=True`` means the resolved target SHA matches the live
    HEAD — no upgrade is required. ``current_sha`` is ``None`` only
    when the live repo has no commits yet (extremely rare; surfaces
    a no-op with ``reason="empty repository"``).
    """

    noop: bool
    current_sha: str | None
    target_sha: str | None
    reason: str | None = None


@dataclass(frozen=True)
class UpgradeResult:
    """Outcome of ``run_upgrade()``.

    ``phases_completed`` lists phase names in execution order up to and
    including the final successful phase. ``smoke_report`` is the parsed
    JSON from ``verify-install.sh --json`` on success, or ``None`` when
    the smoke phase itself did not run (e.g. dry-run, or a prior phase
    failed before the smoke test fired).

    ``phases_completed`` is a mutable list per spec; the dataclass is
    frozen so other fields cannot be reassigned, but Python allows
    ``list.append`` on a frozen-dataclass field — a documented soft
    convention violation.
    """

    preflight: PreFlightResult
    backup_path: Path | None
    phases_completed: list[str] = field(default_factory=list)
    final_sha: str = ""
    smoke_report: dict[str, Any] | None = None


# ---------------------------------------------------------------------------
# Helpers — subprocess plumbing with explicit argv, never shell=True.
# ---------------------------------------------------------------------------


_FailureRecord = subprocess.CompletedProcess[str] | subprocess.CalledProcessError


def _format_failure(args: list[str], completed: _FailureRecord) -> str:
    """Build a one-line failure message carrying the failing argv + stderr.

    Accepts either a ``CompletedProcess`` (when the caller already has
    the result) or a ``CalledProcessError`` (when ``check=True`` raised
    inside ``_run_or_raise``). Both expose ``.returncode`` and
    ``.stderr`` so the message format is identical.

    Operators grep the audit log for the failing command's stderr to
    diagnose. Including the argv list (already shell-safe because we
    never use ``shell=True``) avoids ambiguity when the same script is
    called multiple times in different phases.
    """
    argv_str = " ".join(shlex.quote(part) for part in args)
    stderr_text = completed.stderr or ""
    if isinstance(stderr_text, bytes):
        stderr_text = stderr_text.decode("utf-8", errors="replace")
    stderr_tail = stderr_text.strip().splitlines()
    stderr_summary = stderr_tail[-1] if stderr_tail else ""
    if stderr_summary:
        return f"command failed (rc={completed.returncode}): {argv_str} — {stderr_summary}"
    return f"command failed (rc={completed.returncode}): {argv_str}"


def _run_or_raise(
    runner: Runner,
    args: list[str],
    *,
    cwd: Path | None = None,
    env: dict[str, str] | None = None,
) -> subprocess.CompletedProcess[str]:
    """Run a subprocess via ``runner`` and let ``check=True`` raise on failure.

    ``subprocess.run`` with ``check=True`` already raises
    ``CalledProcessError`` on non-zero exit; callers translate that
    into a typed ``UpgradeError`` subclass so the dispatcher can react
    cleanly. A program that cannot be started (for example ``uv`` missing
    from root's ``PATH``) is reported the same way, with exit code 127.
    """
    logger.debug("running: %s (cwd=%s)", args, cwd)
    try:
        return runner(
            args,
            check=True,
            capture_output=True,
            text=True,
            cwd=str(cwd) if cwd is not None else None,
            env=env,
        )
    except OSError as exc:
        raise subprocess.CalledProcessError(127, args, stderr=str(exc)) from exc


# ---------------------------------------------------------------------------
# preflight
# ---------------------------------------------------------------------------


def preflight(
    *,
    prefix: Path,
    ref: str,
    runner: Runner = subprocess.run,
) -> PreFlightResult:
    """Fetch ``origin``, resolve ``ref`` and compare it with current HEAD.

    The fetch comes first: without it ``origin/main`` is whatever the last
    fetch saw, and a new release looks like "already at target". It only
    updates remote-tracking refs, so ``--check-only`` and ``--dry-run``
    run it too.

    Then runs ``git rev-parse`` inside ``<prefix>``:

    * ``git rev-parse --verify <ref>^{commit}`` — resolves the ref to a
      full SHA, trying ``origin/<ref>`` first. A non-zero exit (ambiguous, missing, etc.) raises
      ``PreFlightError`` carrying the git stderr.
    * ``git rev-parse HEAD`` — captures the live HEAD. Returns
      ``current_sha=None`` when HEAD is unborn (fresh clone, no commits
      yet); the result is still ``noop=False`` in that case so the
      operator can complete the first install via upgrade.

    ``noop=True`` is returned only when both SHAs are equal AND
    non-empty (a fresh-clone with no commits does NOT match the target),
    and no earlier upgrade was cut short: then HEAD may already be at the
    target without its dependencies, signatures or restart.
    """
    prefix_path = Path(prefix)
    if not prefix_path.is_dir():
        raise PreFlightError(
            f"preflight: prefix does not exist or is not a directory: {prefix_path}"
        )

    fetch_args = ["git", "fetch", "origin"]
    try:
        _run_or_raise(runner, fetch_args, cwd=prefix_path)
    except subprocess.CalledProcessError as exc:
        raise PreFlightError(
            f"preflight: cannot fetch origin — {_format_failure(fetch_args, exc)}"
        ) from exc

    # Resolve the target ref to a full SHA. `^{commit}` dereferences tags:
    # without it, `git rev-parse --verify v0.3.8` could return a tag-object
    # SHA, which would never match `git rev-parse HEAD`. A branch name means
    # the branch on origin; the local copy may be stale.
    remote_args = ["git", "rev-parse", "--verify", f"refs/remotes/origin/{ref}^{{commit}}"]
    verify_args = ["git", "rev-parse", "--verify", f"{ref}^{{commit}}"]
    try:
        target_sha = _run_or_raise(runner, remote_args, cwd=prefix_path).stdout.strip()
    except subprocess.CalledProcessError:
        target_sha = ""
    if not target_sha:
        try:
            target_sha = _run_or_raise(runner, verify_args, cwd=prefix_path).stdout.strip()
        except subprocess.CalledProcessError as exc:
            raise PreFlightError(
                f"preflight: cannot resolve ref {ref!r} — {_format_failure(verify_args, exc)}"
            ) from exc

    # Read current HEAD. An unborn HEAD (no commits yet) yields empty
    # stdout and rc=0; we surface that as `current_sha=None`.
    head_args = ["git", "rev-parse", "HEAD"]
    try:
        head_completed = _run_or_raise(runner, head_args, cwd=prefix_path)
    except subprocess.CalledProcessError as exc:
        raise PreFlightError(
            f"preflight: cannot read current HEAD — {_format_failure(head_args, exc)}"
        ) from exc
    head_raw = head_completed.stdout.strip()
    current_sha = head_raw or None

    if _unfinished_start(runner, prefix_path):
        return PreFlightResult(
            noop=False,
            current_sha=current_sha,
            target_sha=target_sha,
            reason="the previous upgrade did not finish",
        )

    if current_sha is not None and current_sha == target_sha:
        return PreFlightResult(
            noop=True,
            current_sha=current_sha,
            target_sha=target_sha,
            reason="already at target",
        )

    return PreFlightResult(
        noop=False,
        current_sha=current_sha,
        target_sha=target_sha,
    )


# ---------------------------------------------------------------------------
# create_backup / restore_backup
# ---------------------------------------------------------------------------


def _backup_source_paths(*, prefix: Path, config_dir: Path) -> dict[str, list[Path]]:
    """Resolve the file/dir inventory the backup copies.

    Centralised so ``create_backup`` and ``restore_backup`` agree on
    the layout. The keys are subdirectories under the backup root;
    the values are source paths relative to the operator's live
    install. A missing source path is logged and skipped — the
    installer phases are designed to be idempotent and tolerant of
    partial state, so a backup must round-trip cleanly regardless of
    which subdirectories exist at backup time.
    """
    config_path = Path(config_dir)
    data_path = Path(prefix) / "data"
    return {
        "etc": [
            config_path / "nora.env",
            config_path / "nora-mcp.env",
            config_path / "signing_key",
        ],
        "data": [
            data_path / "devices.yaml",
            data_path / "oid-catalogs",
        ],
    }


def _utc_timestamp() -> str:
    """UTC timestamp suitable for a backup directory name.

    ``%Y%m%dT%H%M%SZ`` (e.g. ``20260922T121530Z``) sorts
    lexicographically and is unambiguous about timezone. The
    filesystem-safe ``:`` from ISO 8601 is intentionally avoided.
    """
    from datetime import UTC, datetime

    return datetime.now(UTC).strftime("%Y%m%dT%H%M%SZ")


def _copy_one(runner: Runner, src: Path, dst: Path) -> None:
    """Copy a single file or directory tree via ``cp -a``.

    ``cp -a`` is archive mode (recursive, preserve attributes,
    don't follow symlinks-as-symlinks); it round-trips the
    ``signing_key`` and catalog directories bit-for-bit. We do NOT
    use ``shutil.copytree`` directly because tests inject a fake
    ``runner`` that records argv — going through ``cp`` keeps the
    recorded argv list human-readable and matches ``install.sh``.

    Raises ``BackupError`` on non-zero exit; carries the ``cp`` stderr
    so the operator sees the original failure (e.g. permission
    denied on a multi-tenant host).
    """
    args = ["cp", "-a", str(src), str(dst)]
    try:
        _run_or_raise(runner, args)
    except subprocess.CalledProcessError as exc:
        raise BackupError(_format_failure(args, exc)) from exc


def create_backup(
    *,
    prefix: Path,
    config_dir: Path,
    state_dir: Path,
    timestamp: str,
    backup_root: Path,
    dry_run: bool = False,
    runner: Runner = subprocess.run,
) -> Path:
    """Snapshot the operator-edited state of a NORA install.

    Copies:

    * ``<config_dir>/{nora.env, nora-mcp.env, signing_key}`` → ``<backup>/etc/``
    * ``<prefix>/data/{devices.yaml, oid-catalogs/}`` → ``<backup>/data/``

    into ``<backup_root>/<timestamp>/``. The backup directory is
    created ``0700`` (root-only); the ``install -d -m 0700`` argv is
    explicit (not implicit through ``cp``) so the mode is correct
    even when the first ``cp`` succeeds.

    Writes ``MANIFEST.txt`` with three lines:

    * ``current_sha=<HEAD at backup time>``
    * ``ref=<timestamp>`` — the timestamp doubles as the ref so the
      manifest self-identifies against its own directory name.
    * ``timestamp=<UTC timestamp>``

    ``state_dir`` is accepted in the signature for parity with
    ``install.sh`` but is intentionally NOT snapshotted — the
    interventions log is append-only and survives an upgrade by
    design. The parameter is part of the public API so future PRs
    can extend the backup coverage without changing call sites.

    Returns the resolved backup path. Raises ``BackupError`` on any
    I/O failure.
    """
    # ``state_dir`` is reserved for future backup coverage (currently
    # unused); silence the unused-argument linter without forcing a
    # refactor of every call site that already passes it for parity
    # with install.sh.
    _ = state_dir

    backup_root_path = Path(backup_root)
    backup_path = backup_root_path / timestamp

    if dry_run:
        sys_stderr = sys.stderr
        sys_stderr.write(f"[DRY-RUN] would create backup dir: {backup_path} (mode 0700)\n")
        sources = _backup_source_paths(prefix=prefix, config_dir=config_dir)
        for sub, paths in sources.items():
            for src in paths:
                sys_stderr.write(f"[DRY-RUN] would copy {src} -> {backup_path / sub / src.name}\n")
        # Materialise the dry-run manifest in memory (do NOT write
        # to disk — the operator hasn't approved the upgrade yet).
        sys_stderr.write(f"[DRY-RUN] would write {backup_path / 'MANIFEST.txt'}\n")
        return backup_path

    # Create the backup directory root with explicit mode 0700. We do
    # NOT use `mkdir(parents=True, mode=0o700)` on Python's pathlib
    # because it races with subsequent `cp -a` invocations under
    # umask 022 on some kernels — explicit `install -d -m 0700`
    # through the runner is portable and audited.
    mkdir_args = ["install", "-d", "-m", "0700", str(backup_path)]
    try:
        _run_or_raise(runner, mkdir_args)
    except subprocess.CalledProcessError as exc:
        raise BackupError(_format_failure(mkdir_args, exc)) from exc

    sources = _backup_source_paths(prefix=prefix, config_dir=config_dir)
    for sub, paths in sources.items():
        for src in paths:
            if not src.exists():
                logger.warning("backup: source missing, skipping: %s", src)
                continue
            sub_dst = backup_path / sub
            # Ensure the per-subdir exists (mode inherited from
            # backup_path's 0700).
            sub_mkdir_args = ["install", "-d", str(sub_dst)]
            try:
                _run_or_raise(runner, sub_mkdir_args)
            except subprocess.CalledProcessError as exc:
                raise BackupError(_format_failure(sub_mkdir_args, exc)) from exc
            _copy_one(runner, src, sub_dst / src.name)

    # Resolve current HEAD so the manifest records the SHA the
    # upgrade is about to replace.
    try:
        head_completed = _run_or_raise(runner, ["git", "rev-parse", "HEAD"], cwd=Path(prefix))
        current_sha = head_completed.stdout.strip() or "unknown"
    except subprocess.CalledProcessError as exc:
        logger.warning("backup: git rev-parse HEAD failed: %s", exc)
        current_sha = "unknown"

    # Write MANIFEST.txt directly (no `runner` round-trip — the file
    # is operator-facing and we want exact byte control).
    manifest_path = backup_path / "MANIFEST.txt"
    manifest_path.write_text(
        f"current_sha={current_sha}\nref={timestamp}\ntimestamp={timestamp}\n",
        encoding="utf-8",
    )
    # Manifest inherits operator-readable perms; the 0700 directory
    # mode already gates access to anyone but root.
    manifest_path.chmod(0o600)

    return backup_path


def _swap_names(path: Path) -> tuple[Path, Path]:
    """Names for the incoming and outgoing copy while ``path`` is replaced."""
    return path.with_name(f"{path.name}.nora-restore"), path.with_name(f"{path.name}.nora-old")


def _remove(path: Path) -> None:
    if path.is_dir() and not path.is_symlink():
        shutil.rmtree(path)
    else:
        path.unlink(missing_ok=True)


def _finish_interrupted_restore(prefix: Path, config_dir: Path) -> None:
    """Put back what a crash in ``restore_backup`` left under another name."""
    for paths in _backup_source_paths(prefix=prefix, config_dir=config_dir).values():
        for path in paths:
            staged, previous = _swap_names(path)
            if not os.path.lexists(path) and previous.exists():
                previous.rename(path)
            _remove(staged)
            _remove(previous)


def restore_backup(
    *,
    backup_path: Path,
    prefix: Path,
    config_dir: Path,
    dry_run: bool = False,
    runner: Runner = subprocess.run,
) -> None:
    """Reverse a ``create_backup`` copy: live tree ← backup tree.

    The source layout is the same dict as ``create_backup`` uses; we
    iterate it backwards so a missing source in the backup is logged
    and skipped rather than aborted (a partial backup from a half-
    finished install should still roll back what it has).

    Raises ``BackupError`` on any I/O failure. The dispatcher treats
    a restore failure as terminal — the operator must intervene
    manually because we have no further recovery the engine can take.
    """
    backup_root = Path(backup_path)
    if not backup_root.is_dir():
        raise BackupError(f"restore: backup path does not exist: {backup_root}")

    sources = _backup_source_paths(prefix=prefix, config_dir=config_dir)
    if dry_run:
        for sub, paths in sources.items():
            for src in paths:
                sys.stderr.write(
                    f"[DRY-RUN] would restore {backup_root / sub / src.name} -> {src}\n"
                )
        return

    for sub, paths in sources.items():
        for src in paths:
            backup_src = backup_root / sub / src.name
            if not backup_src.exists():
                logger.warning("restore: backup entry missing, skipping: %s", backup_src)
                continue
            # Only create a missing parent: GNU `install -d` resets the
            # mode of a directory that already exists (/etc/nora is 0750).
            if not src.parent.is_dir():
                parent_mkdir_args = ["install", "-d", str(src.parent)]
                try:
                    _run_or_raise(runner, parent_mkdir_args)
                except subprocess.CalledProcessError as exc:
                    raise BackupError(_format_failure(parent_mkdir_args, exc)) from exc
            # Copy next to the target first: if the disk is full, the live
            # file survives. Then swap, so a crash never leaves neither.
            staged, previous = _swap_names(src)
            _remove(staged)
            _copy_one(runner, backup_src, staged)
            if src.is_dir() and not src.is_symlink():
                _remove(previous)
                src.rename(previous)
                staged.rename(src)
                _remove(previous)
            else:
                staged.replace(src)


# ---------------------------------------------------------------------------
# run_upgrade
# ---------------------------------------------------------------------------


def _describe(exc: BaseException) -> str:
    """One-line reason for a failure, including the command's stderr."""
    if isinstance(exc, subprocess.CalledProcessError):
        return _format_failure(exc.cmd, exc)
    return str(exc) or type(exc).__name__


def _generated_changes(runner: Runner, prefix: Path) -> list[str]:
    """Tracked files with local changes that can be generated again.

    Signed catalogs differ from the repository because they carry the local
    key, and older releases ran a plain ``uv sync``, which can rewrite the
    lock. A catalog without a source file cannot be rebuilt, and sources
    are edited by hand, so neither is listed.
    """
    root = "data/oid-catalogs/"
    diff = _run_or_raise(
        runner,
        ["git", "diff", "--name-only", "-z", "--diff-filter=MDT", "HEAD", "--", root, "uv.lock"],
        cwd=prefix,
    )

    def is_generated(name: str) -> bool:
        if name == "uv.lock":
            return True
        source = Path(root, "sources", name.removeprefix(root)).with_suffix(".source.json")
        return name.endswith(".json") and (prefix / source).is_file()

    return [name for name in diff.stdout.split("\0") if name and is_generated(name)]


def _checkout(runner: Runner, prefix: Path, ref: str) -> None:
    """Check out ``ref``, discarding local changes to generated files only.

    Git keeps every other local edit, and refuses the checkout when the
    edit and ``ref`` touch the same file.
    """
    generated = _generated_changes(runner, prefix)
    if generated:
        _run_or_raise(runner, ["git", "checkout", "HEAD", "--", *generated], cwd=prefix)
    _run_or_raise(runner, ["git", "checkout", ref], cwd=prefix)


def _changed_paths(runner: Runner, prefix: Path, *args: str) -> list[str]:
    diff = _run_or_raise(
        runner, ["git", "diff", "--name-only", "--no-renames", "-z", *args, "--"], cwd=prefix
    )
    return [name for name in diff.stdout.split("\0") if name]


def _conflicting_edits(runner: Runner, prefix: Path, target_sha: str) -> list[str]:
    """Operator files that checking out ``target_sha`` would have to replace.

    Git refuses most of these, but silently deletes ignored files.
    """
    changed = set(_changed_paths(runner, prefix, "HEAD", target_sha))
    conflicts = changed.intersection(_changed_paths(runner, prefix, "HEAD"))
    conflicts.difference_update(_generated_changes(runner, prefix))
    for name in _changed_paths(runner, prefix, "--diff-filter=A", "HEAD", target_sha):
        path = prefix / name
        if path.is_dir() and not path.is_symlink():
            # A file replaces a directory: only the release's own files may go.
            inside = (str(p.relative_to(prefix)) for p in path.rglob("*") if not p.is_dir())
            conflicts.update(p for p in inside if p not in changed)
        elif os.path.lexists(path):
            conflicts.add(name)
        # The last parent is the prefix itself, which may be a symlink.
        for parent in list(Path(name).parents)[:-1]:
            blocker = prefix / parent
            is_file = os.path.lexists(blocker) and (blocker.is_symlink() or not blocker.is_dir())
            if is_file and str(parent) not in changed:
                conflicts.add(str(parent))
    return sorted(conflicts)


def _blob(runner: Runner, prefix: Path, spec: str) -> bytes | None:
    """Content of ``<rev>:<path>`` (``:<path>`` for the index), or ``None``."""
    try:
        completed: Any = runner(
            ["git", "cat-file", "blob", spec], check=True, capture_output=True, cwd=str(prefix)
        )
    except (OSError, subprocess.CalledProcessError):
        return None
    content: bytes = completed.stdout
    return content


def _written_by_checkout(runner: Runner, prefix: Path, name: str, other: str) -> bool:
    """Whether ``name`` is what a checkout of ``other`` leaves if it dies.

    That is a missing file or the start of the new content. Anything else
    may be the operator's work.
    """
    head = _blob(runner, prefix, f"HEAD:{name}")
    new = _blob(runner, prefix, f"{other}:{name}")
    index = _blob(runner, prefix, f":{name}")
    if index is not None and index not in (head, new):
        return False
    path = prefix / name
    if path.is_symlink():
        content = os.fsencode(os.readlink(path))
    elif path.is_file():
        content = path.read_bytes()
    else:
        return True
    if content == head:
        # Same content everywhere: the release only changes the file mode.
        return index != head or new == head
    return new is not None and new.startswith(content)


def _undo_partial_checkout(runner: Runner, prefix: Path, other: str) -> list[str]:
    """Undo files written by a checkout between HEAD and ``other`` that died.

    Git moves HEAD last, so such files look like local edits. Returns the
    files that differ but were not written by git; those are left alone.
    """
    changed = set(_changed_paths(runner, prefix, "HEAD", other))
    if not changed:
        return []
    candidates = changed.intersection(_changed_paths(runner, prefix, "HEAD"))
    candidates.difference_update(_generated_changes(runner, prefix))
    added = {
        name
        for name in _changed_paths(runner, prefix, "--diff-filter=A", "HEAD", other)
        if (prefix / name).is_symlink() or (prefix / name).is_file()
    }
    leftovers = {
        name for name in candidates | added if _written_by_checkout(runner, prefix, name, other)
    }
    for name in sorted(added & leftovers):
        path = prefix / name
        path.unlink()
        for parent in path.parents:
            if parent == prefix or any(parent.iterdir()):
                break
            parent.rmdir()
    tracked = sorted(candidates & leftovers)
    if tracked:
        restore = ["git", "--literal-pathspecs", "restore", "--source=HEAD", "--staged"]
        _run_or_raise(runner, [*restore, "--worktree", "--", *tracked], cwd=prefix)
    return sorted((candidates | added) - leftovers)


def _index_lock(runner: Runner, prefix: Path) -> Path | None:
    """The lock file a git command holds or left behind, if there is one."""
    args = ["git", "rev-parse", "--git-path", "index.lock"]
    name = _run_or_raise(runner, args, cwd=prefix).stdout.strip()
    return prefix / name if name and (prefix / name).exists() else None


def _clear_stale_index_lock(runner: Runner, prefix: Path) -> None:
    """Remove the lock of a git command that was killed during an upgrade.

    The command may still be running if only its parent died, so give it
    time to finish first.
    """
    deadline = time.monotonic() + INDEX_LOCK_WAIT_SECONDS
    while lock := _index_lock(runner, prefix):
        if time.monotonic() >= deadline:
            logger.warning("removing a stale git lock: %s", lock)
            lock.unlink(missing_ok=True)
            return
        time.sleep(0.1)


def acquire_lock(prefix: Path) -> IO[str] | None:
    """Reserve ``prefix`` for one upgrade while the returned file stays open.

    The kernel releases it when the process ends, however it ends. Raises
    ``PreFlightError`` if another upgrade holds it.
    """
    git_dir = Path(prefix) / ".git"
    if not git_dir.is_dir():
        return None
    lock = (git_dir / "nora-upgrade.lock").open("w")
    try:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError as exc:
        lock.close()
        raise PreFlightError(f"another upgrade is running in {prefix}") from exc
    return lock


def _commit_of(runner: Runner, prefix: Path, ref: str) -> str:
    args = ["git", "rev-parse", "--verify", "--quiet", f"{ref}^{{commit}}"]
    try:
        return _run_or_raise(runner, args, cwd=prefix).stdout.strip()
    except subprocess.CalledProcessError:
        return ""


def _unfinished_start(runner: Runner, prefix: Path) -> str:
    """SHA an unfinished upgrade started from, or ``""`` if there is none.

    A crash leaves HEAD at one of the recorded versions. Anywhere else,
    someone has recovered by hand and the record no longer applies.
    """
    start = _commit_of(runner, prefix, UPGRADE_FROM)
    if not start:
        return ""
    known = {start, *(_commit_of(runner, prefix, ref) for ref in (UPGRADE_TO, UPGRADE_AT))}
    return start if _commit_of(runner, prefix, "HEAD") in known else ""


def _mark_unfinished(
    runner: Runner, prefix: Path, *, start_sha: str, branch: str, target_sha: str, resumed: bool
) -> None:
    def record(ref: str, commit: str) -> None:
        # Without --no-deref, a stale UPGRADE_FROM would move the branch.
        _run_or_raise(runner, ["git", "update-ref", "--no-deref", ref, commit], cwd=prefix)

    if not resumed:
        _mark_finished(runner, prefix)  # drop what a manual recovery left behind
    record(UPGRADE_AT, "HEAD")
    record(UPGRADE_TO, target_sha)
    if resumed:
        return  # keep pointing at the version that last worked
    if branch:
        mark = ["git", "symbolic-ref", UPGRADE_FROM, f"refs/heads/{branch}"]
        _run_or_raise(runner, mark, cwd=prefix)
    else:
        record(UPGRADE_FROM, start_sha)


def _mark_finished(runner: Runner, prefix: Path) -> None:
    try:
        for ref in (UPGRADE_FROM, UPGRADE_TO, UPGRADE_AT):
            _run_or_raise(runner, ["git", "update-ref", "--no-deref", "-d", ref], cwd=prefix)
    except subprocess.CalledProcessError as exc:
        # Harmless: the next run repeats the upgrade instead of skipping it.
        logger.warning("could not clear the upgrade marker: %s", _describe(exc))


def _advance_branch(runner: Runner, prefix: Path, branch: str, starting_sha: str) -> None:
    """Move ``branch`` to the upgraded commit, so ``git pull`` keeps working.

    Skipped when the branch has commits that the new version lacks (local
    commits, or a downgrade): HEAD stays detached and the branch untouched.
    """
    try:
        _run_or_raise(
            runner, ["git", "merge-base", "--is-ancestor", starting_sha, "HEAD"], cwd=prefix
        )
        _run_or_raise(runner, ["git", "checkout", "-B", branch], cwd=prefix)
    except subprocess.CalledProcessError:
        logger.warning("HEAD stays detached: %s was not moved to the new version", branch)


@contextmanager
def _session_signals_raise() -> Iterator[None]:
    """Turn the first session signal into ``KeyboardInterrupt``.

    Later ones are ignored, also by child processes, so they cannot stop
    the rollback. Signals that were already ignored (``nohup``) stay so.
    """
    if threading.current_thread() is not threading.main_thread():
        yield
        return
    previous = {n: signal.getsignal(n) for n in SESSION_SIGNALS}
    active = [n for n, handler in previous.items() if handler is not signal.SIG_IGN]

    def interrupt(number: int, _frame: object) -> None:
        _ignore_session_signals()
        raise KeyboardInterrupt(f"interrupted by {signal.Signals(number).name}")

    try:
        for number in active:
            signal.signal(number, interrupt)
        yield
    finally:
        for number, handler in previous.items():
            signal.signal(number, handler)


def _ignore_session_signals() -> None:
    if threading.current_thread() is threading.main_thread():
        for number in SESSION_SIGNALS:
            signal.signal(number, signal.SIG_IGN)


def _source_env_file(config_dir: Path) -> dict[str, str]:
    """Parse a shell env file into a dict for ``subprocess.run(env=...)``.

    Mirrors ``install.sh::phase_catalog``'s ``set -a; . file; set +a``
    pattern but returns a dict so we can pass it via ``env=`` to the
    Python subprocess (avoids a shell round-trip and keeps the argv
    list visible to test stubs). ``shlex`` applies the shell's rules for
    quotes, comments and ``export``; lines it cannot parse are skipped.
    """
    env_file = Path(config_dir) / "nora.env"
    env: dict[str, str] = {}
    if not env_file.is_file():
        return env
    for raw_line in env_file.read_text(encoding="utf-8").splitlines():
        # Read word by word: anything after the assignment is a comment,
        # which may hold unbalanced quotes. `#` inside a word is literal.
        lexer = shlex.shlex(raw_line, posix=True)
        lexer.whitespace_split = True
        lexer.commenters = ""
        try:
            word = lexer.get_token() or ""
            if word == "export":
                word = lexer.get_token() or ""
        except ValueError:
            # Do not log the line: it may hold a secret.
            logger.warning("skipping a line with unbalanced quotes in %s", env_file)
            continue
        key, separator, value = word.partition("=")
        if separator and not key.startswith("#"):
            env[key] = value
    return env


def _iter_catalog_files(prefix: Path) -> list[Path]:
    """Return catalog files under ``<prefix>/data/oid-catalogs/`` for re-signing.

    Every ``*.json`` under the tree except ``sources/``, which holds the
    signer's unsigned inputs, and catalogs without a source, which the
    signer cannot rebuild. The per-file ``--vendor / --model /
    --firmware`` are derived from the path components
    (``vendor/model/firmware.json``).
    """
    catalogs_root = Path(prefix) / "data" / "oid-catalogs"
    if not catalogs_root.is_dir():
        return []
    sources_root = catalogs_root / "sources"
    catalogs = sorted(p for p in catalogs_root.rglob("*.json") if sources_root not in p.parents)
    if not sources_root.is_dir():
        return catalogs  # releases from before the sources were split out

    signable = []
    for catalog in catalogs:
        relative = catalog.relative_to(catalogs_root).with_suffix(".source.json")
        if (sources_root / relative).is_file():
            signable.append(catalog)
        else:
            logger.warning("no source file, keeping the current signature: %s", catalog)
    return signable


def _re_sign_catalog(
    runner: Runner,
    *,
    prefix: Path,
    catalog: Path,
    env: dict[str, str],
) -> None:
    """Re-sign one catalog via ``sign_catalog.py`` with explicit args.

    Closes #32: without ``--vendor / --model / --firmware``,
    ``sign_catalog.py`` defaults to ``cambium/pmp450i/15.2.1`` and
    every iteration re-signs the SAME file, leaving sibling firmware
    catalogs unsigned. ``env`` carries the signing key, which must never
    appear in argv.
    """
    firmware = catalog.stem
    model = catalog.parent.name
    vendor = catalog.parent.parent.name
    sign_args = [
        str(Path(prefix) / ".venv" / "bin" / "python"),
        str(Path(prefix) / "scripts" / "sign_catalog.py"),
        "--vendor",
        vendor,
        "--model",
        model,
        "--firmware",
        firmware,
        "--output-root",
        str(Path(prefix) / "data" / "oid-catalogs"),
    ]
    # An empty env would also hide a key exported by the operator.
    _run_or_raise(runner, sign_args, cwd=Path(prefix), env=env or None)


def _sign_catalogs(runner: Runner, *, prefix: Path, env: dict[str, str]) -> None:
    for catalog in _iter_catalog_files(prefix):
        _re_sign_catalog(runner, prefix=prefix, catalog=catalog, env=env)


def _roll_back(
    runner: Runner,
    *,
    prefix: Path,
    config_dir: Path,
    starting_ref: str,
    target_sha: str,
    backup_path: Path | None,
    sign_env: dict[str, str],
    restart: bool,
) -> list[str]:
    """Return the install to ``starting_ref``; report what could not be done.

    Every step runs even if an earlier one failed, because a partial
    rollback is better than none. Without a backup the old catalogs are
    signed again instead of restored.

    Commands run in their own session: git and others install their own
    signal handlers, so ignoring Ctrl-C here would not protect them.
    """
    runner = partial(runner, start_new_session=True)

    def restore_code() -> None:
        _clear_stale_index_lock(runner, prefix)
        kept = _undo_partial_checkout(runner, prefix, target_sha)
        if kept:
            raise UpgradeError(f"files edited during the upgrade were kept: {', '.join(kept)}")
        _checkout(runner, prefix, starting_ref)

    def restore_data() -> None:
        if backup_path is None:
            _sign_catalogs(runner, prefix=prefix, env=sign_env)
        else:
            restore_backup(
                backup_path=backup_path, prefix=prefix, config_dir=config_dir, runner=runner
            )

    steps: list[tuple[str, Callable[[], object]]] = [
        ("code", restore_code),
        ("dependencies", lambda: _run_or_raise(runner, UV_SYNC, cwd=prefix)),
        ("configuration and catalogs", restore_data),
    ]
    if restart:
        steps.append(("restart", lambda: _run_or_raise(runner, RESTART)))

    _ignore_session_signals()
    problems: list[str] = []
    for name, step in steps:
        try:
            step()
        except (UpgradeError, OSError, subprocess.CalledProcessError) as exc:
            logger.error("rollback: %s failed: %s", name, _describe(exc))
            problems.append(f"{name}: {_describe(exc)}")
    if not problems:
        _mark_finished(runner, prefix)
    return problems


def _failing_checks(stdout: str) -> str:
    """Name the checks that did not pass, or ``""`` if there is no report."""
    try:
        checks = json.loads(stdout)["checks"]
        return "; ".join(
            f"{c['name']}={c['status']} ({c['detail']})" for c in checks if c["status"] != "ok"
        )
    except (ValueError, TypeError, KeyError):
        return ""


def _smoke_runner(
    smoke_runner: Runner,
    *,
    prefix: Path,
    config_dir: Path,
    state_dir: Path,
    log_dir: Path,
    user: str,
    skip_systemd: bool,
    check_http: bool,
) -> dict[str, Any]:
    """Execute ``scripts/verify-install.sh --json`` and parse the result.

    Smoke pass = exit 0 AND ``summary.fail == 0`` AND
    ``summary.warn == 0``. A non-zero exit OR any FAIL/WARN raises
    ``SmokeFailed``. Parse failures (non-JSON stdout) raise
    ``SmokeFailed`` with an empty report — the operator gets a clear
    "verify-install.sh did not emit JSON" message.
    """
    verify_args = [
        str(Path(prefix) / "scripts" / "verify-install.sh"),
        "--json",
        "--strict",
        "--prefix",
        str(prefix),
        "--config-dir",
        str(config_dir),
        "--state-dir",
        str(state_dir),
        "--log-dir",
        str(log_dir),
        "--user",
        user,
    ]
    if skip_systemd:
        verify_args.append("--skip-systemd")
    if check_http:
        verify_args.append("--check-http")
    try:
        completed = smoke_runner(verify_args, check=False, capture_output=True, text=True)
    except (OSError, subprocess.CalledProcessError) as exc:
        raise SmokeFailed(
            report={},
            message=f"smoke: verify-install.sh did not run — {_describe(exc)}",
        ) from exc

    if completed.returncode != 0:
        failing = _failing_checks(completed.stdout)
        if failing:
            raise SmokeFailed(
                report=json.loads(completed.stdout),
                message=f"smoke: verify-install.sh reported {failing}",
            )
        stderr_tail = (completed.stderr or "").strip().splitlines()
        stderr_summary = stderr_tail[-1] if stderr_tail else "no stderr"
        raise SmokeFailed(
            report={},
            message=(
                f"smoke: verify-install.sh exited rc={completed.returncode} — {stderr_summary}"
            ),
        )

    try:
        report = json.loads(completed.stdout)
    except (ValueError, TypeError) as exc:
        raise SmokeFailed(
            report={},
            message=(
                f"smoke: verify-install.sh --json did not emit parseable JSON "
                f"({exc.__class__.__name__}: {exc})"
            ),
        ) from exc

    if not isinstance(report, dict):
        raise SmokeFailed(
            report={},
            message=(
                "smoke: verify-install.sh --json did not emit a JSON object "
                f"(got {type(report).__name__})"
            ),
        )

    summary = report.get("summary") or {}
    fail_count = int(summary.get("fail", 0))
    warn_count = int(summary.get("warn", 0))
    if fail_count > 0 or warn_count > 0:
        raise SmokeFailed(
            report=report,
            message=f"smoke: verify-install.sh reported fail={fail_count} warn={warn_count}",
        )

    return report


@_session_signals_raise()
def run_upgrade(
    *,
    prefix: Path,
    target_sha: str,
    backup_path: Path | None,
    config_dir: Path,
    state_dir: Path,
    log_dir: Path,
    user: str,
    restart: bool = True,
    dry_run: bool = False,
    runner: Runner = subprocess.run,
    smoke_runner: Runner = subprocess.run,
) -> UpgradeResult:
    """Execute the upgrade phases in order with rollback on failure.

    ``preflight`` has already fetched ``target_sha``. Phases (D2/D3
    contract):

    1. ``git checkout <target-sha>`` (detached HEAD)
    2. ``uv sync --frozen`` to install the locked dependencies
    3. Re-sign every catalog under ``<prefix>/data/oid-catalogs/``
    4. ``systemctl restart nora-mcp`` (skipped when ``restart=False``)
    5. ``scripts/verify-install.sh --json --strict`` (smoke test)

    On success the branch that was checked out moves to ``target_sha`` when
    that is a fast-forward; otherwise HEAD stays detached.

    On ANY failure, SIGINT, SIGHUP and SIGTERM included, ``_roll_back``
    returns the code, the dependencies, the configuration and the catalogs
    to the starting version and restarts ``nora-mcp`` unless ``restart=False``. Then
    ``UpgradeFailed`` is raised with the failing phase, the backup path
    and whether the rollback was complete.
    """
    prefix_path = Path(prefix)
    phases_completed: list[str] = []

    # Read current HEAD once so the result dataclass carries the
    # starting SHA even on a successful upgrade. Failure here
    # surfaces as UpgradeFailed(phase=preflight).
    try:
        head_completed = _run_or_raise(runner, ["git", "rev-parse", "HEAD"], cwd=prefix_path)
        starting_sha = head_completed.stdout.strip() or None
    except subprocess.CalledProcessError as exc:
        raise UpgradeFailed(
            phase=PHASE_PREFLIGHT,
            backup_path=backup_path,
            message=_format_failure(["git", "rev-parse", "HEAD"], exc),
        ) from exc

    # Return to the branch, if there was one: `install.sh` updates with
    # `git pull`, which needs it.
    try:
        starting_branch = _run_or_raise(
            runner, ["git", "branch", "--show-current"], cwd=prefix_path
        ).stdout.strip()
    except subprocess.CalledProcessError:
        starting_branch = ""

    # After a crash HEAD may already be at the new version. Go back to the
    # version that worked, not to the unfinished one.
    unfinished_start = _unfinished_start(runner, prefix_path)
    if unfinished_start:
        starting_sha = unfinished_start
        try:
            starting_branch = _run_or_raise(
                runner, ["git", "symbolic-ref", "--quiet", "--short", UPGRADE_FROM], cwd=prefix_path
            ).stdout.strip()
        except subprocess.CalledProcessError:
            starting_branch = ""
    starting_ref = starting_branch or starting_sha or ""

    # Build the env for the sign phase once. It mirrors what
    # ``install.sh::phase_catalog`` does with ``set -a; . file; set +a``.
    sign_env = _source_env_file(config_dir)

    if dry_run:
        # Dry-run: short-circuit every mutating phase BEFORE its
        # subprocess call. We still record every phase so the result
        # is auditable.
        catalog_count = len(_iter_catalog_files(prefix_path))
        sys.stderr.write(f"[DRY-RUN] would run: git checkout {target_sha}\n")
        sys.stderr.write("[DRY-RUN] would run: uv sync --frozen\n")
        sys.stderr.write(f"[DRY-RUN] would re-sign {catalog_count} catalog(s)\n")
        if restart:
            sys.stderr.write("[DRY-RUN] would run: systemctl restart nora-mcp\n")
        sys.stderr.write("[DRY-RUN] would run: scripts/verify-install.sh --json --strict\n")
        phases_completed.extend([PHASE_CHECKOUT, PHASE_UV_SYNC, PHASE_SIGN_CATALOG])
        if restart:
            phases_completed.append(PHASE_RESTART)
        phases_completed.append(PHASE_SMOKE)
        return UpgradeResult(
            preflight=PreFlightResult(
                noop=False,
                current_sha=starting_sha,
                target_sha=target_sha,
            ),
            backup_path=backup_path,
            phases_completed=phases_completed,
            final_sha=target_sha,
            smoke_report=None,
        )

    phase = PHASE_CHECKOUT
    try:
        if unfinished_start:
            _clear_stale_index_lock(runner, prefix_path)
            _finish_interrupted_restore(prefix_path, config_dir)
            for other in (UPGRADE_TO, UPGRADE_FROM):
                _undo_partial_checkout(runner, prefix_path, other)
        elif lock := _index_lock(runner, prefix_path):
            raise UpgradeError(f"another git command is running, or left {lock} behind")
        conflicts = _conflicting_edits(runner, prefix_path, target_sha)
    except (UpgradeError, OSError, subprocess.CalledProcessError) as exc:
        raise UpgradeFailed(
            phase=phase, backup_path=backup_path, message=f"{_describe(exc)}; upgrade not started"
        ) from exc
    if conflicts:
        outcome = (
            "the previous upgrade is still unfinished"
            if unfinished_start
            else "nothing was changed"
        )
        raise UpgradeFailed(
            phase=phase,
            backup_path=backup_path,
            message=f"local files that the release also changes: {', '.join(conflicts)}; {outcome}",
        )

    try:
        _mark_unfinished(
            runner,
            prefix_path,
            start_sha=starting_sha or "",
            branch=starting_branch,
            target_sha=target_sha,
            resumed=bool(unfinished_start),
        )
        _checkout(runner, prefix_path, target_sha)
        phases_completed.append(phase)

        phase = PHASE_UV_SYNC
        _run_or_raise(runner, UV_SYNC, cwd=prefix_path)
        phases_completed.append(phase)

        phase = PHASE_SIGN_CATALOG
        _sign_catalogs(runner, prefix=prefix_path, env=sign_env)
        phases_completed.append(phase)

        if restart:
            phase = PHASE_RESTART
            _run_or_raise(runner, RESTART)
            phases_completed.append(phase)

        # Runs even without a restart, so offline validation gets a report.
        phase = PHASE_SMOKE
        smoke_report = _smoke_runner(
            smoke_runner,
            prefix=prefix_path,
            config_dir=config_dir,
            state_dir=state_dir,
            log_dir=log_dir,
            user=user,
            skip_systemd=not restart,
            check_http=False,
        )
        phases_completed.append(phase)
    except (Exception, KeyboardInterrupt) as exc:
        problems = _roll_back(
            runner,
            prefix=prefix_path,
            config_dir=config_dir,
            starting_ref=starting_ref,
            target_sha=target_sha,
            # A backup taken now holds the unfinished version's catalogs.
            backup_path=None if unfinished_start else backup_path,
            sign_env=sign_env,
            restart=restart,
        )
        outcome = (
            f"rollback INCOMPLETE, fix by hand: {'; '.join(problems)}"
            if problems
            else f"rolled back to {starting_sha}"
        )
        raise UpgradeFailed(
            phase=phase, backup_path=backup_path, message=f"{_describe(exc)}; {outcome}"
        ) from exc

    _ignore_session_signals()
    if starting_branch and starting_sha:
        _advance_branch(runner, prefix_path, starting_branch, starting_sha)
    _mark_finished(runner, prefix_path)

    return UpgradeResult(
        preflight=PreFlightResult(
            noop=False,
            current_sha=starting_sha,
            target_sha=target_sha,
        ),
        backup_path=backup_path,
        phases_completed=phases_completed,
        final_sha=target_sha,
        smoke_report=smoke_report,
    )


# ---------------------------------------------------------------------------
# verify_install_smoke — standalone smoke runner used by tests + future PRs.
# ---------------------------------------------------------------------------


def verify_install_smoke(
    *,
    prefix: Path,
    config_dir: Path,
    state_dir: Path,
    log_dir: Path,
    user: str,
    skip_systemd: bool = False,
    check_http: bool = False,
    runner: Runner = subprocess.run,
) -> dict[str, Any]:
    """Public wrapper around the smoke test — issue #60 / PR-3 will reuse this.

    Equivalent to the smoke phase of ``run_upgrade`` but exposed as a
    standalone entry point so ``nora doctor`` (PR-3) can call it
    without going through the upgrade state machine.
    """
    return _smoke_runner(
        runner,
        prefix=Path(prefix),
        config_dir=Path(config_dir),
        state_dir=Path(state_dir),
        log_dir=Path(log_dir),
        user=user,
        skip_systemd=skip_systemd,
        check_http=check_http,
    )
