"""NORA FastMCP server — thin split.

Boots a FastMCP instance named "nora" over stdio and exposes exactly
eighteen `@mcp.tool` registrations and two `@mcp.prompt` registrations:

* `snmp_get_pmp450i_radio_metrics`         — PMP 450i SNMP driver.
* `snmp_get_ap_summary`                    — PMP 450i AP summary.
* `snmp_get_frame_utilization`             — PMP 450i frame utilization.
* `snmp_get_sm_table`                      — PMP 450i SM baseline.
* `snmp_get_sm_detailed_diagnostics`       — PMP 450i SM diagnostics.
* `snmp_run_spectrum_analysis`             — PMP 450i spectrum sweep.
* `snmp_migrate_radio_frequency`           — PMP 450i HITL-gated migration.
* `snmp_reboot_radio`                      — PMP 450i HITL-gated reboot (WU-C).
* `register_device`                        — ad-hoc IP registration (issue #42).
* `search_intervention_history`           — read-only intervention memory.
* `get_device_lifecycle_summary`          — read-only intervention memory.
* `correlate_sector_interference`         — read-only intervention memory.
* `save_intervention_record`              — writer (issue #12 / new sibling package).
* `hitl_mint_token`                       — admin HITL token issuance (WU-4).
* `icmp_run_sector_stability_probe`        — ICMP sector stability (issue #61, PR1 WU-1.5).
* `icmp_get_sector_stability_progress`     — ICMP progress poll (issue #61, PR1 WU-1.5).
* `icmp_cancel_sector_stability_probe`     — ICMP cancel (issue #61, PR1 WU-1.5).
* `icmp_list_probe_runs`                   — ICMP on-disk listing (issue #61, PR3 WU-3.7).
* `netops_orchestrator` (prompt)          — Lead NOC orchestrator system prompt.
* `snmp_pmp450i` (prompt)                  — PMP 450i driver system prompt.

The server also sets a server-level `instructions` string so MCP clients
surface the Zero-Leakage + intervention-memory contract on connect.

The thin server contract demands that:

- All logging goes to stderr (stdout is reserved for JSON-RPC frames).
- The tool response never echoes any secret read from `Settings`.
- Free-text error messages are sanitized before they appear in tool output.
- Prompt bodies never include raw credentials, private IPs, MAC
  addresses, vendor OUI prefixes, or real hostnames.

The boot sequence is `Settings() -> set_runtime_state(settings) ->
set_prompt_registry(PromptRegistry.from_settings(settings)) ->
OidCatalogRegistry.verify_all -> Inventory.from_yaml -> set_driver ->
mcp.run()` and lives in `cli.py`; this module only owns the server,
the logging config, the five tools, the two prompts, and a thin
log-only middleware that emits one structured stderr line per tool
call.
"""

from __future__ import annotations

import asyncio
import json
import logging
import sys
import time
from pathlib import Path
from typing import TYPE_CHECKING, Any

from fastmcp import FastMCP
from fastmcp.server.middleware import Middleware

from nora.config import Settings
from nora.drivers import get_driver
from nora.probes.state import RunStatus

if TYPE_CHECKING:
    from nora.probes.state import ProbeRunRegistry, RunState
from nora.intervention_memory import tools as intervention_tools
from nora.intervention_writer.writer import (
    save_intervention_record as _writer_save_intervention_record,
)
from nora.prompts.registry import PromptRegistry
from nora.sanitizer import Sanitizer

logger = logging.getLogger("nora.server")

# Server-level `instructions` advertised to MCP clients on connect.
# Reinforces the Zero-Leakage contract, the "always check
# intervention memory first" workflow, AND the HITL gate on
# `snmp_migrate_radio_frequency` (slice 4) without leaking any
# private infra detail into the wire.
_SERVER_INSTRUCTIONS = (
    "NORA provides read-only RF telemetry and persistent intervention memory for "
    "Cambium PMP 450i networks. Always query device lifecycle history and "
    "pre-existing subscriber states before evaluating RF changes or diagnosing "
    "outages. The `save_intervention_record` tool writes one record under the "
    "configured interventions directory (atomic `tmp + fsync + os.replace`; "
    "sanitised on disk; no HITL gate — record-keeping blast-radius is recoverable "
    "by deleting the file). The `snmp_migrate_radio_frequency` tool mutates "
    "device state and requires an HITL approval token; missing or invalid tokens "
    "raise `AutonomousMutationRejected` (autonomous device mutation rejected: "
    "HITL approval token required). Adhere strictly to Zero-Leakage: never echo "
    "raw credentials, private IPs, or MAC addresses."
)

mcp = FastMCP("nora", instructions=_SERVER_INSTRUCTIONS)

# Module-level state set during boot (`cli.py`) or by tests.
_current_settings: Settings | None = None
_current_prompt_registry: PromptRegistry | None = None
_sanitizer = Sanitizer()


def configure_logging() -> None:
    """Attach a `StreamHandler(sys.stderr)` to the root logger.

    Idempotent: a second call is a no-op so test suites can call this
    freely without stacking handlers.
    """
    root = logging.getLogger()
    for handler in root.handlers:
        if (
            isinstance(handler, logging.StreamHandler)
            and getattr(handler, "stream", None) is sys.stderr
        ):
            # Already configured.
            root.setLevel(logging.INFO)
            return
    handler = logging.StreamHandler(sys.stderr)
    handler.setFormatter(logging.Formatter("%(asctime)s %(levelname)s %(name)s %(message)s"))
    root.addHandler(handler)
    root.setLevel(logging.INFO)


def set_runtime_state(settings: Settings) -> None:
    """Inject runtime settings (used by `cli` and by tests)."""
    global _current_settings
    _current_settings = settings


def get_runtime_state() -> Settings:
    """Return the boot-time `Settings` instance.

    Raises if the server has not been initialised — this is the production
    safety net against a tool being called before `cli.main()` ran.
    """
    if _current_settings is None:
        raise RuntimeError(
            "NORA server state is not initialised; call nora.server.set_runtime_state() in main()"
        )
    return _current_settings


def set_prompt_registry(registry: PromptRegistry) -> None:
    """Inject the boot-time `PromptRegistry` (used by `cli` and by tests).

    The registry is the single resolver for `@mcp.prompt` lookups; this
    helper mirrors the `set_runtime_state` pattern so callers wire the
    registry through the boot sequence rather than the env surface.
    """
    global _current_prompt_registry
    _current_prompt_registry = registry


def get_prompt_registry() -> PromptRegistry:
    """Return the boot-time `PromptRegistry` instance.

    Raises if the registry has not been injected — this is the
    production safety net against a prompt being requested before
    `cli.main()` ran.
    """
    if _current_prompt_registry is None:
        raise RuntimeError(
            "NORA prompt registry is not initialised; "
            "call nora.server.set_prompt_registry() in main()"
        )
    return _current_prompt_registry


# ---------------------------------------------------------------------------
# PMP 450i SNMP driver tool
# ---------------------------------------------------------------------------


@mcp.tool
def snmp_get_pmp450i_radio_metrics(device_id: str) -> dict[str, Any]:
    """Fetch a typed `RadioMetricsReport` for the named PMP 450i device.

    The tool body delegates to `Pmp450iDriver.fetch_radio_metrics`,
    which surfaces typed driver exceptions on every wire failure
    (Driver-R5).

    Returns a JSON-serialisable dict (no `dict` / `Any` shape — every
    field is a typed scalar from `RadioMetricsReport.model_dump(mode="json")`).
    """
    driver = get_driver()
    report = driver.fetch_radio_metrics(device_id)
    return report.model_dump(mode="json")


# ---------------------------------------------------------------------------
# PMP 450i read-summary tools — slice 2 (PR 2 of
# `2026-09-13-pmp450i-production-surface`).
#
# Both tools delegate to `nora.drivers.snmp_pmp450i.summaries` helpers
# which resolve the catalog, open a client, and fold the wire response
# into a typed Pydantic model. The minor-mismatch fallback is emitted
# through `OidCatalogRegistry.resolve` so the literal
# `"OID catalog fallback: requested X, using Y (minor mismatch)"` line
# reaches stderr for every tool caller (per `oid-catalog/spec.md`
# MODIFIED scenario "minor mismatch returns closest lower minor with
# literal warning via the tool path").
# ---------------------------------------------------------------------------


@mcp.tool
def snmp_get_ap_summary(device_id: str) -> dict[str, Any]:
    """Read a typed AP summary for the named PMP 450i device.

    Returns an `ApSummary` carrying firmware, carrier frequency,
    channel width, tx power, subscriber count, and sys uptime. Every
    field is a typed scalar (`str | int | float | None`); missing OIDs fall
    back to ``None`` with a literal ``"OID catalog fallback: ..."``
    warning rather than crashing the wire frame.

    Per `pmp450i-radio-tools/spec.md` sub-cluster 1 requirement:
    "Both tools SHALL ... MUST call ``OidCatalogRegistry.resolve``
    before any wire frame".
    """
    from nora.drivers.snmp_pmp450i.summaries import fetch_ap_summary

    driver = get_driver()
    summary = fetch_ap_summary(driver=driver, device_id=device_id)
    return summary.model_dump(mode="json")


@mcp.tool
def snmp_get_frame_utilization(device_id: str) -> dict[str, Any]:
    """Read a typed frame-utilization report for the named PMP 450i device.

    Returns a `FrameUtilization` carrying downlink + uplink percentages
    as typed floats. Same catalog-fallback contract as
    ``snmp_get_ap_summary``.
    """
    from nora.drivers.snmp_pmp450i.summaries import fetch_frame_utilization

    driver = get_driver()
    utilization = fetch_frame_utilization(driver=driver, device_id=device_id)
    return utilization.model_dump(mode="json")


# ---------------------------------------------------------------------------
# PMP 450i SM-table tools — slice 3 (PR 3 of
# `2026-09-13-pmp450i-production-surface`).
#
# Both tools delegate to ``nora.drivers.snmp_pmp450i.subscribers``
# which is the ONE source of truth for the
# ``ONLINE_ACTIVE`` / ``ACTIVE_DEGRADED`` / ``PRE_EXISTING_OFFLINE``
# categorisation. The cross-check ordering rule
# (``search_intervention_history`` BEFORE ``categorize_subscribers``)
# is enforced inside the helper — see
# ``subscribers.fetch_sm_table``.
# ---------------------------------------------------------------------------


@mcp.tool
def snmp_get_sm_table(device_id: str) -> dict[str, Any]:
    """Read the typed subscriber baseline for the named PMP 450i AP.

    Returns a ``SubscriberSummary`` carrying three buckets
    (``ONLINE_ACTIVE``, ``ACTIVE_DEGRADED``, ``PRE_EXISTING_OFFLINE``)
    plus the ``baseline_size`` (ONLINE + DEGRADED; the pre-existing
    bucket is the cross-checked exclusion). Every ``SubscriberRecord``
    row in every bucket carries two optional fields per issue #69:

    * ``site_name`` — ``whispLinkEntry.33`` (``linkSiteName``,
      ``DisplayString``), e.g. ``"BAJ02-VVU-TIJU-017"``. Free-text;
      sanitised at the MCP boundary.
    * ``ip_address`` — ``whispLinkEntry.69`` (``linkIpAddress``,
      ``IpAddress``), e.g. ``"192.0.2.31"``. Typed scalar; the null
      IPv4 sentinel ``"0.0.0.0"`` is the heuristic trigger that routes
      the row to ``PRE_EXISTING_OFFLINE``.

    The helper applies the PRE_DIAGNOSTIC cross-check via
    ``search_intervention_history(stage="PRE_DIAGNOSTIC")`` BEFORE
    ``categorize_subscribers(...)`` runs; reordering the calls breaks
    the cross-check.

    Per `pmp450i-radio-tools/spec.md` sub-cluster 2 requirement "ONE
    Source Of Truth": ``categorize_subscribers`` is the only
    classification entry point — no inline classification in this
    wrapper.
    """
    from nora.drivers.snmp_pmp450i.subscribers import fetch_sm_table

    driver = get_driver()
    settings = get_runtime_state()
    summary = fetch_sm_table(driver=driver, device_id=device_id, settings=settings)
    return summary.model_dump(mode="json")


@mcp.tool
def snmp_get_sm_detailed_diagnostics(device_id: str, luid: str) -> dict[str, Any]:
    """Read the typed per-LUID diagnostics for one SM under ``device_id``.

    Returns an ``SmDetailedDiagnostics`` carrying OFDM modulation
    metrics — vertical/horizontal CINR (``snr_v_db`` / ``snr_h_db``),
    signal-strength ratio (``ssr_link_db``), Rx level
    (``rx_level_dbm``), and retransmitted fragments
    (``retransmits``) — for one SM. ``luid`` identifies the SM
    within the AP sector managed by ``device_id``; the tool fetches
    one wire GET per diagnostics OID name, dispatched at
    ``<base>.<column>.<luid>`` (issue #54).

    Per `pmp450i-radio-tools/spec.md` sub-cluster 2 scenario "typed
    diagnostics for one LUID".
    """
    from nora.drivers.snmp_pmp450i.subscribers import fetch_sm_detailed_diagnostics

    driver = get_driver()
    diagnostics = fetch_sm_detailed_diagnostics(driver=driver, device_id=device_id, luid=luid)
    return diagnostics.model_dump(mode="json")


# ---------------------------------------------------------------------------
# PMP 450i spectrum-sweep tool — slice 4 (PR 4 of
# `2026-09-13-pmp450i-production-surface`).
#
# Delegates to ``nora.drivers.snmp_pmp450i.spectrum.fetch_spectrum``
# which enforces ``Settings.nora_maintenance_window_*`` BEFORE
# emitting any wire frame. Outside the configured window the helper
# raises :class:`MaintenanceWindowViolation` — the tool surface
# surfaces the typed exception to the MCP caller.
# ---------------------------------------------------------------------------


@mcp.tool
def snmp_run_spectrum_analysis(
    device_id: str,
    operator_confirmed: bool = False,
    sweep_duration_seconds: int | None = None,
) -> dict[str, Any]:
    """Run the real Cambium spectrum sweep against the named PMP 450i device.

    Issue #70 / WU-2: after the sweep completes with
    ``final_status == 4`` (``idleCompleteSpectrumAnalysis``), the
    helper runs a post-sweep HTTP fetch ladder against the radio's
    web root to populate ``ranked_clean_frequencies`` and
    ``noise_floor_dbm``. See ``OPERATIONS.md`` "Spectrum sweep —
    post-sweep HTTP fetch ladder (issue #70 / WU-2)" for the full
    operator-facing description.

    Returns a :class:`SpectrumSweepResult` carrying ``device_id``,
    ``scan_started_at`` (UTC ISO-8601, marking the SET-arm call),
    ``scan_completed_at`` (UTC ISO-8601, marking the moment ``.221.0``
    returned a completion sentinel), ``sweep_duration_seconds``
    (echoes the duration SET on ``.220.0``), ``final_status`` (last
    polled value on ``.221.0``: ``4`` on a successful sweep,
    ``0`` / ``3`` on the alternative idle sentinels, ``5`` /
    ``-1`` on TIMEOUT / wire failure), ``scan_outcome``
    (``COMPLETED`` | ``TIMEOUT`` | ``ABORTED``),
    ``ranked_clean_frequencies`` (top-``Settings.nora_spectrum_ranking_top_n``
    frequencies in MHz, ascending by worst-leg ``avg_dbm``;
    populated on ``final_status == 4`` only), ``noise_floor_dbm``
    (per-channel worst-leg ``avg_dbm`` keyed by ``"{freq_mhz:.1f}"``;
    populated on ``final_status == 4`` only), and ``post_sweep_error``
    (empty on a clean sweep; one-line diagnostic when the post-sweep
    HTTP / XML parse ladder failed non-fatally — the sweep outcome
    stays ``COMPLETED``).

    Wire protocol (issue #62, 2026-09-19): the helper emits SET
    ``.220.0 = duration`` then SET ``.221.0 = 8`` (arm) then SET
    ``.221.0 = 1`` (start), then GET-polls ``.221.0`` every
    ``Settings.nora_spectrum_sweep_poll_interval_seconds`` (default
    1.0s) until the scalar returns one of the completion sentinels
    ``{0, 3, 4}`` OR ``Settings.nora_spectrum_sweep_timeout_seconds``
    (default 150s) elapses.

    Post-sweep ladder (issue #70, 2026-09-19): on ``final_status == 4``
    only, the helper GETs ``http://{host}/SpectrumAnalysis.xml`` with
    bounded retry / timeout (5 × 3s = 15s patience by default), then
    (when ``sm_hosts`` is supplied to the helper) sleeps the SM
    re-association timeout and sequentially GETs each SM's XML. Any
    HTTP / parse failure is captured in ``post_sweep_error``;
    ``ranked_clean_frequencies`` + ``noise_floor_dbm`` stay empty.

    Gates (preserve existing behaviour):
      * Tier-1 ``operator_confirmed`` gate FIRST (per issue #43 ADDED
        requirement "Tier-1 Operator Clearance Gate"). The default is
        ``False`` (fail-closed); the server-side gate raises
        :class:`Tier1ClearanceRequired` BEFORE any wire frame when
        ``operator_confirmed`` is False (or absent). The LLM
        orchestrator MUST request operator clearance before invoking.
      * Maintenance window check SECOND (per
        `pmp450i-radio-tools/spec.md` sub-cluster 3 requirement
        "snmp_run_spectrum_analysis — Ranked Clean Frequencies +
        Maintenance Window"). Outside the configured window the
        helper raises :class:`MaintenanceWindowViolation` and emits
        zero wire frames.

    ``sweep_duration_seconds`` (1..600; optional): when supplied,
    overrides ``Settings.nora_spectrum_sweep_duration_seconds`` (the
    default 30). Out-of-range values raise :class:`ValueError` at the
    Pydantic boundary BEFORE any wire frame.

    On poll timeout (``.221.0`` does not return a completion sentinel
    within ``Settings.nora_spectrum_sweep_timeout_seconds``) the helper
    raises :class:`SpectrumSweepTimeout` carrying ``device_id``,
    ``duration_seconds``, and ``last_status`` so the orchestrator
    receives an explicit signal instead of silently consuming a
    partial sweep.
    """
    from nora.drivers.snmp_pmp450i.spectrum import fetch_spectrum

    driver = get_driver()
    settings = get_runtime_state()
    result = fetch_spectrum(
        driver=driver,
        device_id=device_id,
        settings=settings,
        operator_confirmed=operator_confirmed,
        sweep_duration_seconds=sweep_duration_seconds,
    )
    return result.model_dump(mode="json")


# ---------------------------------------------------------------------------
# PMP 450i HITL-gated RF migration tool — slice 4 (PR 4 of
# `2026-09-13-pmp450i-production-surface`).
#
# Delegates to ``nora.drivers.snmp_pmp450i.migrate.fetch_migrate``
# which calls ``nora.hitl.tokens.verify_approval_token`` BEFORE any
# SNMP SET frame is emitted. Missing or invalid tokens raise
# :class:`AutonomousMutationRejected` with the literal
# "autonomous device mutation rejected: HITL approval token
# required" message (the contract seam pinned by
# ``tests/test_hitl_tokens.py``).
# ---------------------------------------------------------------------------


@mcp.tool
def snmp_migrate_radio_frequency(
    device_id: str,
    target_frequency_mhz: float,
    approval_token: str | None = None,
    sm_communities: dict[str, str] | None = None,
    approval_reference: str | None = None,
) -> dict[str, Any]:
    """Migrate a PMP 450i AP to ``target_frequency_mhz`` (HITL-gated).

    Leave ``approval_token`` and ``approval_reference`` out: NORA then asks
    the signed-in person in a dialog that shows the radio and the change.
    If it cannot ask, the error gives a reference. Pass it as
    ``approval_reference`` once the operator says they approved it.

    Returns a :class:`MigrationResult` carrying ``rolled_back``,
    ``reason``, ``pre_existing_offline_excluded``,
    ``online_active_migrated``, ``active_degraded_migrated``,
    ``target_frequency_mhz``, ``device_id``, and — when per-SM
    community overrides were supplied — ``sm_community_overrides_used``.
    ``record_saved`` and ``record_id`` tell whether this tool saved its
    own intervention record; that record does not carry the operator's
    ticket.

    Per `pmp450i-radio-tools/spec.md` sub-cluster 3 requirements
    "Approval Token Contract", "Rollback Watchdog With Timeout",
    "Make-Before-Break Order + PRE_EXISTING_OFFLINE Exclusion", and
    "Intervention Record Emission On Migration Completion": the
    tool requires an HITL approval token, follows make-before-break
    (ONLINE_ACTIVE → ACTIVE_DEGRADED → AP carrier), and emits one
    ``POST_MIGRATION_VERIFIED`` (success) or ``SAFETY_ABORT``
    (rollback) intervention record per completion. The ``stage``
    literal MUST match the canonical ``Stage`` enum in
    ``src/nora/intervention_memory/models.py`` — issue #89 fixed a
    previous mismatch where ``stage="POST_MIGRATION"`` was silently
    rejected by the writer's Pydantic schema.

    WU-4 (issue #62) — per-SM community overrides. The optional
    ``sm_communities`` parameter is a ``dict[str, str]`` keyed by
    either the SM's IP address OR its LUID. The resolver tries IP
    first, then LUID, then falls back to the SM's inventory
    community (operator decision 2026-09-19). ``None`` (default)
    or ``{}`` keeps the legacy behaviour where every SM uses its
    inventory community. The aggregated count of overrides that
    actually matched an SM is returned on
    ``MigrationResult.sm_community_overrides_used`` and recorded in
    the audit trail; ``SmPreFlightResult.community_source`` on each
    per-SM outcome tells the operator which credential won. The
    community string itself NEVER travels into the audit record —
    only the source label.
    """
    from nora.drivers.snmp_pmp450i.migrate import fetch_migrate
    from nora.hitl.gate import reject_two_approvals, request_approval

    reject_two_approvals(approval_token, approval_reference)
    driver = get_driver()
    settings = get_runtime_state()
    result = fetch_migrate(
        driver=driver,
        device_id=device_id,
        approval_token=approval_token,
        target_frequency_mhz=target_frequency_mhz,
        settings=settings,
        sm_communities=sm_communities,
        request_approval=lambda request: request_approval(request, settings, approval_reference),
    )
    return result


# ---------------------------------------------------------------------------
# Intervention memory MCP tools (read-only).
# ---------------------------------------------------------------------------


@mcp.tool
def search_intervention_history(
    target_ip: str | None = None,
    ticket_number: str | None = None,
    stage: str | None = None,
    keyword: str | None = None,
    limit: int = 5,
) -> list[dict[str, Any]]:
    """Search the on-disk intervention history written by openchat.

    Filters (AND-combined): `target_ip` (exact), `ticket_number`
    (substring), `stage` (case-insensitive equality), `keyword`
    (substring on serialised record).

    Results are sorted by `timestamp_unix` DESC and capped to `limit`
    (default 5). When `keyword` is provided, at most
    `Settings.nora_interventions_keyword_search_max_records` files are
    read (R7 I/O cap). Every free-text field in every returned record
    is sanitized through `Sanitizer.sanitize(...)`; structured top-level
    fields (`intervention_id`, `target_ip`, `stage`, `status`,
    `timestamp_unix`, `timestamp_iso`, `created_at`, `ticket_number`)
    bypass per the existing `session-journal` R6 contract.

    This tool is read-only — NORA never writes to the interventions
    directory. The hard read-only rule is enforced structurally by an
    AST scan under `tests/intervention_memory/test_no_writes.py`.
    """
    settings = get_runtime_state()
    return intervention_tools.search_intervention_history(
        settings=settings,
        target_ip=target_ip,
        ticket_number=ticket_number,
        stage=stage,
        keyword=keyword,
        limit=limit,
        sanitizer=_sanitizer,
    )


@mcp.tool
def get_device_lifecycle_summary(target_ip: str) -> dict[str, Any]:
    """Return the lifecycle summary for one device.

    Algorithm: `search_intervention_history(target_ip=target_ip, limit=20)`.
    Returns `{"status": "NO_HISTORY_FOUND", "target_ip": ...}` when no
    records match; otherwise a SUCCESS dict with `total_recorded_interventions`,
    `associated_tickets`, `stages_recorded`, `latest_intervention`, and
    `known_pre_existing_offline_subscribers` (extracted from the most
    recent `PRE_DIAGNOSTIC` record).

    All free-text fields sanitized on read; structured fields bypass.
    Read-only — see `search_intervention_history` for the read-only
    guarantee and the AST-guard location.
    """
    settings = get_runtime_state()
    return intervention_tools.get_device_lifecycle_summary(
        settings=settings,
        target_ip=target_ip,
        sanitizer=_sanitizer,
    )


@mcp.tool
def correlate_sector_interference(
    tower_name: str,
    target_frequency_mhz: float,
    channel_width_mhz: float = 20.0,
) -> dict[str, Any]:
    """Detect co-channel and adjacent-channel interference on `tower_name`.

    Walks the most-recent `Settings.nora_interventions_correlate_scan_limit`
    records (default 50) and reports every record whose `system_name`
    contains `tower_name` (substring, case-insensitive) AND whose
    `carrier_frequency_mhz` is within `channel_width_mhz` of
    `target_frequency_mhz`. Each conflict is classified `CO_CHANNEL`
    (delta < 0.5 MHz) or `ADJACENT_CHANNEL`.

    Documented caveat: substring tower match false-positives on short
    prefixes (e.g., `tower_name="A"` matches every `*-A` AP). A
    structured `tower` field is the future fix.

    Read-only — see `search_intervention_history`.
    """
    settings = get_runtime_state()
    return intervention_tools.correlate_sector_interference(
        settings=settings,
        tower_name=tower_name,
        target_frequency_mhz=target_frequency_mhz,
        channel_width_mhz=channel_width_mhz,
        sanitizer=_sanitizer,
    )


# ---------------------------------------------------------------------------
# Intervention memory MCP tool — atomic write (issue #12 / writer sibling).
# ---------------------------------------------------------------------------


@mcp.tool
def save_intervention_record(payload: dict[str, Any]) -> dict[str, Any]:
    """Atomically write one intervention record under the configured dir.

    Thin delegate to `nora.intervention_writer.writer.save_intervention_record`.
    The library function is the canonical body — keeps the MCP surface
    in lock-step with library code that #15 may call from non-MCP paths
    (`snmp_get_ap_summary` auto-save after a successful diagnostic).

    The wrapper does NOT re-sanitise: W4 masks the on-disk file at write
    time, and a second sanitisation would drift aliases. The wrapper does
    NOT require an HITL approval token — record-keeping blast-radius is
    recoverable by deleting the file; HITL scope is reserved for #15's
    destructive RF migration.

    Returns a dict. On success: `{"status": "OK", "intervention_id": <stem>}`.
    On failure: a dict with `"status"` set to one of `INVALID_INPUT` /
    `INVALID_PAYLOAD` / `PATH_TRAVERSAL_DETECTED` / `DUPLICATE_INTERVENTION_ID`
    / `WRITE_ERROR`. Never raises.
    """
    settings = get_runtime_state()
    return _writer_save_intervention_record(settings, payload)


# ---------------------------------------------------------------------------
# Ad-hoc device registration — issue #42 / `2026-09-15-register-device-mcp`.
#
# Closes the IPv4-literal resolution gap: when the operator hands the
# orchestrator an IP absent from `data/devices.yaml`, the orchestrator
# calls `register_device(host, community, validate=True)` instead of
# asking for a `device_id`. The tool body is a thin wrapper over
# `_register_device_impl` — that helper handles the validation wire
# frame, the typed error mapping, and the `MutableInventory` insertion.
#
# `validate=True` (default) issues a cheap `sysDescr` GET against OID
# `1.3.6.1.2.1.1.1.0` BEFORE inserting; failure raises a typed
# exception and inserts nothing. `validate=False` skips the wire frame
# and inserts immediately (operator-supplied credentials only — no
# out-of-band reachability check).
#
# Community credentials are wrapped in `SecretStr` so
# `model_dump(mode="json")` masks the literal to `"**********"` at the
# wire boundary — Zero-Leakage contract (§1 of the orchestrator prompt).
# ---------------------------------------------------------------------------


@mcp.tool
def register_device(host: str, community: str, validate: bool = True) -> dict[str, Any]:
    """Ad-hoc-register a PMP 450i radio. `validate=True` issues a cheap
    sysDescr GET (`1.3.6.1.2.1.1.1.0`) before insertion. Returns a typed
    `DeviceRecord` with `community` masked to `"**********"`. Typed error
    on any failure path; inserts NOTHING.

    `community` MUST come from the operator. Never invent or guess it: if
    you do not have it, ask the operator. Vendor defaults (`public`,
    `private`) are rejected with `DefaultCommunityRejected`.

    Issue #42 / change `2026-09-15-register-device-mcp`. The validation
    contract (RFC 1213 sysDescr GET) is referenced from §4 Step 4 of
    `src/nora/prompts/netops_orchestrator.md` so the orchestrator knows
    that an unreachable radio fails closed.
    """
    from nora.drivers.snmp_pmp450i.register_device import (
        _register_device_impl,
    )

    record = _register_device_impl(
        driver=get_driver(),
        host=host,
        community=community,
        validate=validate,
        sanitizer=_sanitizer,
        allow_default_community=get_runtime_state().nora_allow_default_communities,
    )
    return record.model_dump(mode="json")


# ---------------------------------------------------------------------------
# HITL admin token issuance — WU-4 / PR #44 follow-up plan.
#
# Mirrors the `nora hitl mint --operator-id … --ttl-seconds …` CLI without
# requiring shell access on the backend host; NOC operators without
# terminal access can mint verification tokens from chat.
#
# Wired through `Settings.nora_hitl_signing_key` (lazy fail-closed — a
# missing / empty key raises `AutonomousMutationRejected` to the MCP
# caller). The wire response is `HitlApprovalToken.model_dump(mode="json")`
# — a dict carrying `token`, `operator_id`, `issued_at`, `expires_at`,
# `signature`. Default ON (`Settings.nora_hitl_admin_enabled = True`);
# deploys that want CLI-only minting set
# `NORA_HITL_ADMIN_ENABLED=false`.
#
# Imports are scoped to the tool body so the cold-import cost stays
# zero when no caller invokes `hitl_mint_token` (same idiom as
# `snmp_migrate_radio_frequency`).
# ---------------------------------------------------------------------------


@mcp.tool
def hitl_mint_token(
    operator_id: str,
    ttl_seconds: int | None = None,
) -> dict[str, Any]:
    """Mint a HMAC-signed HITL approval token (WU-4 / PR #44).

    Same semantics as the `nora hitl mint --operator-id … --ttl-seconds …`
    CLI: a typed token is produced via `nora.hitl.tokens.mint_token`
    using the boot-time `Settings.nora_hitl_signing_key`. The wire
    response is `mint_token(...).model_dump(mode="json")` — a dict
    carrying `token`, `operator_id`, `issued_at`, `expires_at`,
    `signature`.

    Default ON (`Settings.nora_hitl_admin_enabled = True`); deploys
    that want CLI-only minting set `NORA_HITL_ADMIN_ENABLED=false`.

    `ttl_seconds` defaults to `NORA_HITL_TOKEN_TTL_SECONDS` (900), which
    is also the maximum: a longer request is shortened to it.

    Raises:
        ValueError: `ttl_seconds` is zero or negative.
        AutonomousMutationRejected: the tool is disabled, approval tokens
            are turned off (`NORA_HITL_TOKEN_TTL_SECONDS=0`), or
            `nora_hitl_signing_key` is missing or empty. For the key,
            the literal message is the contract seam (mirrors
            `verify_approval_token`).
    """
    from nora.drivers.exceptions import AutonomousMutationRejected
    from nora.hitl.tokens import mint_token

    settings = get_runtime_state()
    if not settings.nora_hitl_admin_enabled:
        raise AutonomousMutationRejected(
            "hitl_mint_token is disabled on this server; no token was created. "
            "Ask the operator for a token created with `nora hitl mint`."
        )
    max_ttl = settings.nora_hitl_token_ttl_seconds
    if max_ttl <= 0:
        raise AutonomousMutationRejected(
            "Approval tokens are turned off on this server; no token was created. "
            "Report it to the operator."
        )
    if ttl_seconds is not None and ttl_seconds <= 0:
        raise ValueError("ttl_seconds must be greater than 0; no token was created.")
    signing_key = settings.nora_hitl_signing_key
    effective_ttl = max_ttl if ttl_seconds is None else min(ttl_seconds, max_ttl)
    token = mint_token(
        operator_id,
        ttl_seconds=effective_ttl,
        signing_key=signing_key,
    )
    return token.model_dump(mode="json")


# ---------------------------------------------------------------------------
# PMP 450i HITL-gated reboot tool — WU-C (feat/multi-community-band-reboot).
#
# Delegates to ``nora.drivers.snmp_pmp450i.reboot.fetch_reboot`` which
# calls ``nora.hitl.tokens.verify_approval_token`` BEFORE any SNMP SET
# frame. Missing or invalid tokens raise
# :class:`AutonomousMutationRejected` with the literal "autonomous
# device mutation rejected: HITL approval token required" message.
#
# The reboot reads the radio's ``rebootIfRequired`` OID
# (catalog v2 — see commit ``f85f2ae``). When the firmware votes
# "not required" the helper returns ``rebooted=False`` WITHOUT
# emitting any SET frame — the firmware's authoritative vote wins
# over the table-driven band-crossing detector.
#
# Per ``feat/multi-community-band-reboot`` decision "Tier-2 invariant:
# snmp_reboot_radio is independently HITL-gated": the orchestrator
# must mint a SECOND ``nora hitl mint`` token after a successful
# ``snmp_migrate_radio_frequency`` whenever ``MigrationResult.band_crossing``
# is True. Two HITL tokens in that flow (migration + reboot) — the
# cost is justified because reboot is independently disruptive.
# ---------------------------------------------------------------------------


@mcp.tool
def snmp_reboot_radio(
    device_id: str,
    approval_token: str | None = None,
    approval_reference: str | None = None,
) -> dict[str, Any]:
    """Reboot a PMP 450i radio under explicit operator confirmation (WU-C).

    Leave ``approval_token`` and ``approval_reference`` out: NORA then asks
    the signed-in person in a dialog that shows the radio and the change.
    If it cannot ask, the error gives a reference. Pass it as
    ``approval_reference`` once the operator says they approved it.

    Returns a :class:`RebootResult` carrying ``rebooted``, ``reason``,
    ``firmware_vote``, ``dry_run``, ``would_set``, ``set_calls``,
    ``expected_recovery_seconds``, and ``hitl_required``.
    ``record_saved`` and ``record_id`` tell whether this tool saved its
    own intervention record; that record does not carry the operator's
    ticket.

    Per `odd/tasks/multi-community-migration-and-band-reboot.md` WU-C:
    the helper reads the radio's ``rebootIfRequired`` OID
    (catalog v2, ``whispBoxControls 4``,
    ``1.3.6.1.4.1.161.19.3.3.3.4.0``) FIRST. When the firmware votes
    "not required" (``rebootNotRequired(0)``) the helper returns
    ``rebooted=False, reason='not_required_by_firmware'`` WITHOUT
    emitting any SET frame — the firmware's authoritative vote wins
    over the table-driven band-crossing detector. When the firmware
    votes "required" (``rebootRequired(1)``) or the read fails
    (fail-closed) the helper emits the SET on ``reboot``
    (``whispBoxControls 2``, ``1.3.6.1.4.1.161.19.3.3.3.2.0``) with
    value ``fullReboot(2)`` (450i default per the 25.x MIB).

    Per WU-3 (`pr44-followups.md`): when the SNMP client lacks
    ``apply_oid`` — e.g. the production ``V2CClient`` whose
    read-only ``SnmpClient`` Protocol is deliberate — the tool
    short-circuits before any wire frame and returns a typed
    dry-run result so operators see what WOULD have happened,
    instead of raising ``AttributeError``. Write mutations stay
    out of scope.

    Per WU-A (`snmp_migrate_radio_frequency` pre-flight): the
    orchestrator MUST mint a fresh HITL token for this tool after
    every successful migration that returned
    ``band_crossing=True``. Each token authorises one mutation, so the
    migration token is rejected here.

    Returns:
        A dict matching the :class:`RebootResult` schema.

    Raises:
        AutonomousMutationRejected: missing or invalid HITL
            approval token. The literal message is the contract
            seam.
        DeviceNotFoundError: unknown ``device_id``.
        CatalogNotFoundError: no catalog for the device's
            ``(vendor, model, firmware)`` triple.
        LookupError: the catalog entry does not carry the
            ``reboot`` or ``rebootIfRequired`` OID names (catalog
            v2 ships both; legacy catalogs missing one fail
            loudly).
    """
    from nora.drivers.snmp_pmp450i.reboot import fetch_reboot
    from nora.hitl.gate import reject_two_approvals, request_approval

    reject_two_approvals(approval_token, approval_reference)
    driver = get_driver()
    settings = get_runtime_state()
    result = fetch_reboot(
        driver=driver,
        device_id=device_id,
        approval_token=approval_token,
        settings=settings,
        request_approval=lambda request: request_approval(request, settings, approval_reference),
    )
    return result


# ---------------------------------------------------------------------------
# ICMP sector stability probe — issue #61 / PR1 WU-1.5.
#
# Tier 0; no operator clearance, no HITL token. The probe runs in the
# background (daemon thread owns its own asyncio event loop) so the
# MCP tool body does NOT block the FastMCP HTTP transport. The
# LLM orchestrator polls `icmp_get_sector_stability_progress(run_id)`
# to collect more samples and to know when the run completes.
#
# `_ALLOWED_UNCATALOGUED_TOOLS` already exempts these three tools
# from the OID-catalog registration guard (they do not consume SNMP
# OIDs). `_EXPECTED_TOOL_TIERS` declares their Tier-0 classification
# at the bottom of this file.
# ---------------------------------------------------------------------------


# Module-level registry slot (mirrors `set_runtime_state` /
# `set_driver` pattern).
_current_probe_registry: "ProbeRunRegistry | None" = None


def set_probe_registry(registry: "ProbeRunRegistry") -> None:
    """Inject the boot-time :class:`ProbeRunRegistry`."""
    global _current_probe_registry
    _current_probe_registry = registry


def get_probe_registry() -> "ProbeRunRegistry":
    """Return the boot-time :class:`ProbeRunRegistry`; raise if not injected."""
    if _current_probe_registry is None:
        raise RuntimeError(
            "NORA probe registry is not initialised; "
            "call nora.server.set_probe_registry() in main()"
        )
    return _current_probe_registry


def _collect_initial_samples(state: "RunState", *, collect_window_seconds: float) -> None:
    """Block up to ``collect_window_seconds`` collecting the first samples.

    The SYNC wrapper calls this right after spawning the daemon so the
    FastMCP HTTP response carries at least one batch of samples (the
    LLM orchestrator typically wants SOMETHING back even on a 1-s
    call). Polls ``state`` under ``state.lock`` every 50 ms and
    returns early when the run reaches a terminal status. The window
    is a UPPER bound — the loop exits as soon as the status flips OR
    the window elapses, whichever comes first.
    """
    deadline = time.monotonic() + collect_window_seconds
    while time.monotonic() < deadline:
        with state.lock:
            status = state.status
        if status in (
            RunStatus.COMPLETED,
            RunStatus.FAILED,
            RunStatus.CANCELLED,
            RunStatus.EXPIRED,
        ):
            return
        time.sleep(0.05)


@mcp.tool
def icmp_run_sector_stability_probe(
    device_id: str,
    duration_seconds: int = 600,
    interval_seconds: float = 1.0,
    packet_size_bytes: int = 64,
    target_luids: list[str] | None = None,
    collect_window_seconds: float = 5.0,
) -> dict[str, Any]:
    """Start a background ICMP stability probe against a PMP 450i AP and all eligible SMs.

    Returns immediately with ``{run_id, status: "running", samples: [first batch...], ...}``.
    The MCP tool body blocks for up to ``collect_window_seconds``
    (default 5 s) so the first batch of samples lands in the response;
    the daemon continues collecting in the background. The LLM
    orchestrator polls
    :func:`icmp_get_sector_stability_progress` to learn when the run
    reaches a terminal state.

    Tier 0 — no operator clearance required (issue #61 design choice).

    Raises:
        ValueError: ``duration_seconds`` out of
            ``[settings.min, settings.max]``, ``interval <= 0``,
            ``payload <= 0``, or ``collect_window_seconds < 0``.
            Raised BEFORE the daemon spawn so a misconfigured call
            never burns bandwidth.
    """
    from nora.probes.probe import generate_run_id
    from nora.probes.state import start_probe_run

    settings = get_runtime_state()
    driver = get_driver()
    registry = get_probe_registry()

    # Bounds validation mirrors `run_probe()` so we fail fast in SYNC
    # code (before the daemon thread consumes any wire frames).
    if (
        duration_seconds < settings.nora_icmp_min_duration_seconds
        or duration_seconds > settings.nora_icmp_max_duration_seconds
    ):
        raise ValueError(
            f"duration_seconds={duration_seconds} outside "
            f"[{settings.nora_icmp_min_duration_seconds}, "
            f"{settings.nora_icmp_max_duration_seconds}]"
        )
    if interval_seconds <= 0:
        raise ValueError(f"interval_seconds={interval_seconds} must be > 0")
    if packet_size_bytes <= 0:
        raise ValueError(f"packet_size_bytes={packet_size_bytes} must be > 0")
    if collect_window_seconds < 0:
        raise ValueError(f"collect_window_seconds={collect_window_seconds} must be >= 0")

    run_id = generate_run_id()
    state = start_probe_run(
        registry=registry,
        driver=driver,
        device_id=device_id,
        settings=settings,
        run_id=run_id,
        duration_seconds=duration_seconds,
        interval_seconds=interval_seconds,
        packet_size_bytes=packet_size_bytes,
        per_packet_timeout_seconds=settings.nora_icmp_per_packet_timeout_seconds,
        ap_host=device_id,  # best-effort; the coordinator overwrites this on probe entry
        target_luids=target_luids,
    )

    # Block for `collect_window_seconds` to collect first batch. If the
    # daemon finishes within the window, the helper returns early.
    if collect_window_seconds > 0:
        _collect_initial_samples(state, collect_window_seconds=collect_window_seconds)

    return state.snapshot()


@mcp.tool
def icmp_get_sector_stability_progress(run_id: str) -> dict[str, Any]:
    """Return the current snapshot for ``run_id``. Tier 0.

    Polled by the LLM orchestrator after
    :func:`icmp_run_sector_stability_probe`. The snapshot carries the
    live sample count, a capped tail of the buffer (default 100
    samples), the current status, and any error message captured by
    the daemon.
    """
    registry = get_probe_registry()
    state = registry.get(run_id)
    if state is None:
        raise LookupError(f"unknown run_id={run_id!r} (expired or never existed)")
    return state.snapshot()


@mcp.tool
def icmp_cancel_sector_stability_probe(run_id: str) -> dict[str, Any]:
    """Request cancellation of an in-flight probe run. Tier 0.

    Sets the run status to ``CANCELLED``; the daemon's drain loop
    notices the status flip on its next sample flush and exits
    cleanly (the per-target pingers close in the ``finally:`` clause
    of :func:`run_probe`).
    """
    registry = get_probe_registry()
    if not registry.cancel(run_id):
        raise LookupError(f"unknown run_id={run_id!r} (expired or never existed)")
    return {"run_id": run_id, "status": "cancelled"}


# ---------------------------------------------------------------------------
# ICMP sector stability probe — issue #61 / PR3 WU-3.7 listing tool.
#
# Reads ``<settings.nora_probe_results_dir>/PRB-*.json`` and returns the
# most recent ``limit`` records sorted by ``started_at_unix`` descending.
# Tier 0 — same governance as the run / progress / cancel triplet.
#
# Each record is validated against ``ProbeRunRecord`` (defined in PR2)
# so a corrupt / truncated JSON file is silently skipped and counted in
# ``errors_skipped`` (never raised to MCP — the listing tool is a
# read-only convenience for operators browsing past runs).
#
# The Sanitizer (module-level ``_sanitizer``) is applied to every
# returned record so a private IPv4 literal in the device_id / ap_ip
# fields is masked before the wire. The bypass list inside
# ``sanitize_run_metadata`` keeps ``run_id`` / ``sector`` / ``pdf_path``
# verbatim.
# ---------------------------------------------------------------------------


@mcp.tool
def icmp_list_probe_runs(limit: int = 20) -> dict[str, Any]:
    """List recent probe-run records from the on-disk registry (issue #61 / PR3).

    Reads ``<settings.nora_probe_results_dir>/PRB-*.json``, validates
    each against the :class:`ProbeRunRecord` model, applies the
    Sanitizer to the metadata, and returns the most recent ``limit``
    records sorted by ``started_at_unix`` descending.

    Returns a JSON object:
        ``{"runs": [list of dicts], "total_files_scanned": int,
        "errors_skipped": int}``

    Each run dict has: ``run_id``, ``sector``, ``device_id``
    (sanitized), ``started_at_unix``, ``finished_at_unix``,
    ``verdict.sector_verdict``, ``verdict.rationale``,
    ``samples_count``, ``pdf_path``.

    Files that fail validation (corrupt JSON, missing fields) are
    skipped and counted in ``errors_skipped`` — never raises to MCP.

    Bounds:
        ``limit`` is clamped to ``[1, 200]`` to keep the response
        payload bounded. ``limit=0`` returns an empty list (the
        call still succeeds so the orchestrator can probe before
        committing to a real fetch).

    Tier 0 — no operator clearance required.
    """
    from pydantic import ValidationError

    from nora.probes.models import ProbeRunRecord
    from nora.probes.sanitize import sanitize_run_metadata

    settings = get_runtime_state()

    # Clamp `limit` to [1, 200] (defensive — the orchestrator may
    # pass any int; we do NOT raise so the listing tool stays a
    # graceful read-only surface).
    effective_limit = max(0, min(int(limit), 200))

    try:
        base = Path(settings.nora_probe_results_dir)
    except AttributeError:
        # Missing setting — return empty listing rather than raising.
        return {"runs": [], "total_files_scanned": 0, "errors_skipped": 0}
    if not base.is_dir():
        return {"runs": [], "total_files_scanned": 0, "errors_skipped": 0}

    records: list[dict[str, Any]] = []
    errors = 0
    for json_file in sorted(base.glob("PRB-*.json")):
        try:
            raw = json.loads(json_file.read_text(encoding="utf-8"))
            rec = ProbeRunRecord.model_validate(raw)
            payload = rec.model_dump(mode="json")
            sanitized = sanitize_run_metadata(payload, sanitizer=_sanitizer)
            records.append(sanitized)
        except (json.JSONDecodeError, ValidationError, OSError):
            errors += 1
            continue

    # Sort newest first (stable sort — preserves on-disk order on tie).
    records.sort(key=lambda r: r.get("started_at_unix", 0.0), reverse=True)
    truncated = records[:effective_limit]
    return {
        "runs": truncated,
        "total_files_scanned": len(records) + errors,
        "errors_skipped": errors,
    }


# ---------------------------------------------------------------------------
# Prompt registrations — `@mcp.prompt` thin wrappers over `PromptRegistry`.
# ---------------------------------------------------------------------------


# Module-level, explicit allow-list of prompts exposed over MCP. MUST stay
# in sync with the `@mcp.prompt` registrations below; the constant exists so
# readers can audit "what is published to MCP clients" without grepping
# decorators.
_EXPOSED_PROMPTS: tuple[str, ...] = (
    "netops_orchestrator",
    "snmp_pmp450i",
    "correlate_sector_interference",
    "get_device_lifecycle_summary",
    "icmp_list_probe_runs",
    "save_intervention_record",
    "search_intervention_history",
    "snmp_get_ap_summary",
    "snmp_get_frame_utilization",
    "snmp_get_pmp450i_radio_metrics",
    "snmp_get_sm_detailed_diagnostics",
    "snmp_get_sm_table",
    "snmp_migrate_radio_frequency",
    "snmp_reboot_radio",
    "snmp_run_spectrum_analysis",
    "nora_get_tool_spec",  # NEW: meta-tool bridge
    "icmp_run_sector_stability_probe",  # Issue #61 / PR1 — ICMP stability probe.
    "icmp_get_sector_stability_progress",  # Issue #61 / PR1 — ICMP progress poll.
    "icmp_cancel_sector_stability_probe",  # Issue #61 / PR1 — ICMP cancel.
    "register_device",
    "hitl_mint_token",
)


@mcp.prompt
def netops_orchestrator() -> str:
    """Lead NOC Wireless Infrastructure Orchestrator system prompt."""
    return get_prompt_registry().render("netops_orchestrator")


@mcp.prompt
def snmp_pmp450i() -> str:
    """PMP 450i SNMP driver operator-facing system prompt."""
    return get_prompt_registry().render("snmp_pmp450i")


# ---------------------------------------------------------------------------
# Meta-tool: spec lookup bridge.
#
# Lets the LLM follow §7 of `netops_orchestrator.md` from any MCP client,
# including clients that do NOT surface `prompts/get` as a callable tool.
# Internally delegates to the same `PromptRegistry` as the `@mcp.prompt`
# wrappers below, so the source of truth is one and the same.
# ---------------------------------------------------------------------------


@mcp.tool
def nora_get_tool_spec(name: str) -> str:
    """Return the canonical Markdown body of the named NORA tool-spec.

    The orchestrator (netops_orchestrator.md §7) directs the LLM to call
    this tool BEFORE invoking any other `@mcp.tool`, so the precise
    parameter contract, tier classification, and governance protocol are
    resolved at runtime rather than guessed from prior knowledge. Returns
    the same body that `prompts/get` would surface to clients that bridge
    prompts into tools.
    """
    return get_prompt_registry().render(name)


# Tool-spec prompts — one thin wrapper per `docs/tool_specs/<tool>.md`.
# The LLM resolves tool → spec at runtime via `get_prompt(name=<tool>)`
# before invoking the corresponding `@mcp.tool` (per `prompt-registry`
# spec, *Per-Tool MCP Prompt Exposure* requirement). The docstring tier
# tag is the single source of truth surfaced to Open WebUI's prompt list.
@mcp.prompt(name="correlate_sector_interference")
def _correlate_sector_interference_spec() -> str:
    """Tool spec for correlate_sector_interference (Tier 1)."""
    return get_prompt_registry().render("correlate_sector_interference")


@mcp.prompt(name="get_device_lifecycle_summary")
def _get_device_lifecycle_summary_spec() -> str:
    """Tool spec for get_device_lifecycle_summary (Tier 1)."""
    return get_prompt_registry().render("get_device_lifecycle_summary")


@mcp.prompt(name="icmp_list_probe_runs")
def _icmp_list_probe_runs_spec() -> str:
    """Tool spec for icmp_list_probe_runs (Tier 0)."""
    return get_prompt_registry().render("icmp_list_probe_runs")


@mcp.prompt(name="icmp_run_sector_stability_probe")
def _icmp_run_sector_stability_probe_spec() -> str:
    """Tool spec for icmp_run_sector_stability_probe (Tier 0)."""
    return get_prompt_registry().get("icmp_run_sector_stability_probe").body


@mcp.prompt(name="icmp_get_sector_stability_progress")
def _icmp_get_sector_stability_progress_spec() -> str:
    """Tool spec for icmp_get_sector_stability_progress (Tier 0)."""
    return get_prompt_registry().get("icmp_get_sector_stability_progress").body


@mcp.prompt(name="icmp_cancel_sector_stability_probe")
def _icmp_cancel_sector_stability_probe_spec() -> str:
    """Tool spec for icmp_cancel_sector_stability_probe (Tier 0)."""
    return get_prompt_registry().get("icmp_cancel_sector_stability_probe").body


@mcp.prompt(name="save_intervention_record")
def _save_intervention_record_spec() -> str:
    """Tool spec for save_intervention_record (Tier 0)."""
    return get_prompt_registry().render("save_intervention_record")


@mcp.prompt(name="search_intervention_history")
def _search_intervention_history_spec() -> str:
    """Tool spec for search_intervention_history (Tier 1)."""
    return get_prompt_registry().render("search_intervention_history")


@mcp.prompt(name="hitl_mint_token")
def _hitl_mint_token_spec() -> str:
    """Tool spec for hitl_mint_token (Tier 2)."""
    return get_prompt_registry().render("hitl_mint_token")


@mcp.prompt(name="register_device")
def _register_device_spec() -> str:
    """Tool spec for register_device (Tier 0)."""
    return get_prompt_registry().render("register_device")


@mcp.prompt(name="snmp_get_ap_summary")
def _snmp_get_ap_summary_spec() -> str:
    """Tool spec for snmp_get_ap_summary (Tier 0)."""
    return get_prompt_registry().render("snmp_get_ap_summary")


@mcp.prompt(name="snmp_get_frame_utilization")
def _snmp_get_frame_utilization_spec() -> str:
    """Tool spec for snmp_get_frame_utilization (Tier 0)."""
    return get_prompt_registry().render("snmp_get_frame_utilization")


@mcp.prompt(name="snmp_get_pmp450i_radio_metrics")
def _snmp_get_pmp450i_radio_metrics_spec() -> str:
    """Tool spec for snmp_get_pmp450i_radio_metrics (Tier 0)."""
    return get_prompt_registry().render("snmp_get_pmp450i_radio_metrics")


@mcp.prompt(name="snmp_get_sm_detailed_diagnostics")
def _snmp_get_sm_detailed_diagnostics_spec() -> str:
    """Tool spec for snmp_get_sm_detailed_diagnostics (Tier 0)."""
    return get_prompt_registry().render("snmp_get_sm_detailed_diagnostics")


@mcp.prompt(name="snmp_get_sm_table")
def _snmp_get_sm_table_spec() -> str:
    """Tool spec for snmp_get_sm_table (Tier 0)."""
    return get_prompt_registry().render("snmp_get_sm_table")


@mcp.prompt(name="snmp_migrate_radio_frequency")
def _snmp_migrate_radio_frequency_spec() -> str:
    """Tool spec for snmp_migrate_radio_frequency (Tier 2)."""
    return get_prompt_registry().render("snmp_migrate_radio_frequency")


@mcp.prompt(name="snmp_reboot_radio")
def _snmp_reboot_radio_spec() -> str:
    """Tool spec for snmp_reboot_radio (Tier 2)."""
    return get_prompt_registry().render("snmp_reboot_radio")


@mcp.prompt(name="snmp_run_spectrum_analysis")
def _snmp_run_spectrum_analysis_spec() -> str:
    """Tool spec for snmp_run_spectrum_analysis (Tier 1)."""
    return get_prompt_registry().render("snmp_run_spectrum_analysis")


@mcp.prompt(name="nora_get_tool_spec")
def _nora_get_tool_spec_spec() -> str:
    """Tool spec for nora_get_tool_spec (Tier 0)."""
    return get_prompt_registry().render("nora_get_tool_spec")


# ---------------------------------------------------------------------------
# Thin log-only middleware.
# ---------------------------------------------------------------------------


class _ToolLogMiddleware(Middleware):
    """Emits exactly one structured stderr line per `@mcp.tool` invocation.

    Replaces `_AutoTraceMiddleware` from the pre-thin server. NO journal,
    NO `record_step`; the contract is one `logger.info` line per call
    shaped `tool=<name> duration_ms=<int> outcome=<success|error>`.
    """

    async def on_call_tool(self, context: Any, call_next: Any) -> Any:
        start = time.monotonic()
        tool = getattr(getattr(context, "message", None), "name", "<unknown>")
        try:
            result = await call_next(context)
        except Exception:
            duration_ms = int((time.monotonic() - start) * 1000)
            logger.info("tool=%s duration_ms=%d outcome=error", tool, duration_ms)
            raise
        duration_ms = int((time.monotonic() - start) * 1000)
        logger.info("tool=%s duration_ms=%d outcome=success", tool, duration_ms)
        return result


_tool_log_registered: bool = False


def register_tool_log_middleware() -> None:
    """Register the `_ToolLogMiddleware` against the global `mcp` instance.

    Idempotent: a second call is a no-op. Called from `cli.main()` and
    from tests that exercise the middleware.
    """
    global _tool_log_registered
    if _tool_log_registered:
        return
    mcp.add_middleware(_ToolLogMiddleware())
    _tool_log_registered = True


# ---------------------------------------------------------------------------
# Boot-time tool-registration guard (slice 5 / PR 5).
#
# Per `oid-catalog-integration/spec.md` requirement "Tool-Registration
# Guard — Reject Uncatalogued Tools": every `@mcp.tool` registered on
# the global `mcp` instance MUST have an entry in
# `OidCatalogRegistry.REQUIRED_OIDS_BY_TOOL[(vendor, model)]`. The
# guard walks `__all__` (the canonical tool surface) and raises a
# typed `UncataloguedToolError` for any name absent from the index.
#
# Why enumerate from `__all__` and not from `mcp._tool_manager._tools`?
# FastMCP 3.x removed the `_tool_manager` attribute; the equivalent
# API (`mcp.list_tools()`) is async. `__all__` is a deterministic
# module-level surface that's maintained in lock-step with the
# `@mcp.tool` decorators and stays version-stable across FastMCP
# upgrades. It excludes prompts and helpers by construction.
# ---------------------------------------------------------------------------

# Names exported from `server.__all__` that are NOT `@mcp.tool`
# registrations. The guard filters these so only tool names reach the
# index check.
_NON_TOOL_NAMES: frozenset[str] = frozenset(
    {
        "mcp",
        "configure_logging",
        "set_runtime_state",
        "get_runtime_state",
        "set_prompt_registry",
        "get_prompt_registry",
        "register_tool_log_middleware",
        # `@mcp.prompt` registrations — they live on the same `mcp`
        # instance but are NOT `@mcp.tool`s. Filtering them here keeps
        # the guard focused on the LLM-tool surface.
        "netops_orchestrator",
        "snmp_pmp450i",
        # Boot-time guard helpers exposed for `cli` and the
        # integration-test subprocess pattern. NOT `@mcp.tool`s —
        # must not show up in the guard's iteration.
        "verify_tools_are_catalogued",
        "verify_tools_have_tier_classification",
    }
)


# Tools registered on `mcp` that the boot-time guard MUST NOT refuse
# even though their names are absent from the PMP 450i catalog's
# `tools` envelope. Three categories:
#
# 1. The four intervention-memory operators — they consume the local
#    intervention-history filesystem, not SNMP OIDs. The OID catalog
#    does not cover them and never will (per
#    `intervention-memory/spec.md`).
# 2. The legacy `snmp_get_pmp450i_radio_metrics` — registered in
#    `nora-mcp-thin-split` (PR #8) before the per-tool envelope
#    format existed. Adding it to the catalog's `tools` envelope
#    requires re-signing the baseline catalog (out of scope for PR 5).
#    The allow-list entry keeps the guard green until a follow-up
#    PR re-signs `15.2.1.json` and `15.3.0.json` with the legacy
#    radio-metrics tool entry.
#
# Per `oid-catalog-integration/spec.md` requirement "Tool-Registration
# Guard": the spec calls for an `ALLOWED_UNCATALOGUED` allow-list
# (none today, says the spec) — this constant IS that allow-list.
# The "none today" wording reflects the design intent that operators
# SHOULD sign every tool; the entries below are the documented
# exceptions that ship with PR 5 (see commit message for the
# rationale behind each entry).
_ALLOWED_UNCATALOGUED_TOOLS: frozenset[str] = frozenset(
    {
        "search_intervention_history",
        "get_device_lifecycle_summary",
        "correlate_sector_interference",
        "save_intervention_record",
        # WU-4 / PR #44 follow-up plan: the HITL admin tool is NOT an
        # SNMP-backed operator (no OID catalog will ever cover it —
        # it consumes `Settings.nora_hitl_signing_key`, not the
        # PMP 450i OID catalog). Allow-list entry keeps the
        # boot-time tool-registration guard green.
        "hitl_mint_token",
        # PR #73 review follow-up — meta-tool: spec lookup bridge.
        # The `nora_get_tool_spec` tool exposes the in-memory
        # `PromptRegistry` over MCP; it has no OID catalog envelope
        # and never will (it consumes the registry, not SNMP). The
        # allow-list entry keeps the boot-time tool-registration
        # guard green; the tier-classification guard
        # (`verify_tools_have_tier_classification`) skips it because
        # it is absent from `_EXPECTED_TOOL_TIERS` (the canonical
        # 3-tier taxonomy applies to wire-affecting operators).
        "nora_get_tool_spec",
        # Issue #42 / `2026-09-15-register-device-mcp`: both
        # `register_device` and `snmp_get_pmp450i_radio_metrics` were
        # retired from this allow-list once their catalog envelope
        # entries landed in the re-signed baselines (Tasks 6 + 7).
        # The four remaining entries are intervention-memory operators
        # that consume the on-disk filesystem, not SNMP — they will
        # never carry an OID catalog entry.
        # Issue #61 / PR1 WU-1.5: the three ICMP sector stability
        # tools do NOT consume SNMP OIDs (they emit ICMP echo
        # requests via the unprivileged datagram socket). Adding them
        # to the PMP 450i OID catalog would be a category error, so
        # the allow-list exempts them. The same triplet lands in
        # `_EXPECTED_TOOL_TIERS` with tier 0.
        "icmp_run_sector_stability_probe",
        "icmp_get_sector_stability_progress",
        "icmp_cancel_sector_stability_probe",
        # Issue #61 / PR3 WU-3.7: the listing tool reads the on-disk
        # PRB-*.json files (no OID catalog coverage). Same
        # uncatalogued exemption as the run/progress/cancel triplet.
        "icmp_list_probe_runs",
    }
)


def _enumerate_tool_names() -> list[str]:
    """Return every `@mcp.tool` name currently registered on ``mcp``.

    Enumerates via ``mcp.list_tools()`` (async) — the FastMCP-
    canonical surface that mirrors every `@mcp.tool` decorator AND
    every `mcp.add_tool(...)` registration. Sorted for deterministic
    error messages across Python versions and to make test failure
    diffs readable.

    The ``__all__`-based fallback (slice 5's first cut) only sees
    tools registered via `@mcp.tool` decorators at import time;
    `mcp.add_tool(...)` calls — used by the integration-test subprocess
    to inject a rogue tool — would silently bypass the guard. The
    async list resolves that hole.
    """
    tools = asyncio.run(mcp.list_tools())
    return sorted(tool.name for tool in tools)


def verify_tools_are_catalogued(
    registry: Any,
    *,
    vendor: str = "cambium",
    model: str = "pmp450i",
) -> None:
    """Boot-time guard — refuse any `@mcp.tool` not present in the catalog index.

    Iterates the canonical tool surface (see :func:`_enumerate_tool_names`)
    and raises :class:`UncataloguedToolError` for any tool name that is:

    * NEITHER present in ``registry.required_oids_by_tool((vendor, model))``
    * NOR listed in :data:`_ALLOWED_UNCATALOGUED_TOOLS`.

    The exception carries the offending tool name verbatim so the
    on-screen error points at the registration the operator needs to
    fix.

    Called from :func:`nora.cli.main` BEFORE ``mcp.run()`` so a rogue
    registration aborts the boot — the tool is never exposed to MCP
    clients. The test surface (``tests/test_oid_catalog_integration.py``
    named test ``new_tool_without_oid_registration_rejected_at_registration_time``)
    drives the helper from a real subprocess per
    ``openspec/config.yaml::testing.layers.integration``.

    The ``registry`` parameter is typed as ``Any`` so this module
    avoids an import cycle (the catalog module imports from
    ``nora.config`` which transitively reaches the server module
    under some install layouts). The helper accepts any object
    exposing ``required_oids_by_tool((vendor, model))`` returning a
    dict[str, tuple[str, ...]].
    """
    from nora.drivers.exceptions import UncataloguedToolError

    cataloged = registry.required_oids_by_tool((vendor, model))
    for tool_name in _enumerate_tool_names():
        if tool_name in cataloged:
            continue
        if tool_name in _ALLOWED_UNCATALOGUED_TOOLS:
            continue
        raise UncataloguedToolError(
            tool_name=tool_name,
            reason=(
                f"tool {tool_name!r} has no entry in "
                f"REQUIRED_OIDS_BY_TOOL[({vendor!r}, {model!r})]; "
                f"refused to expose uncatalogued tool to LLM"
            ),
        )


# ---------------------------------------------------------------------------
# Issue #43 / `2026-09-15-3tier-tool-governance` — boot-time tier
# classification guard. Per `tool-service-impact-tiers` capability
# requirement "Three-Tier Taxonomy Is Frozen", every registered
# `@mcp.tool` MUST be classified into exactly one of {Tier 0, Tier 1,
# Tier 2}. The guard enumerates the canonical tool surface, looks up
# each tool's tier in the tool-spec front-matter, and raises a typed
# error on a missing or invalid classification.
# ---------------------------------------------------------------------------


# Tool name -> expected tier. Mirrors the verbatim table in
# `openspec/changes/2026-09-15-3tier-tool-governance/specs/tool-service-impact-tiers/spec.md`.
_EXPECTED_TOOL_TIERS: dict[str, int] = {
    # Tier 0 — Passive Telemetry (8)
    "snmp_get_ap_summary": 0,
    "snmp_get_sm_table": 0,
    "snmp_get_pmp450i_radio_metrics": 0,
    "snmp_get_frame_utilization": 0,
    "snmp_get_sm_detailed_diagnostics": 0,
    "search_intervention_history": 0,
    "get_device_lifecycle_summary": 0,
    "correlate_sector_interference": 0,
    # Tier 1 — Potentially Disruptive (1)
    "snmp_run_spectrum_analysis": 1,
    # Tier 2 — Service-Affecting Mutations (4)
    "snmp_migrate_radio_frequency": 2,
    "save_intervention_record": 2,
    # WU-C (feat/multi-community-band-reboot) — reboot is
    # independently disruptive so it carries its own HITL gate.
    # Same tier as the migration tool because the wire-level
    # impact is identical: the radio drops all subscribers during
    # the reboot cycle. Two HITL tokens in the band-crossing flow.
    "snmp_reboot_radio": 2,
    # Issues the tokens that authorise the mutations above.
    "hitl_mint_token": 2,
    # `register_device` (issue #42) is intentionally NOT in this table
    # for now — its dedicated `docs/tool_specs/register_device.md` lands
    # in a follow-up change. The guard's "expected_tier is None" branch
    # below skips unknown tools so a future tool expansion does not
    # fail boot.
    # Issue #61 / PR1 WU-1.5: ICMP sector stability probe tools.
    # Tier 0 — the operator chooses the duration (1–30 min) but no
    # write frames are emitted and no radio configuration is touched.
    # The bandwidth footprint (~5.6 kbps per sector at 11 destinations
    # × 1 pkt/s × 64 B) is comparable to a long-running reachability
    # check, well within Tier 0 "passive telemetry" framing.
    "icmp_run_sector_stability_probe": 0,
    "icmp_get_sector_stability_progress": 0,
    "icmp_cancel_sector_stability_probe": 0,
    # Issue #61 / PR3 WU-3.7: the listing tool is Tier 0 (read-only;
    # walks the on-disk registry; no wire activity; no OIDs). Same
    # tier as the run/progress/cancel triplet so the boot-time guard
    # stays green.
    "icmp_list_probe_runs": 0,
}


def verify_tools_have_tier_classification(
    prompt_registry: Any,
) -> None:
    """Boot-time guard — refuse any `@mcp.tool` whose tier is missing or invalid.

    Iterates the canonical tool surface, looks up each tool's tier in
    ``prompt_registry.get(name).metadata["tier"]`` (parsed by the
    ToolSpecValidator), and raises
    :class:`UncataloguedToolError` on any mismatch. Called from
    :func:`nora.cli.main` AFTER ``PromptRegistry.from_settings`` and
    BEFORE ``mcp.run()`` so a misclassification aborts the boot — the
    server never reaches the LLM with an unclassified tool surface.
    """
    from nora.drivers.exceptions import UncataloguedToolError

    for tool_name in _enumerate_tool_names():
        # Tools that do NOT have a tool-spec (e.g. `register_device`,
        # `save_intervention_record` may appear here when the override
        # is off) fall back to the canonical tier table.
        try:
            prompt = prompt_registry.get(tool_name)
            classified_tier = prompt.metadata.get("tier")
        except Exception:  # noqa: BLE001
            classified_tier = None

        expected_tier = _EXPECTED_TOOL_TIERS.get(tool_name)
        if expected_tier is None:
            # Tool is not part of the canonical taxonomy (e.g. legacy
            # tools added by follow-up PRs); skip without raising so a
            # future tool expansion does not fail boot.
            continue
        if classified_tier != expected_tier:
            raise UncataloguedToolError(
                tool_name=tool_name,
                reason=(
                    f"tool {tool_name!r} has tier {classified_tier!r}; "
                    f"expected {expected_tier!r} per "
                    f"`tool-service-impact-tiers` taxonomy"
                ),
            )


__all__ = [
    "mcp",
    "configure_logging",
    "set_runtime_state",
    "get_runtime_state",
    "set_prompt_registry",
    "get_prompt_registry",
    "set_probe_registry",
    "get_probe_registry",
    "snmp_get_pmp450i_radio_metrics",
    "snmp_get_ap_summary",
    "snmp_get_frame_utilization",
    "snmp_get_sm_table",
    "snmp_get_sm_detailed_diagnostics",
    "snmp_run_spectrum_analysis",
    "snmp_migrate_radio_frequency",
    "search_intervention_history",
    "get_device_lifecycle_summary",
    "correlate_sector_interference",
    "save_intervention_record",
    "register_device",
    # WU-4 / PR #44 follow-up plan: HITL admin token issuance over MCP.
    # Tier classification deferred — see the NOTE above
    # `_EXPECTED_TOOL_TIERS` for the follow-up contract.
    "hitl_mint_token",
    # Issue #61 / PR1 WU-1.5: ICMP sector stability probe tools.
    # Tier 0 — see `_EXPECTED_TOOL_TIERS` and `_ALLOWED_UNCATALOGUED_TOOLS`.
    "icmp_run_sector_stability_probe",
    "icmp_get_sector_stability_progress",
    "icmp_cancel_sector_stability_probe",
    # Issue #61 / PR3 WU-3.7: the on-disk listing tool.
    "icmp_list_probe_runs",
    "netops_orchestrator",
    "snmp_pmp450i",
    "register_tool_log_middleware",
    "verify_tools_are_catalogued",
    "verify_tools_have_tier_classification",
]
