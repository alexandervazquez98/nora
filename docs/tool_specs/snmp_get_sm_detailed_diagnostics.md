---
name: snmp_get_sm_detailed_diagnostics
description: Read typed per-LUID diagnostics (jitter, CINR, Rx/Tx levels, retransmits) for one SM under a PMP 450i AP.
tier: 0
---

# snmp_get_sm_detailed_diagnostics

## Tier

**Tier 0** — Passive Telemetry (Read-Only). One wire GET per diagnostics OID name (jitter, CINR, Rx/Tx levels, retransmits, interface error counters — the reserved fields).

## Operational impact

Pure read against one SM under the AP. No write frames. Idempotent.

## Prerequisites

- `device_id` must resolve in `Inventory`. The radio's IP is accepted too, when exactly one device has it.
- `luid` identifies the SM within the AP sector managed by `device_id`.
- Catalog entry for `(vendor, model, firmware)` must include the SM-diagnostics OID branch.

## Inputs

| Name | Type | Required | Description |
|------|------|----------|-------------|
| `device_id` | `string` | yes | Inventory device id (the AP). |
| `luid` | `string` | yes | Per-LUID identifier of the target SM. |

## Outputs

`SmDetailedDiagnostics` carrying jitter, CINR, Rx/Tx levels, retransmits, and reserved interface error counters for one SM. `rx_level_dbm` and `ssr_link_db` keep the radio's decimals (e.g. `-71.9`). A field is `null` when the value was missing or unreadable; the second case also logs a warning.

## Failure modes

- `DeviceNotFoundError` — unknown `device_id`.
- `AmbiguousDeviceError` — an IP was given and several devices share it. Ask the operator which `device_id` to use.
- `CatalogNotFoundError` — missing catalog.
- `NetworkUnreachableError` / `SnmpTimeoutError` — wire failure.
