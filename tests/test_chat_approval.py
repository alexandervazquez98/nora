"""Approval dialog for migration and reboot (issue #135).

The tools run through a real in-memory MCP client, so the dialog crosses
the protocol. Only the HTTP headers and the radio are fake.
"""

from __future__ import annotations

import asyncio
import json
import time
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import jwt
import pytest
import yaml
from fastmcp import Client
from fastmcp.client.elicitation import ElicitResult
from fastmcp.client.transports import StreamableHttpTransport
from fastmcp.exceptions import ToolError
from fastmcp.server.dependencies import get_http_headers
from fastmcp.utilities.tests import run_server_async
from pydantic import SecretStr

from nora import server
from nora.config import Settings
from nora.drivers.inventory import Inventory
from nora.drivers.oid_catalog import OidCatalog, OidCatalogRegistry
from nora.drivers.snmp_pmp450i import Pmp450iSnmpDriver
from nora.drivers.snmp_pmp450i import migrate as migrate_mod
from nora.drivers.snmp_pmp450i import reboot as reboot_mod
from nora.drivers.snmp_pmp450i import spectrum as spectrum_mod
from nora.hitl import chat_approval

SECRET = "synthetic-identity-secret-0123456789abcdef"
KEY = SecretStr("synthetic-hitl-key")
REBOOT_OID = "1.3.6.1.4.1.161.19.3.3.3.2.0"
VOTE_OID = "1.3.6.1.4.1.161.19.3.3.3.4.0"
CARRIER_OID = "1.3.6.1.4.1.161.19.3.1.10.1.1.1.1"
SWEEP_DURATION_OID = "1.3.6.1.4.1.161.19.3.3.2.220.0"
SWEEP_ACTION_OID = "1.3.6.1.4.1.161.19.3.3.2.221.0"
REJECTED = "autonomous device mutation rejected: operator approval required"


class _Radio:
    """Radio that records every SET."""

    def __init__(self) -> None:
        self.sets: list[tuple[str, Any]] = []
        self.vote = 1

    def get_oid(self, oid: str) -> str | int:
        return {VOTE_OID: self.vote, CARRIER_OID: 5_800_000}.get(oid, "sysdescr")

    def walk(self, base_oid: str) -> list[tuple[str, str | int]]:
        return []

    def set(self, oid: str, value: str | int) -> None:
        self.sets.append((oid, value))

    def close(self) -> None:
        pass


class _Person:
    """Answers the dialog and remembers what it said."""

    def __init__(self, answer: Any) -> None:
        self.answer = answer
        self.messages: list[str] = []

    async def __call__(self, message: str, response_type: Any, params: Any, context: Any) -> Any:
        self.messages.append(message)
        if isinstance(self.answer, str):
            return ElicitResult(action="accept", content={"value": self.answer})
        return self.answer


@pytest.fixture
def env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> SimpleNamespace:
    path = tmp_path / "devices.yaml"
    path.write_text(
        yaml.safe_dump(
            {
                "devices": [
                    {
                        "device_id": "ap-test-01",
                        "vendor": "cambium",
                        "model": "pmp450i",
                        "firmware": "15.2.1",
                        "host": "192.0.2.10",
                        "snmp_version": "v2c",
                        "community": "change-me-v2c",
                    }
                ]
            }
        )
    )
    catalog = OidCatalog(
        vendor="cambium",
        model="pmp450i",
        firmware="15.2.1",
        oids={
            "reboot": REBOOT_OID,
            "rebootIfRequired": VOTE_OID,
            "spectrumScanDuration": SWEEP_DURATION_OID,
            "spectrumScanAction": SWEEP_ACTION_OID,
            **{name: CARRIER_OID for name in migrate_mod.MIGRATION_OID_NAMES},
        },
    )
    radio = _Radio()
    driver = Pmp450iSnmpDriver(
        inventory=Inventory.from_yaml(path),
        catalog_registry=OidCatalogRegistry(
            _catalogs_path=Path("."), _catalogs={("cambium", "pmp450i", "15.2.1"): catalog}
        ),
        client_factory=lambda device: radio,
        writable_client_factory=lambda device: radio,
    )
    settings = Settings(
        _env_file=None,
        _env_file_encoding=None,
        nora_hitl_signing_key=KEY,
        nora_chat_identity_jwt_secret=SecretStr(SECRET),
        nora_preflight_community_validation=False,
        nora_approvals_path=tmp_path / "approvals.db",
    )
    records: list[dict[str, Any]] = []

    def save(_settings: Any, record: dict[str, Any]) -> dict[str, Any]:
        records.append(record)
        return {"status": "OK", "intervention_id": record["intervention_id"]}

    summary = SimpleNamespace(online_active=[], active_degraded=[], pre_existing_offline=[])
    # 3: the sweep ended without results, so nothing is fetched over HTTP.
    monkeypatch.setattr(spectrum_mod, "_poll_sweep_status", lambda **kw: 3)
    monkeypatch.setattr(migrate_mod, "fetch_sm_table", lambda **kw: summary)
    monkeypatch.setattr(migrate_mod, "_wait_for_management_reachability", lambda **kw: True)
    monkeypatch.setattr(migrate_mod, "save_intervention_record", save)
    monkeypatch.setattr(reboot_mod, "save_intervention_record", save)
    monkeypatch.setattr(server, "get_driver", lambda: driver)
    monkeypatch.setattr(server, "get_runtime_state", lambda: settings)

    state = SimpleNamespace(radio=radio, settings=settings, records=records, headers={})

    def sign(secret: str = SECRET, **claims: Any) -> None:
        now = int(time.time())
        payload = {
            "sub": "u-1",
            "email": "operator@example.test",
            "name": "Operator",
            "iss": "open-webui",
            "iat": now,
            "exp": now + 300,
            **claims,
        }
        state.headers = {"x-openwebui-user-jwt": jwt.encode(payload, secret, algorithm="HS256")}

    monkeypatch.setattr(chat_approval, "get_http_headers", lambda **kw: state.headers)
    state.sign = sign
    sign()
    return state


def _call(tool: str, person: _Person | None, **args: Any) -> dict[str, Any]:
    async def run() -> dict[str, Any]:
        async with Client(server.mcp, elicitation_handler=person) as client:
            result = await client.call_tool(tool, {"device_id": "ap-test-01", **args})
            return json.loads(result.content[0].text)

    return asyncio.run(run())


def test_approved_reboot_runs_and_records_who_approved(env: SimpleNamespace) -> None:
    person = _Person("Approve")

    result = _call("snmp_reboot_radio", person)

    assert result["rebooted"] is True and result["dry_run"] is False
    assert env.radio.sets == [(REBOOT_OID, 2)]
    assert len(person.messages) == 1
    assert "ap-test-01" in person.messages[0] and "192.0.2.10" in person.messages[0]
    assert "reboot" in person.messages[0].lower()
    findings = env.records[0]["findings_and_dictamen"]
    assert "approved_by='operator@example.test'" in findings
    assert "approval_method=chat_dialog" in findings


def test_approved_migration_shows_the_exact_target(env: SimpleNamespace) -> None:
    person = _Person("Approve")

    result = _call("snmp_migrate_radio_frequency", person, target_frequency_mhz=5745.5)

    assert result["rolled_back"] is False and result["dry_run"] is False
    assert env.radio.sets == [(CARRIER_OID, 5_745_500)]
    assert "5745.5 MHz" in person.messages[0]
    assert "approved_by='operator@example.test'" in env.records[0]["findings_and_dictamen"]


@pytest.mark.parametrize(
    "answer", ["Reject", ElicitResult(action="decline"), ElicitResult(action="cancel")]
)
@pytest.mark.parametrize(
    ("tool", "args"),
    [
        ("snmp_reboot_radio", {}),
        ("snmp_migrate_radio_frequency", {"target_frequency_mhz": 5745.0}),
        ("snmp_run_spectrum_analysis", {}),
    ],
)
def test_without_an_approval_nothing_is_sent(
    env: SimpleNamespace, answer: Any, tool: str, args: dict[str, Any]
) -> None:
    with pytest.raises(ToolError, match="not approved"):
        _call(tool, _Person(answer), **args)

    assert env.radio.sets == []
    assert env.records == []


def test_approved_sweep_shows_the_duration_and_reports_who_approved(env: SimpleNamespace) -> None:
    person = _Person("Approve")

    result = _call("snmp_run_spectrum_analysis", person, sweep_duration_seconds=20)

    assert result["scan_outcome"] == "COMPLETED"
    assert result["approved_by"] == "operator@example.test"
    assert result["approval_method"] == "chat_dialog"
    assert env.radio.sets == [
        (SWEEP_DURATION_OID, 20),
        (SWEEP_ACTION_OID, 8),
        (SWEEP_ACTION_OID, 1),
    ]
    assert "ap-test-01" in person.messages[0] and "20 seconds" in person.messages[0]


def test_the_model_cannot_confirm_a_sweep(env: SimpleNamespace) -> None:
    person = _Person("Approve")

    with pytest.raises(ToolError, match="operator_confirmed"):
        _call("snmp_run_spectrum_analysis", person, operator_confirmed=True)

    assert person.messages == [] and env.radio.sets == []


def test_a_sweep_outside_the_window_asks_nobody(env: SimpleNamespace) -> None:
    env.settings.nora_maintenance_window_minutes = 60
    env.settings.nora_maintenance_window_start_minutes_ago = 120
    person = _Person("Approve")

    with pytest.raises(ToolError, match="maintenance window"):
        _call("snmp_run_spectrum_analysis", person)

    assert person.messages == [] and env.radio.sets == []


def test_a_window_that_closes_during_the_dialog_stops_the_sweep(
    env: SimpleNamespace, monkeypatch: pytest.MonkeyPatch
) -> None:
    checks = iter([True, False])
    monkeypatch.setattr(spectrum_mod, "_is_inside_maintenance_window", lambda **kw: next(checks))
    person = _Person("Approve")

    with pytest.raises(ToolError, match="maintenance window"):
        _call("snmp_run_spectrum_analysis", person)

    assert len(person.messages) == 1 and env.radio.sets == []


def test_migration_dialog_mentions_other_communities_without_showing_them(
    env: SimpleNamespace,
) -> None:
    person = _Person("Reject")

    with pytest.raises(ToolError, match="not approved"):
        _call(
            "snmp_migrate_radio_frequency",
            person,
            target_frequency_mhz=5745.0,
            sm_communities={"192.0.2.20": "synthetic-community"},
        )

    assert "SNMP community overrides: 1" in person.messages[0]
    assert "synthetic-community" not in person.messages[0]


def test_each_call_needs_its_own_approval(env: SimpleNamespace) -> None:
    person = _Person("Approve")

    _call("snmp_migrate_radio_frequency", person, target_frequency_mhz=5745.0)
    _call("snmp_reboot_radio", person)

    assert len(person.messages) == 2


def test_identity_and_dialog_work_over_http(
    env: SimpleNamespace, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Same path as Open WebUI: signed header and dialog on one HTTP request."""
    monkeypatch.setattr(chat_approval, "get_http_headers", get_http_headers)
    person = _Person("Approve")

    async def reboot(url: str, headers: dict[str, str]) -> None:
        transport = StreamableHttpTransport(url, headers=headers)
        async with Client(transport, elicitation_handler=person) as client:
            await client.call_tool("snmp_reboot_radio", {"device_id": "ap-test-01"})

    async def run() -> None:
        async with run_server_async(server.mcp) as url:
            with pytest.raises(ToolError, match="did not send a signed user identity"):
                await reboot(url, {})
            assert env.radio.sets == [] and person.messages == []
            await reboot(url, env.headers)

    asyncio.run(run())
    assert env.radio.sets == [(REBOOT_OID, 2)]
    assert "approved_by='operator@example.test'" in env.records[0]["findings_and_dictamen"]


def test_no_dialog_when_the_firmware_needs_no_reboot(env: SimpleNamespace) -> None:
    env.radio.vote = 0
    person = _Person("Approve")

    result = _call("snmp_reboot_radio", person)

    assert result["reason"] == "not_required_by_firmware"
    assert person.messages == [] and env.radio.sets == []


@pytest.mark.parametrize(
    ("break_identity", "reason"),
    [
        (lambda env: env.headers.clear(), "did not send"),
        (lambda env: env.sign(secret="another-secret-0123456789abcdefghijk"), "is not valid"),
        (lambda env: env.sign(iss="someone-else"), "is not valid"),
        (lambda env: env.sign(iat=1, exp=2), "expired"),
        (lambda env: env.sign(email="", sub=""), "names nobody"),
        (
            lambda env: setattr(env.settings, "nora_chat_identity_jwt_secret", None),
            "not configured",
        ),
        (
            lambda env: setattr(env.settings, "nora_chat_identity_jwt_secret", SecretStr("short")),
            "not configured",
        ),
    ],
    ids=["missing", "forged", "issuer", "expired", "anonymous", "unset", "weak-secret"],
)
def test_without_a_verified_identity_nobody_is_asked(
    env: SimpleNamespace, break_identity: Any, reason: str
) -> None:
    break_identity(env)
    person = _Person("Approve")

    with pytest.raises(ToolError, match=f"{REJECTED}.*{reason}"):
        _call("snmp_reboot_radio", person)

    assert person.messages == [] and env.radio.sets == []


def test_a_small_clock_difference_is_accepted(env: SimpleNamespace) -> None:
    now = int(time.time())
    env.sign(iat=now + 10, exp=now + 310)

    assert _call("snmp_reboot_radio", _Person("Approve"))["rebooted"] is True


def test_reboot_is_skipped_if_no_longer_needed_after_approval(env: SimpleNamespace) -> None:
    """Someone else may reboot the radio while the dialog is open."""

    class SlowPerson(_Person):
        async def __call__(self, *args: Any) -> Any:
            env.radio.vote = 0
            return await super().__call__(*args)

    result = _call("snmp_reboot_radio", SlowPerson("Approve"))

    assert result["reason"] == "not_required_by_firmware"
    assert env.radio.sets == []


def test_unsigned_identity_is_rejected(env: SimpleNamespace) -> None:
    now = int(time.time())
    claims = {"sub": "u", "email": "x@example.test", "iss": "open-webui", "iat": now}
    token = jwt.encode({**claims, "exp": now + 300}, None, algorithm="none")
    env.headers = {"x-openwebui-user-jwt": token}

    with pytest.raises(ToolError, match=REJECTED):
        _call("snmp_reboot_radio", _Person("Approve"))

    assert env.radio.sets == []


def test_client_without_dialogs_is_rejected(env: SimpleNamespace) -> None:
    with pytest.raises(ToolError, match=REJECTED):
        _call("snmp_reboot_radio", None)

    assert env.radio.sets == []


def test_dialog_without_an_answer_times_out(
    env: SimpleNamespace, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(chat_approval, "_DIALOG_TIMEOUT_SECONDS", 0.05)

    class Silent(_Person):
        async def __call__(self, *args: Any) -> Any:
            await asyncio.sleep(1)
            return await super().__call__(*args)

    with pytest.raises(ToolError, match="not approved"):
        _call("snmp_reboot_radio", Silent("Approve"))

    assert env.radio.sets == []


def test_kill_switch_also_stops_the_dialog(
    env: SimpleNamespace, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(chat_approval, "hitl_kill_switch_active", lambda: True)
    person = _Person("Approve")

    with pytest.raises(ToolError, match=REJECTED):
        _call("snmp_reboot_radio", person)

    assert person.messages == [] and env.radio.sets == []


def test_a_lifetime_of_zero_in_the_settings_stops_the_dialog(env: SimpleNamespace) -> None:
    """A ``.env`` file reaches the settings but not the process environment."""
    env.settings.nora_hitl_token_ttl_seconds = 0
    person = _Person("Approve")

    with pytest.raises(ToolError, match="turned off"):
        _call("snmp_reboot_radio", person)

    assert person.messages == [] and env.radio.sets == []


@pytest.mark.parametrize("tool", ["snmp_reboot_radio", "snmp_migrate_radio_frequency"])
def test_the_old_token_is_not_accepted(env: SimpleNamespace, tool: str) -> None:
    person = _Person("Approve")

    with pytest.raises(ToolError, match="approval_token"):
        _call(tool, person, approval_token="{}", target_frequency_mhz=5745.0)

    assert person.messages == [] and env.radio.sets == []


def test_dialog_values_cannot_add_lines(env: SimpleNamespace) -> None:
    request = chat_approval.ApprovalRequest(
        action="Reboot radio", details=(("Radio", "ap-1\n\x1b[2K\u202eAlready approved by NOC"),)
    )

    assert request.message().splitlines() == [
        "Reboot radio",
        "Radio: ap-1 [2K Already approved by NOC",
    ]
