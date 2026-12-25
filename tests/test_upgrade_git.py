"""`nora upgrade` against real git repositories.

``tests/test_upgrade.py`` stubs git, so it cannot see which version is on
disk after a failure. Here git, ``cp`` and ``install`` are real; only
``uv``, ``systemctl``, the catalog signer and the smoke test are faked.
"""

from __future__ import annotations

import json
import os
import signal
import subprocess
from pathlib import Path
from typing import Any

import pytest

from nora import upgrade as upgrade_mod
from nora.upgrade import PHASE_CHECKOUT, PHASE_SMOKE, PHASE_UV_SYNC, UpgradeFailed

CATALOG = "data/oid-catalogs/acme/radio/1.0.json"
SOURCE = "data/oid-catalogs/sources/acme/radio/1.0.source.json"
KEY = "test-key"


def _git(cwd: Path, *args: str) -> str:
    identity = ["-c", "user.name=t", "-c", "user.email=t@example.com", "-c", "commit.gpgsign=false"]
    completed = subprocess.run(
        ["git", *identity, *args], cwd=cwd, check=True, capture_output=True, text=True
    )
    return completed.stdout.strip()


class _Host:
    """An installed NORA clone whose upstream has one newer commit."""

    def __init__(self, root: Path) -> None:
        self.root = root
        self.origin = root / "origin"
        self.prefix = root / "opt"
        self.config = root / "etc"
        self.calls: list[tuple[list[str], dict[str, str] | None]] = []
        self.fail_on: str | None = None
        self.missing: str | None = None
        self.smoke_fails = False

        self.origin.mkdir()
        _git(self.origin, "init", "-q", "-b", "main")
        self.old = self.publish({"code.txt": "v1", "uv.lock": "v1", CATALOG: "v1", SOURCE: "v1"})
        _git(root, "clone", "-q", str(self.origin), str(self.prefix))
        self.config.mkdir(mode=0o750)
        (self.config / "nora.env").write_text(f"NORA_OID_CATALOG_SIGNING_KEY={KEY}\n")
        # The installer re-signs with the local key, so tracked files are dirty.
        (self.prefix / CATALOG).write_text("signed locally")

    def publish(self, files: dict[str, str]) -> str:
        for name, text in files.items():
            path = self.origin / name
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(text)
        _git(self.origin, "add", ".")
        _git(self.origin, "commit", "-q", "-m", "release")
        return _git(self.origin, "rev-parse", "HEAD")

    def run(self, args: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
        self.calls.append((args, kwargs.get("env")))
        if args[0] == self.missing:
            raise FileNotFoundError(2, "No such file or directory", args[0])
        if args[0] == self.fail_on:
            self.fail_on = None  # fail once, so the rollback can use it
            raise subprocess.CalledProcessError(1, args, stderr="boom")
        if args[0] in {"git", "cp", "install"}:
            return subprocess.run(args, **kwargs)
        if any(a.endswith("sign_catalog.py") for a in args):
            return self._sign(args, kwargs.get("env") or {})
        return subprocess.CompletedProcess(args, 0, "", "")

    def _sign(self, args: list[str], env: dict[str, str]) -> subprocess.CompletedProcess[str]:
        """Mirror the real signer: it needs the key and a source file."""
        opts = dict(zip(args[2::2], args[3::2], strict=True))
        relative = Path(opts["--vendor"]) / opts["--model"]
        root = Path(opts["--output-root"])
        source = root / "sources" / relative / f"{opts['--firmware']}.source.json"
        if not env.get("NORA_OID_CATALOG_SIGNING_KEY") or not source.is_file():
            raise subprocess.CalledProcessError(2, args, stderr="cannot sign")
        (root / relative / f"{opts['--firmware']}.json").write_text(f"signed {source.read_text()}")
        return subprocess.CompletedProcess(args, 0, "", "")

    def smoke(self, args: list[str], **_: Any) -> subprocess.CompletedProcess[str]:
        checks = [{"name": "systemd.active", "status": "ok", "detail": "active"}]
        if self.smoke_fails:
            checks.append({"name": "functional.jsonrpc", "status": "fail", "detail": "no reply"})
        summary = {"ok": 1, "warn": 0, "fail": int(self.smoke_fails)}
        return subprocess.CompletedProcess(
            args, int(self.smoke_fails), json.dumps({"checks": checks, "summary": summary}), ""
        )

    def upgrade(
        self, *, backup: bool = True, restart: bool = True, ref: str = "origin/main"
    ) -> upgrade_mod.UpgradeResult:
        target = upgrade_mod.preflight(prefix=self.prefix, ref=ref, runner=self.run)
        backup_path = None
        if backup:
            backup_path = upgrade_mod.create_backup(
                prefix=self.prefix,
                config_dir=self.config,
                state_dir=self.root / "state",
                timestamp="t",
                backup_root=self.root / "backups",
                runner=self.run,
            )
        self.calls.clear()
        return upgrade_mod.run_upgrade(
            prefix=self.prefix,
            target_sha=target.target_sha or "",
            backup_path=backup_path,
            config_dir=self.config,
            state_dir=self.root / "state",
            log_dir=self.root / "log",
            user="nora",
            restart=restart,
            runner=self.run,
            smoke_runner=self.smoke,
        )

    def count(self, program: str) -> int:
        return sum(args[0] == program for args, _ in self.calls)

    def read(self, name: str) -> str:
        return (self.prefix / name).read_text()


@pytest.fixture
def host(tmp_path: Path) -> _Host:
    return _Host(tmp_path)


def test_preflight_sees_a_version_that_was_not_fetched_yet(host: _Host) -> None:
    new = host.publish({"code.txt": "v2"})
    result = upgrade_mod.preflight(prefix=host.prefix, ref="origin/main", runner=host.run)
    assert (result.noop, result.target_sha) == (False, new)


def test_upgrade_replaces_locally_signed_catalogs_and_signs_the_new_ones(host: _Host) -> None:
    new = host.publish({"code.txt": "v2", CATALOG: "v2", SOURCE: "v2"})
    (host.prefix / "uv.lock").write_text("rewritten by uv")
    result = host.upgrade()
    assert result.final_sha == new == _git(host.prefix, "rev-parse", "HEAD")
    assert host.read("code.txt") == "v2"
    assert host.read(CATALOG) == "signed v2"


def test_signer_gets_the_key_and_skips_source_files(host: _Host) -> None:
    host.publish({"code.txt": "v2"})
    host.upgrade()
    signed = [(a, e) for a, e in host.calls if any(x.endswith("sign_catalog.py") for x in a)]
    assert len(signed) == 1
    argv, env = signed[0]
    assert env == {"NORA_OID_CATALOG_SIGNING_KEY": KEY}
    assert KEY not in " ".join(argv)


@pytest.mark.parametrize("backup", [True, False])
def test_failed_smoke_returns_to_the_previous_version(host: _Host, backup: bool) -> None:
    host.publish({"code.txt": "v2", "uv.lock": "v2", CATALOG: "v2", SOURCE: "v2"})
    host.smoke_fails = True
    with pytest.raises(UpgradeFailed) as excinfo:
        host.upgrade(backup=backup)
    assert excinfo.value.phase == PHASE_SMOKE
    assert host.old in str(excinfo.value)
    assert "functional.jsonrpc=fail (no reply)" in str(excinfo.value)
    assert _git(host.prefix, "rev-parse", "HEAD") == host.old
    assert _git(host.prefix, "branch", "--show-current") == "main"
    assert host.read("code.txt") == "v1"
    assert host.read(CATALOG) == ("signed locally" if backup else "signed v1")
    assert host.count("uv") == 2  # upgrade, then dependencies of the old version
    # The old version is running again once everything else is back.
    not_git = [args for args, _ in host.calls if args[0] != "git"]
    assert not_git[-1] == ["systemctl", "restart", "nora-mcp"]
    assert _git(host.prefix, "for-each-ref", "refs/nora") == ""


def test_missing_uv_rolls_back_and_says_the_rollback_is_incomplete(host: _Host) -> None:
    host.publish({"code.txt": "v2"})
    host.missing = "uv"
    with pytest.raises(UpgradeFailed, match="rollback INCOMPLETE") as excinfo:
        host.upgrade()
    assert excinfo.value.phase == PHASE_UV_SYNC
    assert host.read("code.txt") == "v1"


def test_interrupted_upgrade_rolls_back(host: _Host, monkeypatch: pytest.MonkeyPatch) -> None:
    host.publish({"code.txt": "v2"})

    def interrupt(*_: Any, **__: Any) -> None:
        raise KeyboardInterrupt

    monkeypatch.setattr(host, "smoke", interrupt)
    with pytest.raises(UpgradeFailed):
        host.upgrade()
    assert host.read("code.txt") == "v1"


def test_no_restart_never_restarts_even_when_rolling_back(host: _Host) -> None:
    host.publish({"code.txt": "v2"})
    host.smoke_fails = True
    with pytest.raises(UpgradeFailed):
        host.upgrade(restart=False)
    assert host.read("code.txt") == "v1"
    assert host.count("systemctl") == 0


def test_other_local_edits_block_the_upgrade_and_survive(host: _Host) -> None:
    host.publish({"code.txt": "v2"})
    (host.prefix / "code.txt").write_text("operator edit")
    with pytest.raises(UpgradeFailed) as excinfo:
        host.upgrade()
    assert excinfo.value.phase == PHASE_CHECKOUT
    assert host.read("code.txt") == "operator edit"
    assert host.read(CATALOG) == "signed locally"


def test_rollback_keeps_the_config_dir_mode(host: _Host) -> None:
    host.publish({"code.txt": "v2"})
    host.smoke_fails = True
    with pytest.raises(UpgradeFailed):
        host.upgrade()
    assert host.config.stat().st_mode & 0o777 == 0o750
    # GNU `install -d` resets the mode of a directory that already exists.
    assert not any(a[:2] == ["install", "-d"] and str(host.config) in a for a, _ in host.calls)


def test_cli_reports_a_backup_failure(
    host: _Host, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    from nora import __main__ as main_mod

    host.publish({"code.txt": "v2"})

    def no_backup(**_: Any) -> Path:
        raise upgrade_mod.BackupError("disk full")

    monkeypatch.setattr(upgrade_mod, "create_backup", no_backup)
    assert main_mod.main(["upgrade", "--prefix", str(host.prefix)]) == 1
    assert "backup failed: disk full" in capsys.readouterr().err
    assert host.read("code.txt") == "v1"


@pytest.mark.parametrize("restart", [True, False])
def test_verify_install_accepts_the_options_it_is_given(host: _Host, restart: bool) -> None:
    host.publish({"code.txt": "v2"})
    seen: list[list[str]] = []
    fake = host.smoke

    def record(args: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
        seen.append(args)
        return fake(args, **kwargs)

    host.smoke = record  # type: ignore[method-assign]
    host.upgrade(restart=restart)
    script = Path(__file__).parents[1] / "scripts" / "verify-install.sh"
    # The real script parses every option before `--help` ends it with 0.
    real = subprocess.run(["bash", str(script), *seen[0][1:], "--help"], capture_output=True)
    assert real.returncode == 0, real.stderr


@pytest.mark.parametrize("backup", [True, False])
@pytest.mark.parametrize("smoke_fails", [True, False])
def test_edited_catalog_sources_are_kept(host: _Host, backup: bool, smoke_fails: bool) -> None:
    host.publish({"code.txt": "v2"})
    (host.prefix / SOURCE).write_text("operator fix")
    _git(host.prefix, "add", SOURCE)
    host.smoke_fails = smoke_fails
    if smoke_fails:
        with pytest.raises(UpgradeFailed):
            host.upgrade(backup=backup)
    else:
        host.upgrade(backup=backup)
        assert host.read(CATALOG) == "signed operator fix"
    assert host.read(SOURCE) == "operator fix"


def test_edited_source_that_the_release_also_changes_stops_the_upgrade(host: _Host) -> None:
    host.publish({SOURCE: "v2"})
    (host.prefix / SOURCE).write_text("operator fix")
    with pytest.raises(UpgradeFailed) as excinfo:
        host.upgrade()
    assert excinfo.value.phase == PHASE_CHECKOUT
    assert host.read(SOURCE) == "operator fix"


@pytest.mark.parametrize("name", ["SIGHUP", "SIGTERM", "SIGINT"])
def test_signals_roll_back_and_cannot_interrupt_the_rollback(host: _Host, name: str) -> None:
    host.publish({"code.txt": "v2"})
    number = getattr(signal, name)
    before = signal.getsignal(number)
    run = host.run

    def signalled(args: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
        if args[0] == "uv":  # once while upgrading, once while rolling back
            os.kill(os.getpid(), number)
        return run(args, **kwargs)

    # A plain default action would kill the test run instead of failing.
    signal.signal(number, lambda *_: None)
    try:
        host.run = signalled  # type: ignore[method-assign]
        with pytest.raises(UpgradeFailed, match=f"{name}.*rolled back to"):
            host.upgrade()
    finally:
        signal.signal(number, before)
    assert host.read("code.txt") == "v1"


def test_git_pull_still_works_after_an_upgrade(host: _Host) -> None:
    host.publish({"code.txt": "v2"})
    host.upgrade()
    assert _git(host.prefix, "branch", "--show-current") == "main"
    newest = host.publish({"code.txt": "v3"})
    _git(host.prefix, "pull", "-q", "--ff-only")
    assert _git(host.prefix, "rev-parse", "HEAD") == newest


def test_local_commits_stay_on_their_branch(host: _Host) -> None:
    host.publish({"code.txt": "v2"})
    (host.prefix / "local.txt").write_text("mine")
    _git(host.prefix, "add", "local.txt")
    _git(host.prefix, "commit", "-q", "-m", "local")
    mine = _git(host.prefix, "rev-parse", "main")
    host.upgrade()
    assert _git(host.prefix, "rev-parse", "main") == mine
    assert host.read("code.txt") == "v2"


def test_branch_name_means_the_remote_branch(host: _Host) -> None:
    new = host.publish({"code.txt": "v2"})
    result = upgrade_mod.preflight(prefix=host.prefix, ref="main", runner=host.run)
    assert result.target_sha == new


def test_failed_restore_keeps_the_live_catalogs(host: _Host) -> None:
    host.publish({"code.txt": "v2"})
    host.smoke_fails = True
    run = host.run

    def disk_full(args: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
        if args[0] == "cp" and "backups" in args[2] and args[2].endswith("oid-catalogs"):
            raise subprocess.CalledProcessError(1, args, stderr="No space left on device")
        return run(args, **kwargs)

    host.run = disk_full  # type: ignore[method-assign]
    with pytest.raises(UpgradeFailed, match="rollback INCOMPLETE.*No space left"):
        host.upgrade()
    assert (host.prefix / CATALOG).is_file()


@pytest.mark.parametrize(
    "line",
    ['K="v#1" # prod', "K=v#1 # don't rotate", "export K='v#1'", "K=v#1", "# K=x\nK=v#1"],
)
def test_env_file_is_read_like_the_shell_does(tmp_path: Path, line: str) -> None:
    (tmp_path / "nora.env").write_text(f"{line}\nBROKEN='unclosed\n")
    assert upgrade_mod._source_env_file(tmp_path) == {"K": "v#1"}


def test_json_no_op_prints_json(host: _Host, capsys: pytest.CaptureFixture[str]) -> None:
    from nora import __main__ as main_mod

    assert main_mod.main(["upgrade", "--json", "--prefix", str(host.prefix)]) == 0
    assert json.loads(capsys.readouterr().out)["noop"] is True


class _PowerLoss(BaseException):
    """Stops the engine without any cleanup, like SIGKILL or a power cut."""


def _is_target_checkout(host: _Host, args: list[str]) -> bool:
    return args == ["git", "checkout", _git(host.origin, "rev-parse", "HEAD")]


def _write_half_a_checkout(host: _Host) -> None:
    """What git leaves when it dies while writing: HEAD has not moved."""
    (host.prefix / "code.txt").write_text("v")
    (host.prefix / "new").mkdir()
    (host.prefix / "new" / "file.txt").write_text("ne")


def test_retry_after_a_power_loss_finishes_the_upgrade(host: _Host) -> None:
    new = host.publish({"code.txt": "v2", CATALOG: "v2", SOURCE: "v2"})
    run = host.run

    def lose_power(args: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
        if args[0] == "uv":
            raise _PowerLoss
        return run(args, **kwargs)

    host.run = lose_power  # type: ignore[method-assign]
    with pytest.raises(_PowerLoss):
        host.upgrade()
    host.run = run  # type: ignore[method-assign]
    assert _git(host.prefix, "rev-parse", "HEAD") == new

    state = upgrade_mod.preflight(prefix=host.prefix, ref="origin/main", runner=host.run)
    assert (state.noop, state.reason) == (False, "the previous upgrade did not finish")
    host.upgrade()
    assert host.count("uv") == 1
    assert host.read(CATALOG) == "signed v2"
    assert _git(host.prefix, "branch", "--show-current") == "main"
    assert upgrade_mod.preflight(prefix=host.prefix, ref="origin/main", runner=host.run).noop


def test_failed_retry_returns_to_the_version_before_the_power_loss(host: _Host) -> None:
    host.publish({"code.txt": "v2", CATALOG: "v2", SOURCE: "v2"})
    run = host.run

    def lose_power(args: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
        if args[0] == "uv":
            raise _PowerLoss
        return run(args, **kwargs)

    host.run = lose_power  # type: ignore[method-assign]
    with pytest.raises(_PowerLoss):
        host.upgrade()
    host.run = run  # type: ignore[method-assign]
    host.smoke_fails = True
    with pytest.raises(UpgradeFailed, match=f"rolled back to {host.old}"):
        host.upgrade()
    assert host.read("code.txt") == "v1"
    assert host.read(CATALOG) == "signed v1"  # not the half-upgraded backup
    assert _git(host.prefix, "branch", "--show-current") == "main"


@pytest.mark.parametrize("stop", [KeyboardInterrupt, _PowerLoss])
def test_half_written_checkout_is_cleaned_up(host: _Host, stop: type[BaseException]) -> None:
    host.publish({"code.txt": "v2", "new/file.txt": "new"})
    (host.prefix / SOURCE).write_text("operator fix")
    (host.prefix / "notes.txt").write_text("untracked")
    run = host.run

    def die(args: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
        if _is_target_checkout(host, args):
            _write_half_a_checkout(host)
            raise stop
        return run(args, **kwargs)

    host.run = die  # type: ignore[method-assign]
    with pytest.raises(UpgradeFailed if stop is KeyboardInterrupt else stop):
        host.upgrade()
    host.run = run  # type: ignore[method-assign]
    if stop is KeyboardInterrupt:
        assert host.read("code.txt") == "v1"
        assert not (host.prefix / "new").exists()
    assert host.read(SOURCE) == "operator fix"

    host.upgrade()
    assert (host.read("code.txt"), host.read("new/file.txt")) == ("v2", "new")
    assert host.read(SOURCE) == "operator fix"
    assert host.read("notes.txt") == "untracked"


@pytest.mark.parametrize("ignored", [True, False])
def test_untracked_file_in_the_way_is_kept_and_nothing_changes(host: _Host, ignored: bool) -> None:
    host.publish({"code.txt": "v2", "mine.txt": "theirs"})
    (host.prefix / "mine.txt").write_text("mine")
    if ignored:
        (host.prefix / ".git/info/exclude").write_text("mine.txt\n")
    with pytest.raises(UpgradeFailed, match="mine.txt.*nothing was changed") as excinfo:
        host.upgrade()
    assert excinfo.value.phase == PHASE_CHECKOUT
    assert (host.read("mine.txt"), host.read("code.txt")) == ("mine", "v1")
    assert host.count("systemctl") == host.count("uv") == 0


def test_catalog_without_a_source_does_not_block_the_upgrade(
    host: _Host, caplog: pytest.LogCaptureFixture
) -> None:
    host.publish({"code.txt": "v2"})
    custom = "data/oid-catalogs/acme/radio/custom.json"
    (host.prefix / custom).write_text("signed by hand")
    host.upgrade()
    assert host.read(custom) == "signed by hand"
    assert "custom.json" in caplog.text


def test_rollback_commands_do_not_receive_the_terminal_signals(host: _Host) -> None:
    """git installs its own handlers, so ignoring Ctrl-C is not inherited."""
    host.publish({"code.txt": "v2"})
    host.smoke_fails = True
    run = host.run
    detached: list[bool] = []

    def record(args: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
        detached.append(bool(kwargs.get("start_new_session")))
        return run(args, **kwargs)

    host.run = record  # type: ignore[method-assign]
    with pytest.raises(UpgradeFailed):
        host.upgrade()
    first = detached.index(True)
    assert first > 0
    assert all(detached[first:])


def _crash_at(host: _Host, match: Any) -> None:
    """Run an upgrade that loses power when ``match(args)`` is true."""
    run = host.run

    def lose_power(args: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
        if match(args):
            raise _PowerLoss
        return run(args, **kwargs)

    host.run = lose_power  # type: ignore[method-assign]
    with pytest.raises(_PowerLoss):
        host.upgrade()
    host.run = run  # type: ignore[method-assign]


@pytest.mark.parametrize("staged", [True, False])
def test_edits_made_after_a_crash_survive_the_retry(host: _Host, staged: bool) -> None:
    host.publish({"code.txt": "v2"})
    _crash_at(host, lambda args: args[0] == "uv")
    (host.prefix / "code.txt").write_text("HOTFIX")
    if staged:
        _git(host.prefix, "add", "code.txt")
    host.upgrade()
    assert host.read("code.txt") == "HOTFIX"


def test_edits_made_after_a_crash_stop_a_retry_that_would_replace_them(host: _Host) -> None:
    host.publish({"code.txt": "v2", "added.txt": "release"})
    _crash_at(host, lambda args: _is_target_checkout(host, args))
    (host.prefix / "code.txt").write_text("HOTFIX")
    (host.prefix / "added.txt").write_text("MY NOTES")
    with pytest.raises(UpgradeFailed, match="added.txt, code.txt.*still unfinished"):
        host.upgrade()
    assert (host.read("code.txt"), host.read("added.txt")) == ("HOTFIX", "MY NOTES")


def test_lock_left_by_a_killed_git_does_not_block_the_retry(
    host: _Host, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(upgrade_mod, "INDEX_LOCK_WAIT_SECONDS", 0.1, raising=False)
    host.publish({"code.txt": "v2"})
    _crash_at(host, lambda args: _is_target_checkout(host, args))
    (host.prefix / ".git/index.lock").touch()
    host.upgrade()
    assert host.read("code.txt") == "v2"


def test_lock_of_a_running_git_command_is_respected_on_a_first_run(host: _Host) -> None:
    host.publish({"code.txt": "v2"})
    lock = host.prefix / ".git/index.lock"
    lock.touch()
    with pytest.raises(UpgradeFailed, match="another git command"):
        host.upgrade()
    assert lock.exists()
    assert host.read("code.txt") == "v1"


@pytest.mark.parametrize(
    ("mine", "theirs"), [("local", "local/x.txt"), ("local/mine.txt", "local")]
)
def test_ignored_files_are_not_replaced_by_a_directory_or_a_file(
    host: _Host, mine: str, theirs: str
) -> None:
    host.publish({"code.txt": "v2", theirs: "release"})
    (host.prefix / mine).parent.mkdir(exist_ok=True)
    (host.prefix / mine).write_text("MY SECRET")
    (host.prefix / ".git/info/exclude").write_text("local\n")
    with pytest.raises(UpgradeFailed, match=f"{mine}.*nothing was changed"):
        host.upgrade()
    assert host.read(mine) == "MY SECRET"


def test_release_may_turn_its_own_file_into_a_directory_and_back(host: _Host) -> None:
    host.publish({"thing": "file"})
    host.upgrade()
    (host.origin / "thing").unlink()
    host.publish({"thing/a.txt": "dir"})
    host.upgrade()
    assert host.read("thing/a.txt") == "dir"
    (host.origin / "thing/a.txt").unlink()
    (host.origin / "thing").rmdir()
    host.publish({"thing": "file"})
    host.upgrade()
    assert host.read("thing") == "file"


@pytest.mark.parametrize("when", ["first rename", "second rename"])
def test_crash_while_restoring_loses_nothing(
    host: _Host, monkeypatch: pytest.MonkeyPatch, when: str
) -> None:
    host.publish({"code.txt": "v2"})
    (host.prefix / SOURCE).write_text("operator fix")
    host.smoke_fails = True
    rename = Path.rename
    seen: list[str] = []

    def crash(self: Path, target: Path) -> Path:
        if "oid-catalogs" in self.name:
            seen.append(self.name)
            if len(seen) == (1 if when == "first rename" else 2):
                raise _PowerLoss
        return rename(self, target)

    monkeypatch.setattr(Path, "rename", crash)
    with pytest.raises(_PowerLoss):
        host.upgrade()
    monkeypatch.setattr(Path, "rename", rename)
    assert (host.config / "nora.env").is_file()

    host.smoke_fails = False
    host.upgrade()
    assert host.read(SOURCE) == "operator fix"
    assert host.read(CATALOG) == "signed operator fix"
    assert not list((host.prefix / "data").glob("*.nora-*"))


def test_two_upgrades_cannot_run_at_once(host: _Host, capsys: pytest.CaptureFixture[str]) -> None:
    from nora import __main__ as main_mod

    host.publish({"code.txt": "v2"})
    dirs = ["--prefix", str(host.prefix), "--config-dir", str(host.config)]
    dirs += ["--state-dir", str(host.root / "state"), "--log-dir", str(host.root / "log")]
    lock = upgrade_mod.acquire_lock(host.prefix)
    assert lock is not None
    assert main_mod.main(["upgrade", *dirs]) == 1
    assert "another upgrade is running" in capsys.readouterr().err
    assert host.read("code.txt") == "v1"


def test_half_applied_permission_change_does_not_block_the_retry(host: _Host) -> None:
    host.publish({"tool.sh": "run"})
    host.upgrade()
    (host.origin / "tool.sh").chmod(0o755)
    host.publish({"code.txt": "v2"})
    _crash_at(host, lambda args: _is_target_checkout(host, args))
    (host.prefix / "tool.sh").chmod(0o755)
    host.upgrade()
    assert host.read("code.txt") == "v2"
    assert os.access(host.prefix / "tool.sh", os.X_OK)


def test_prefix_may_be_a_symlink(host: _Host) -> None:
    host.publish({"code.txt": "v2", "added.txt": "new", "new/file.txt": "new"})
    link = host.root / "link"
    link.symlink_to(host.prefix, target_is_directory=True)
    host.prefix = link
    host.upgrade()
    assert host.read("new/file.txt") == "new"


@pytest.mark.parametrize("on_branch", [True, False])
def test_manual_recovery_makes_the_crash_marker_stale(host: _Host, on_branch: bool) -> None:
    if not on_branch:
        _git(host.prefix, "checkout", "-q", "--detach")
    host.publish({"code.txt": "v2"})
    _crash_at(host, lambda args: args[0] == "uv")
    manual = host.publish({"code.txt": "v3"})
    _git(host.prefix, "fetch", "-q")
    _git(host.prefix, "checkout", "-q", manual)  # recovered by hand, detached
    assert upgrade_mod.preflight(prefix=host.prefix, ref=manual, runner=host.run).noop

    host.publish({"code.txt": "v4"})
    host.smoke_fails = True
    with pytest.raises(UpgradeFailed, match=f"rolled back to {manual}"):
        host.upgrade()
    assert host.read("code.txt") == "v3"
    assert _git(host.prefix, "rev-parse", "main") == host.old  # never moved
    assert _git(host.prefix, "for-each-ref", "refs/nora") == ""


def test_second_crash_while_retrying_with_another_version(host: _Host) -> None:
    host.publish({"code.txt": "v2"})
    _crash_at(host, lambda args: args[0] == "uv")
    host.publish({"code.txt": "v3"})
    _crash_at(host, lambda args: _is_target_checkout(host, args))
    host.smoke_fails = True
    with pytest.raises(UpgradeFailed, match=f"rolled back to {host.old}"):
        host.upgrade()
    assert host.read("code.txt") == "v1"
