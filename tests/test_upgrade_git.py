"""`nora upgrade` against real git repositories.

``tests/test_upgrade.py`` stubs git, so it cannot see which version is on
disk after a failure. Here git, ``cp`` and ``install`` are real; only
``uv``, ``systemctl``, the catalog signer and the smoke test are faked.
"""

from __future__ import annotations

import json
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

    def upgrade(self, *, backup: bool = True, restart: bool = True) -> upgrade_mod.UpgradeResult:
        target = upgrade_mod.preflight(prefix=self.prefix, ref="origin/main", runner=self.run)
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
    assert host.calls[-1][0] == ["systemctl", "restart", "nora-mcp"]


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
