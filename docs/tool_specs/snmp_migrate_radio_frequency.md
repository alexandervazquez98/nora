---
name: snmp_migrate_radio_frequency
description: Migrate a PMP 450i AP to a target carrier frequency. Tier-2 server-side gate requires a person's approval, in a dialog or in the terminal, BEFORE any SET frame.
tier: 2
requires_hitl_token: true
---

# snmp_migrate_radio_frequency

## Tier

**Tier 2** — Service-Affecting Mutation (Write / Config). On the real radio the AP carrier SET frame drops SMs and alters carrier frequency; a person must approve it first.

## Operational impact

Make-before-break order (ONLINE_ACTIVE → ACTIVE_DEGRADED → AP carrier) with `PRE_EXISTING_OFFLINE` SMs excluded. A `threading.Timer` watchdog armed after the AP SET frame reverts the SET frame on loss-of-management. The tool emits exactly one `POST_MIGRATION` intervention record per completion (success or rollback).

## Approval dialog

Call the tool without `approval_reference`. NORA asks the signed-in person in a dialog that shows the radio and the new frequency. It appears only after the band check and the community pre-flight pass.

- The answer goes straight to NORA. Never answer for the person or claim they approved.
- The approval covers this call only. Another call asks again.
- If the error says `not approved`, nothing was changed. Do not retry unless the operator asks for it again.
- If NORA cannot ask, the error says why and gives a reference. See "Approval reference".
- The intervention record states who approved and how (`approved_by`, `approval_method`).

## Approval reference

When NORA cannot show a dialog, the error includes a reference such as `K7QF-9M2X`.

1. Show the operator the change and the command `nora hitl approve <reference>`.
2. Wait until the operator says they approved it.
3. Repeat the same call, with the same parameters, adding `approval_reference`.

The reference covers that exact change, once. If it is unknown, expired, already used or for a different change, the error says which. Never invent a reference. A rejection before the first change (band, community pre-flight) and a dry run do not use it up. A failure after it does, because the radio may already have applied the change.

## Prerequisites

- `device_id` must resolve in `Inventory`. The radio's IP is accepted too, when exactly one device has it.
- The catalog entry for `(vendor, model, firmware)` must include the migration OID branch (`migrateCarrierFrequency`, `migratePriorCarrierFrequency`).
- A chat client with approval dialogs and a signed user identity, or an operator who runs `nora hitl approve` (needs `NORA_HITL_SIGNING_KEY`).

## Inputs

| Name | Type | Required | Description |
|------|------|----------|-------------|
| `device_id` | `string` | yes | Inventory device id (the AP). |
| `approval_reference` | `string \| null` | no | Reference of a change the operator approved with `nora hitl approve`. |
| `target_frequency_mhz` | `float` | yes | Requested carrier frequency in MHz. Must be in the band the radio supports (see "Target band check"). |
| `sm_communities` | `dict[str, str] \| null` | no | Per-SM community overrides for heterogeneous sectors (issue #62 WU-4). Keys may be SM **IP addresses** OR **LUIDs**; resolution order is **IP first, then LUID, then inventory** (operator decision 2026-09-19 — the MCP tool emits IP-targeted SETs, so IP is the natural key). `None` or `{}` falls back to the legacy behaviour (inventory communities only). Each override replaces the SM's inventory community for the wire path only — inventory state is NOT mutated. |

## Target band check

Before the community pre-flight and the HITL gate, the server reads the radio's configured band (`radioFrequencyBand`) and current carrier:

- A 3 GHz radio only accepts targets from 3300 to 3900 MHz.
- Any other radio rejects targets in that range. Moves between 4.9 and 5 GHz are allowed.
- If the radio reports neither value, the check is skipped and a warning is logged.

## Outputs

Typed dict matching `MigrationResult`: `rolled_back`, `reason`, `pre_existing_offline_excluded`, `online_active_migrated`, `active_degraded_migrated`, `target_frequency_mhz`, `device_id`, `sm_community_overrides_used`, `band_crossing`, `reboot_required`, `record_saved`, `record_id`.

`record_saved` (bool) and `record_id` (string or null) tell whether the tool wrote its own intervention record. Report it as saved only when `record_saved` is `true`; a failed save does not undo the migration. This record uses the fixed ticket `MIGRATE-7400`, not the operator's.

`reboot_required` (bool) indicates whether the AP requires a reboot for the new carrier frequency to take effect, evaluated from the hardware's authoritative `rebootIfRequired` OID and/or the `band_crossing` detector. When `True`, the orchestrator must request operator authorization and invoke `snmp_reboot_radio`.

`sm_community_overrides_used` (int) aggregates how many SMs were migrated with non-inventory credentials; useful for audit and for the orchestrator to surface a per-migration summary. The resolved community **string** itself never travels to the intervention record — only the per-SM `community_source` label (`OVERRIDE_IP` / `OVERRIDE_LUID` / `INVENTORY`) does.

## Failure modes

- `AutonomousMutationRejected` — the person did not approve, NORA could not ask, or the reference is not valid for this change. **Zero SET frames.**
- `TargetFrequencyOutOfBand` — the radio cannot use the target frequency. The message states the radio's limit. Report it to the operator and ask for another frequency; do not choose one or retry with a new token. **Zero SET frames.**
- `DeviceNotFoundError` — unknown `device_id`.
- `AmbiguousDeviceError` — an IP was given and several devices share it. Ask the operator which `device_id` to use.
- `CatalogNotFoundError` — missing catalog.
- `NetworkUnreachableError` / `SnmpTimeoutError` — wire failure.
