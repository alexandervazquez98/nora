"""Typed exception hierarchy for the driver layer.

One shared module so every component (inventory, OID catalog, prompt
registry, SNMP clients, MCP facade) raises from the same vocabulary. A
caller that writes `except DriverError` catches the entire surface; a
caller that needs to distinguish one failure mode catches a single
subclass.

Contract map (from the change specs):

* `RefusesWriteError`           — Driver-R2: any write op attempt.
* `DeviceNotFoundError`         — Driver-R6: inventory miss.
* `NetworkUnreachableError`     — Driver-R6: agent unreachable.
* `SnmpTimeoutError`            — Driver-R6: wire timeout / no response.
* `CatalogNotFoundError`        — OidCatalog-R2: unknown firmware pin.
* `CatalogVerificationError`    — OidCatalog-R3 / R4 / R5: HMAC failure,
                                   schema failure, or key rotation.
* `PromptNotFoundError`         — Prompt-R4 / R5: missing or invalid
                                   prompt at boot.

Slice-1 stubs (raise sites land in PR 4 + PR 5):

* `AutonomousMutationRejected`  — slice 4 (HITL-gated migration).
* `MaintenanceWindowViolation`  — slice 4 (spectrum sweep window).
* `UncataloguedToolError`       — slice 5 (registration-time guard).

The classes are intentionally defined here ahead of their raise sites
so that downstream code can `import` the names and wire them into
`except` clauses without requiring slice 4/5 to land first.
"""

from __future__ import annotations

from pathlib import Path


class DriverError(Exception):
    """Base class for every typed driver-layer error.

    Single root of the hierarchy so callers can write a single
    ``except DriverError`` to catch the entire surface. The class also
    carries a verbatim message — Driver-R3 requires free-text errors to
    be sanitized at the tool boundary, NOT at the exception site.
    """


class RefusesWriteError(DriverError):
    """Raised when code tries to invoke a write verb (set / update / etc.).

    Driver-R2. The exception carries the offending identifier so the
    autotrace middleware records a useful diagnostic in the journal.
    """


class DeviceNotFoundError(DriverError):
    """Raised when the inventory has no entry for the requested `device_id`.

    Driver-R6-S1, Inventory contract. Carries the offending id verbatim.
    """


class AmbiguousDeviceError(DeviceNotFoundError):
    """Raised when a host given as `device_id` belongs to several devices.

    The devices may carry different credentials, so the inventory never
    picks one. The message lists the candidates.
    """

    def __init__(self, host: str, device_ids: list[str]) -> None:
        super().__init__(
            f"{host} matches several devices: {', '.join(device_ids)}. "
            "Ask the operator which device_id to use."
        )
        self.host = host
        self.device_ids = device_ids


class NetworkUnreachableError(DriverError):
    """Raised when the SNMP agent's port is closed / host unreachable.

    Driver-R6-S1. Carries the ``host:port`` target string for diagnostic
    context; the tool surface sanitises it before persistence.
    """


class SnmpTimeoutError(DriverError):
    """Raised when an SNMP GET exceeds the configured timeout.

    Driver-R6-S1. Carries the dotted-OID that timed out.
    """


class CatalogNotFoundError(DriverError):
    """Raised when no catalog file exists for the requested firmware pin.

    OidCatalog-R2. Carries the ``(vendor, model, firmware)`` ref tuple.
    """


class CatalogVerificationError(DriverError):
    """Raised when a catalog file fails HMAC verification or schema check.

    OidCatalog-R3 (HMAC), R4 (key rotation), R5 (schema). Carries the
    offending path and a short reason string so the on-screen diagnostic
    points at the file the operator needs to re-sign.
    """

    def __init__(self, *, path: str | Path, reason: str) -> None:
        super().__init__(f"{path}: {reason}")
        self.path = Path(path)
        self.reason = reason


class PromptNotFoundError(DriverError):
    """Raised when a prompt cannot be located or fails front-matter validation.

    Prompt-R4 / R5. Carries the offending prompt name so the boot error
    message points the operator at the missing file.
    """


# ---------------------------------------------------------------------------
# Slice-1 stubs — concrete raise sites land in PR 4 (HITL-gated migration +
# spectrum sweep) and PR 5 (tool-registration guard). The classes are
# defined here so downstream imports stay stable across the chain.
# ---------------------------------------------------------------------------


class AutonomousMutationRejected(DriverError):
    """Raised when code attempts to mutate a device without an HITL token.

    Slice 4 / PR 4 — the migration tool (`snmp_migrate_radio_frequency`)
    calls `hitl.tokens.verify_approval_token(...)` first; missing or
    invalid tokens raise this exception. The literal wording
    ``"autonomous device mutation rejected: HITL approval token
    required"`` is asserted in
    `tests/test_hitl_tokens.py::migrate_autonomous_call_raises_autonomous_mutation_rejected`
    (slice 4); pinning it here as the canonical exception keeps the
    contract auditable before slice 4 lands.

    Slice-1 invariant: the class MUST inherit from `DriverError` so a
    caller writing `except DriverError` catches it without special-case
    imports.
    """


class MaintenanceWindowViolation(DriverError):
    """Raised when a tool call lands outside the operator's maintenance window.

    Slice 4 / PR 4 — `snmp_pmp450i.spectrum.fetch_spectrum` queries
    `Settings.nora_maintenance_window_*` and refuses the call when
    ``now`` falls outside the configured window. The typed exception
    lets the caller distinguish "we're not allowed to touch this now"
    from generic `NetworkUnreachableError` / `SnmpTimeoutError`.

    Defined here as a stub so the spectrum module can import the
    name at PR 4 without waiting on this module to grow.
    """


class SpectrumSweepTimeout(DriverError):
    """Raised when the sweep's GET-poll loop exceeds the configured timeout without reaching idle.

    Issue #62 / WU-3: the spectrum sweep polls .221.0 (spectrumScanAction)
    after arm+start. If the scalar does not return to 0 (idle) within
    Settings.nora_spectrum_sweep_timeout_seconds, the helper raises this
    typed exception so the orchestrator gets an explicit signal instead
    of silently consuming a partial sweep.

    Carries the device_id, the requested duration, and the last polled
    status so the operator sees WHERE the sweep got stuck.
    """

    def __init__(self, *, device_id: str, duration_seconds: int, last_status: int) -> None:
        super().__init__(
            f"spectrum sweep timed out on device={device_id!r} "
            f"after {duration_seconds}s; last_status={last_status}"
        )
        self.device_id = device_id
        self.duration_seconds = duration_seconds
        self.last_status = last_status


class UncataloguedToolError(DriverError):
    """Raised when an `@mcp.tool` is registered without an OID catalog entry.

    Slice 5 / PR 5 — `cli.py` walks the registered tools at boot and
    raises this for any tool name absent from
    `OidCatalogRegistry.required_oids_by_tool((vendor, model))`.
    Without this guard, slice 2/3/4 tools could ship with no catalog
    reference and silently miss the runtime warning from
    `OidCatalogRegistry.resolve`.

    Constructor takes ``tool_name`` and ``reason`` (both keyword-only)
    so the boot error message points at the offending tool.
    """

    def __init__(self, *, tool_name: str, reason: str) -> None:
        super().__init__(f"{tool_name}: {reason}")
        self.tool_name = tool_name
        self.reason = reason


class DuplicateDeviceError(DriverError):
    """Raised when `MutableInventory.register` collides on an existing `device_id`.

    `MutableInventory` wrapper (issue #42 / change
    `2026-09-15-register-device-mcp`): preserves `Inventory.frozen=True`
    while allowing ad-hoc `register_device` inserts. The wrapper rejects
    duplicate ids at insertion time so the operator gets a typed error
    instead of a silent overwrite. Carries the offending id verbatim.
    """


class Tier1ClearanceRequired(DriverError):
    """Raised when a Tier-1 tool is invoked without ``operator_confirmed=True``.

    Per `openspec/changes/2026-09-15-3tier-tool-governance/specs/pmp450i-radio-tools/spec.md`
    ADDED requirement "Tier-1 Clearance Gate": the
    ``snmp_run_spectrum_analysis`` MCP tool refuses any call that
    arrives without ``operator_confirmed=True`` (default ``False``,
    including the absent-parameter case). The exception carries the
    offending tool name and a clear message so the LLM orchestrator
    can recover by re-invoking with operator clearance.

    Mirrors the :class:`MaintenanceWindowViolation` pattern: the gate
    fires BEFORE any wire frame is emitted, and inherits from
    :class:`DriverError` so ``except DriverError`` catches the entire
    surface.
    """

    def __init__(self, *, tool: str, message: str) -> None:
        super().__init__(f"{tool}: {message}")
        self.tool = tool
        self.message = message


class DeviceUnreachable(DriverError):
    """Raised when the SNMP agent's port is closed or no response is received.

    Issue #42 / change `2026-09-15-register-device-mcp`: the
    `register_device` validate path distinguishes wire-level failures
    (`OSError` / `TimeoutError`) from auth-rejected ones
    (`InvalidCommunity`) so the orchestrator can show a typed error per
    failure mode. Carries the offending host string verbatim via the
    `.host` attribute (the message is the same string, by convention).
    """

    def __init__(self, host: str) -> None:
        super().__init__(host)
        self.host = host


class InvalidCommunity(DriverError):
    """Raised when the agent rejects the supplied community string.

    Issue #42 / change `2026-09-15-register-device-mcp`: the
    `register_device` validate path maps `puresnmp.exc.SnmpError` to
    this typed error so the orchestrator sees a distinct error code
    (auth-rejected, not unreachable). Carries the offending community
    string verbatim via the `.community` attribute (the operator typed
    it; the tool boundary sanitises before serialisation).
    """

    def __init__(self, community: str) -> None:
        super().__init__(community)
        self.community = community


class DefaultCommunityRejected(DriverError):
    """Raised when `register_device` receives a vendor-default community.

    Fires before any wire frame. The message does not repeat the value.
    """

    def __init__(self, host: str) -> None:
        super().__init__(
            f"{host}: vendor-default SNMP communities are not accepted. Ask the operator for "
            "this radio's community; do not guess another one. Nothing was registered"
        )
        self.host = host


class InvalidHostError(DriverError):
    """Raised when the supplied host string fails the IPv4-literal contract.

    Issue #42 / change `2026-09-15-register-device-mcp`: the
    `register_device` Pydantic boundary validates the host BEFORE any
    wire frame so a malformed value (e.g. `not-an-ip`) raises a typed
    error without sending any traffic. Carries the offending host
    string verbatim via the `.host` attribute.
    """

    def __init__(self, host: str) -> None:
        super().__init__(host)
        self.host = host


class SpectrumHttpFetchError(DriverError):
    """Raised when the spectrum XML HTTP fetch fails after bounded retry.

    Issue #70 (2026-09-19): after a successful Cambium sweep (``.221.0
    in {3, 4}``), the helper fetches ``http://{host}/SpectrumAnalysis.xml``
    with bounded retry / timeout. On retry exhaustion or a
    non-retryable HTTP status (4xx other than 408 / 429), this typed
    exception is raised so the caller can distinguish "the sweep ran
    fine, but the post-sweep XML fetch failed" from
    :class:`SpectrumSweepTimeout` (the sweep itself timed out).

    The exception carries ``host``, ``status_code`` (0 when the
    failure was a transport error rather than an HTTP response),
    ``attempts`` (number of attempts made before giving up), and
    ``message`` (verbatim diagnostic). The host string flows through
    unchanged; the MCP tool boundary applies the existing
    Zero-Leakage ``Sanitizer`` before serialisation.
    """

    def __init__(
        self,
        *,
        host: str,
        status_code: int,
        attempts: int,
        message: str,
    ) -> None:
        super().__init__(message)
        self.host = host
        self.status_code = status_code
        self.attempts = attempts
        self.message = message


class SpectrumXmlParseError(DriverError):
    """Raised when the spectrum XML payload fails the documented schema.

    Issue #70 (2026-09-19): the spectrum XML parser expects a root
    ``<Spectrum_Analyzer>`` element with ``<Freq f="<mhz> <pol>" avg="<dBm>" max="<dBm>" />``
    children. Any deviation (missing root, missing required
    attribute, unknown polarization, non-numeric avg/max,
    non-positive frequency) raises this typed exception so the
    caller can distinguish "the wire returned garbage" from a
    transport failure (:class:`SpectrumHttpFetchError`).

    The exception carries ``message`` (verbatim diagnostic) and
    ``line`` (0 when the parser could not identify a line number).
    """

    def __init__(self, *, message: str, line: int) -> None:
        super().__init__(f"{message}" + (f" (line {line})" if line else ""))
        self.message = message
        self.line = line


class CommunityValidationFailed(DriverError):
    """Raised when the WU-A pre-flight discovers unreachable SMs or rejected communities.

    Feature `feat/multi-community-band-reboot` (ODD 2026-09-18), WU-A:
    ``snmp_migrate_radio_frequency`` runs a pre-flight community
    validation against every SM in the migration candidate set BEFORE
    the HITL gate. The pre-flight issues one cheap ``sysDescr`` GET
    per SM (RFC 1213 OID ``1.3.6.1.2.1.1.1.0``) using that SM's own
    credentials. Any failure (SM unreachable, community rejected,
    SM missing from inventory) is folded into a typed
    :class:`nora.drivers.snmp_pmp450i.migrate.PreFlightReport` and
    raised as this exception so the orchestrator can prompt the
    operator to confirm or supply a different community before the
    HITL token is minted.

    The exception carries the full :class:`PreFlightReport` via the
    ``.report`` attribute so the MCP tool boundary can serialise the
    structured report to the caller. Free-text fields (the
    ``error_message`` per SM) carry the operator's typed community
    string verbatim; the tool boundary sanitises per Zero-Leakage.
    """

    def __init__(self, report: object) -> None:
        super().__init__(f"community pre-flight failed: {report}")
        self.report = report


class TargetFrequencyOutOfBand(DriverError):
    """Raised when a migration target is outside the band the radio supports.

    ``snmp_migrate_radio_frequency`` checks the target against the radio's
    own band and carrier BEFORE the HITL gate, so no approval can push a
    radio to a frequency its hardware cannot use. No SET frame is emitted.
    """

    def __init__(self, *, device_id: str, target_frequency_mhz: float, reason: str) -> None:
        super().__init__(
            f"{device_id}: target {target_frequency_mhz} MHz rejected: {reason}. "
            "Nothing was changed. Tell the operator and ask for another frequency; "
            "do not choose one yourself."
        )
        self.device_id = device_id
        self.target_frequency_mhz = target_frequency_mhz
        self.reason = reason


__all__ = [
    "DriverError",
    "RefusesWriteError",
    "DeviceNotFoundError",
    "NetworkUnreachableError",
    "SnmpTimeoutError",
    "CatalogNotFoundError",
    "CatalogVerificationError",
    "PromptNotFoundError",
    # Slice-1 stubs (raise sites in PR 4 + PR 5).
    "AutonomousMutationRejected",
    "MaintenanceWindowViolation",
    # Issue #62 / WU-3 — typed timeout for the real Cambium sweep
    # GET-poll loop. Re-exported from `snmp_pmp450i.spectrum` so the
    # MCP tool boundary can `except` it without re-importing the
    # internal helper module.
    "SpectrumSweepTimeout",
    "UncataloguedToolError",
    # Issue #42 / `2026-09-15-register-device-mcp` — typed errors for
    # the `register_device` tool surface.
    "DuplicateDeviceError",
    "Tier1ClearanceRequired",
    "DeviceUnreachable",
    "InvalidCommunity",
    "DefaultCommunityRejected",
    "InvalidHostError",
    # WU-A (feat/multi-community-band-reboot) — typed error for the
    # pre-flight community validation in `snmp_migrate_radio_frequency`.
    "CommunityValidationFailed",
    "TargetFrequencyOutOfBand",
    # Issue #70 — typed errors for the post-sweep HTTP fetch + XML
    # parse ladder. Re-exported from `snmp_pmp450i.spectrum_http`
    # so the MCP tool boundary can `except` them without re-importing
    # the internal helper module.
    "SpectrumHttpFetchError",
    "SpectrumXmlParseError",
]
