"""Short approval references, approved in the terminal (issue #135)."""

from __future__ import annotations

import io
import re
import sqlite3
import stat
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from fastmcp.exceptions import ToolError
from pydantic import SecretStr

from nora.__main__ import main
from nora.drivers.exceptions import AutonomousMutationRejected
from nora.hitl import proposals
from nora.hitl.chat_approval import ApprovalRequest
from nora.hitl.proposals import ProposalStore
from tests.test_chat_approval import CARRIER_OID, REBOOT_OID, _call, _Person
from tests.test_chat_approval import env as env  # noqa: PLC0414 — shared fixture

REFERENCE = re.compile(r"\b[2-9A-HJ-NP-Z]{4}-[2-9A-HJ-NP-Z]{4}\b")
REQUEST = ApprovalRequest(action="Reboot radio", details=(("Radio", "ap-1"),))


@pytest.fixture(autouse=True)
def _fresh_attempts() -> None:
    proposals._unknown_attempts.clear()


@pytest.fixture
def store(tmp_path: Path) -> ProposalStore:
    return ProposalStore(tmp_path / "approvals.db", SecretStr("synthetic-key"), ttl_seconds=900)


def _store(env: SimpleNamespace) -> ProposalStore:
    return ProposalStore.from_settings(env.settings)


def _propose(tool: str, **args: Any) -> str:
    """Call without dialogs and return the reference NORA gives."""
    with pytest.raises(ToolError, match="nora hitl approve") as error:
        _call(tool, None, **args)
    found = REFERENCE.search(str(error.value))
    assert found
    return found.group()


def test_reboot_approved_in_the_terminal(env: SimpleNamespace) -> None:
    reference = _propose("snmp_reboot_radio")
    assert env.radio.sets == []

    _store(env).approve(reference, "alice")
    result = _call("snmp_reboot_radio", None, approval_reference=reference)

    assert result["rebooted"] is True
    assert env.radio.sets == [(REBOOT_OID, 2)]
    findings = env.records[0]["findings_and_dictamen"]
    assert "approved_by='alice'" in findings and "approval_method=terminal" in findings


def test_a_reference_works_once(env: SimpleNamespace) -> None:
    reference = _propose("snmp_reboot_radio")
    _store(env).approve(reference, "alice")
    _call("snmp_reboot_radio", None, approval_reference=reference)

    with pytest.raises(ToolError, match="already used"):
        _call("snmp_reboot_radio", None, approval_reference=reference)

    assert len(env.radio.sets) == 1


def test_a_reference_must_be_approved_first(env: SimpleNamespace) -> None:
    reference = _propose("snmp_reboot_radio")

    with pytest.raises(ToolError, match="not approved yet"):
        _call("snmp_reboot_radio", None, approval_reference=reference)

    assert env.radio.sets == []


@pytest.mark.parametrize(
    ("tool", "args"),
    [
        ("snmp_reboot_radio", {}),
        ("snmp_migrate_radio_frequency", {"target_frequency_mhz": 5750.0}),
        (
            "snmp_migrate_radio_frequency",
            {"target_frequency_mhz": 5745.0, "sm_communities": {"192.0.2.20": "synthetic"}},
        ),
    ],
    ids=["action", "frequency", "communities"],
)
def test_a_reference_covers_only_what_was_approved(
    env: SimpleNamespace, tool: str, args: dict[str, Any]
) -> None:
    reference = _propose("snmp_migrate_radio_frequency", target_frequency_mhz=5745.0)
    _store(env).approve(reference, "alice")

    with pytest.raises(ToolError, match="different change"):
        _call(tool, None, approval_reference=reference, **args)
    assert env.radio.sets == []

    _call(
        "snmp_migrate_radio_frequency",
        None,
        target_frequency_mhz=5745.0,
        approval_reference=reference,
    )
    assert env.radio.sets == [(CARRIER_OID, 5_745_000)]


def test_a_sweep_approved_in_the_terminal_runs_once(env: SimpleNamespace) -> None:
    reference = _propose("snmp_run_spectrum_analysis", sweep_duration_seconds=20)
    _store(env).approve(reference, "alice")

    with pytest.raises(ToolError, match="different change"):
        _call(
            "snmp_run_spectrum_analysis",
            None,
            sweep_duration_seconds=600,
            approval_reference=reference,
        )
    args = {"sweep_duration_seconds": 20, "approval_reference": reference}
    result = _call("snmp_run_spectrum_analysis", None, **args)
    assert result["approved_by"] == "alice" and result["approval_method"] == "terminal"
    sent = len(env.radio.sets)
    with pytest.raises(ToolError, match="already used"):
        _call("snmp_run_spectrum_analysis", None, **args)

    assert len(env.radio.sets) == sent


def test_a_reference_is_never_needed_when_the_dialog_works(env: SimpleNamespace) -> None:
    _call("snmp_reboot_radio", _Person("Approve"))

    assert not env.settings.nora_approvals_path.exists()


def test_a_rejected_dialog_leaves_no_reference(env: SimpleNamespace) -> None:
    with pytest.raises(ToolError, match="not approved") as error:
        _call("snmp_reboot_radio", _Person("Reject"))

    assert not REFERENCE.search(str(error.value))


def test_an_approval_needs_a_name(store: ProposalStore) -> None:
    reference = store.create(REQUEST)

    with pytest.raises(AutonomousMutationRejected, match="operator id is empty"):
        store.approve(reference, " ")


def test_unknown_reference(store: ProposalStore) -> None:
    with pytest.raises(AutonomousMutationRejected, match="unknown"):
        store.check("AAAA-AAAA", REQUEST)


def test_expired_reference(store: ProposalStore, monkeypatch: pytest.MonkeyPatch) -> None:
    waiting, approved = store.create(REQUEST), store.create(REQUEST)
    store.approve(approved, "alice")
    ready = store.check(approved, REQUEST)
    now = proposals.time.time()
    monkeypatch.setattr(proposals.time, "time", lambda: now + 901)

    with pytest.raises(AutonomousMutationRejected, match="expired"):
        store.approve(waiting, "alice")
    with pytest.raises(AutonomousMutationRejected, match="expired"):
        store.check(approved, REQUEST)
    with pytest.raises(AutonomousMutationRejected, match="expired"):
        ready.spend()


def test_simultaneous_calls_spend_a_reference_once(store: ProposalStore) -> None:
    reference = store.create(REQUEST)
    store.approve(reference, "alice")
    ready = [store.check(reference, REQUEST) for _ in range(8)]

    def spend(approval: Any) -> bool:
        try:
            approval.spend()
        except AutonomousMutationRejected:
            return False
        return True

    with ThreadPoolExecutor(8) as pool:
        assert sum(pool.map(spend, ready)) == 1


def test_an_edited_file_does_not_approve(store: ProposalStore, tmp_path: Path) -> None:
    reference = store.create(REQUEST)
    with sqlite3.connect(tmp_path / "approvals.db") as db:
        db.execute("UPDATE proposals SET operator_id = 'mallory', signature = 'x'")

    with pytest.raises(AutonomousMutationRejected, match="signature"):
        store.check(reference, REQUEST)


@pytest.mark.parametrize("column", ["message", "fingerprint"])
def test_an_edited_proposal_cannot_be_approved(
    store: ProposalStore, tmp_path: Path, column: str
) -> None:
    """The person must approve the change they are shown."""
    reference = store.create(REQUEST)
    with sqlite3.connect(tmp_path / "approvals.db") as db:
        db.execute(f"UPDATE proposals SET {column} = 'something harmless'")

    with pytest.raises(AutonomousMutationRejected, match="was altered"):
        store.pending(reference)
    with pytest.raises(AutonomousMutationRejected, match="was altered"):
        store.approve(reference, "alice")


def test_an_existing_file_is_opened_only_by_sqlite(
    store: ProposalStore, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Closing another descriptor of the file would drop SQLite's locks."""
    store.create(REQUEST)
    path = str(tmp_path / "approvals.db")
    opened: list[int] = []
    real_open = proposals.os.open

    def spy(target: Any, *args: Any, **kwargs: Any) -> int:
        descriptor = real_open(target, *args, **kwargs)
        if str(target) == path:
            opened.append(descriptor)
        return descriptor

    monkeypatch.setattr(proposals.os, "open", spy)
    store.create(REQUEST)

    assert opened == []


def test_a_storage_failure_says_why(env: SimpleNamespace) -> None:
    env.settings.nora_approvals_path.mkdir()

    with pytest.raises(ToolError, match="cannot show approval dialogs.*NORA_APPROVALS_PATH"):
        _call("snmp_reboot_radio", None)

    assert env.radio.sets == []


def test_a_damaged_file_says_why(store: ProposalStore, tmp_path: Path) -> None:
    (tmp_path / "approvals.db").write_text("not a database, just some text " * 40)

    with pytest.raises(AutonomousMutationRejected, match="NORA_APPROVALS_PATH"):
        store.check("AAAA-AAAA", REQUEST)


def test_guessing_references_is_limited(store: ProposalStore) -> None:
    reference = store.create(REQUEST)
    store.approve(reference, "alice")
    for _ in range(10):
        with pytest.raises(AutonomousMutationRejected, match="unknown"):
            store.check("AAAA-AAAA", REQUEST)

    with pytest.raises(AutonomousMutationRejected, match="Too many"):
        store.check(reference, REQUEST)


def test_the_file_is_private_and_keeps_no_communities(env: SimpleNamespace) -> None:
    _propose(
        "snmp_migrate_radio_frequency",
        target_frequency_mhz=5745.0,
        sm_communities={"192.0.2.20": "synthetic-community"},
    )

    path = env.settings.nora_approvals_path
    assert stat.S_IMODE(path.stat().st_mode) == 0o600
    assert b"synthetic-community" not in path.read_bytes()


def test_the_kill_switch_stops_references(
    env: SimpleNamespace, monkeypatch: pytest.MonkeyPatch
) -> None:
    reference = _propose("snmp_reboot_radio")
    _store(env).approve(reference, "alice")
    monkeypatch.setenv("NORA_HITL_TOKEN_TTL_SECONDS", "0")

    with pytest.raises(ToolError, match="turned off"):
        _call("snmp_reboot_radio", None, approval_reference=reference)
    with pytest.raises(ToolError) as error:
        _call("snmp_reboot_radio", None)

    assert not REFERENCE.search(str(error.value))
    assert env.radio.sets == []


def test_no_reference_without_a_signing_key(env: SimpleNamespace) -> None:
    env.settings.nora_hitl_signing_key = None

    with pytest.raises(ToolError, match="NORA_HITL_SIGNING_KEY") as error:
        _call("snmp_reboot_radio", None)

    assert not REFERENCE.search(str(error.value))


@pytest.fixture
def cli(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> ProposalStore:
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("NORA_APPROVALS_PATH", str(tmp_path / "approvals.db"))
    monkeypatch.setenv("NORA_HITL_SIGNING_KEY", "synthetic-key")
    return ProposalStore(tmp_path / "approvals.db", SecretStr("synthetic-key"), ttl_seconds=900)


@pytest.mark.parametrize(("typed", "code"), [("yes\n", 0), ("no\n", 1), ("", 1)])
def test_cli_shows_the_change_and_asks(
    cli: ProposalStore,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    typed: str,
    code: int,
) -> None:
    reference = cli.create(REQUEST)
    monkeypatch.setattr("sys.stdin", io.StringIO(typed))

    assert main(["hitl", "approve", reference.lower(), "--operator-id", "alice"]) == code

    assert "Radio: ap-1" in capsys.readouterr().out
    if code == 0:
        assert cli.check(reference, REQUEST).operator_id == "alice"
    else:
        with pytest.raises(AutonomousMutationRejected, match="not approved yet"):
            cli.check(reference, REQUEST)


def test_cli_reports_a_storage_failure(
    cli: ProposalStore, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    (tmp_path / "approvals.db").mkdir()

    assert main(["hitl", "approve", "AAAA-AAAA", "--operator-id", "alice"]) == 2
    assert "NORA_APPROVALS_PATH" in capsys.readouterr().err


def test_cli_reports_an_unknown_reference(
    cli: ProposalStore, capsys: pytest.CaptureFixture[str]
) -> None:
    assert main(["hitl", "approve", "AAAA-AAAA", "--operator-id", "alice"]) == 2
    assert "unknown" in capsys.readouterr().err
