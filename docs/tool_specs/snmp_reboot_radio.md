---
name: snmp_reboot_radio
description: Reboot a PMP 450i radio after a band-class-crossing frequency migration. Tier-2 server-side gate requires a person's approval, in a dialog or with an HMAC-signed HITL token, BEFORE any SET frame.
tier: 2
requires_hitl_token: true
---

# snmp_reboot_radio

## Tier

**Tier 2** — Service-Affecting Mutation (Write / Config). On the real radio the SET frame on `whispBoxControls 2` triggers a full reboot cycle that drops every subscriber on the sector for ~90-120 seconds. Two HITL tokens are required in the band-crossing flow: one for the migration (`snmp_migrate_radio_frequency`) and one for this reboot.

## Operational impact

The reboot is independently HITL-gated; the orchestrator MUST NOT chain `snmp_reboot_radio` after `snmp_migrate_radio_frequency` without minting a fresh token. The migration tool's HITL token is single-use.

The helper reads the radio's `rebootIfRequired` OID (`1.3.6.1.4.1.161.19.3.3.3.4.0`, `whispBoxControls 4`) FIRST. When the firmware votes `rebootNotRequired(0)` the helper returns `rebooted=False, reason='not_required_by_firmware'` WITHOUT emitting any SET frame. The firmware's authoritative vote wins over the table-driven band-crossing detector — see the feature doc for the rationale.

When the firmware votes `rebootRequired(1)` (or the read fails — fail-closed) the helper emits the SET on `reboot` (`1.3.6.1.4.1.161.19.3.3.3.2.0`, `whispBoxControls 2`) with value `fullReboot(2)`. Per the 25.x MIB DESCRIPTION: "Setting the variable to 1 will reboot the unit. Setting the variable to 2 will perform a full reboot of a 450i radio, while performing a normal reboot on other radios." 450i is the only model in scope today.

Per the WU-3 (`pr44-followups.md`) pattern: when the SNMP client lacks `apply_oid` — e.g. the production `V2CClient` whose read-only `SnmpClient` Protocol is deliberate — the tool short-circuits before any wire frame and returns a typed dry-run result (`dry_run=True, would_set=[(reboot_oid, 2)]`) so operators see what WOULD have happened, instead of raising `AttributeError`. Write mutations stay out of scope.

The tool emits exactly one `POST_INTERVENTION` intervention record per completion (rebooted / skipped / dry-run), mirroring the slice-4 contract for `MigrationResult` / `POST_MIGRATION_VERIFIED`.

## Approval dialog

Call the tool without `approval_token`. NORA asks the signed-in person in a dialog that shows the radio and the effect of the reboot. No dialog appears when the firmware says no reboot is needed. NORA checks again after the approval, and skips the reboot if the radio no longer needs it.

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

The reference covers that exact change, once. If it is unknown, expired, already used or for a different change, the error says which. Never invent a reference, and never send it together with `approval_token`.

## HITL token contract

Applies only when the operator gives you a token.


- The token is HMAC-SHA256-signed over the frozen canonical tuple payload `f"{operator_id}|{issued_at_iso8601}|{expires_at_iso8601}|{token}"` (see `nora.hitl.tokens`).
- The signing key is sourced from `Settings.nora_hitl_signing_key: SecretStr` — lazy fail-closed when empty.
- Legacy stub tokens (no `signature` field) FAIL verification with `AutonomousMutationRejected`.
- The literal error message `autonomous device mutation rejected: HITL approval token required` is the contract seam.
- **Single use.** The token is spent right before the reboot command. Using it again, in this or another tool, fails with `HITL approval token already used`. Ask the operator for a new approval; never mint one without it.
- It is not spent when the firmware says no reboot is needed, or in a dry run.

## Prerequisites

- `device_id` must resolve in `Inventory`. The radio's IP is accepted too, when exactly one device has it.
- The catalog entry for `(vendor, model, firmware)` must include both `reboot` and `rebootIfRequired` OID names (catalog v2 ships both).
- A chat client with approval dialogs and a signed user identity, or a valid `approval_token` produced by `nora hitl mint --operator-id <id> --ttl-seconds <n>` (needs `Settings.nora_hitl_signing_key`).
- The orchestrator has surfaced the pre-flight community validation result for the AP and the operator has confirmed the migration.

## Inputs

| Name | Type | Required | Description |
|------|------|----------|-------------|
| `device_id` | `string` | yes | Inventory device id (the AP). |
| `approval_reference` | `string \| null` | no | Reference of a change the operator approved with `nora hitl approve`. |
| `approval_token` | `string \| null` | no | Leave it out to ask the person in a dialog. Otherwise, the JSON-encoded `HitlApprovalToken` the operator created with `nora hitl mint`. |

## Outputs

Typed dict matching `RebootResult`: `device_id`, `rebooted`, `reason`, `firmware_vote`, `dry_run`, `would_set`, `set_calls`, `expected_recovery_seconds`, `hitl_required`, `record_saved`, `record_id`.

`record_saved` (bool) and `record_id` (string or null) tell whether the tool wrote its own intervention record. Report it as saved only when `record_saved` is `true`; a failed save does not undo the reboot. This record uses the fixed ticket `REBOOT-7400`, not the operator's.

## Failure modes

- `AutonomousMutationRejected` — the person did not approve, NORA could not ask, or missing / invalid / expired / already used / kill-switched token, or signature mismatch. **Zero SET frames.**
- `DeviceNotFoundError` — unknown `device_id`.
- `AmbiguousDeviceError` — an IP was given and several devices share it. Ask the operator which `device_id` to use.
- `CatalogNotFoundError` — missing catalog.
- `LookupError` — catalog entry missing `reboot` or `rebootIfRequired` OID names.
- `NetworkUnreachableError` / `SnmpTimeoutError` — wire failure on the `rebootIfRequired` GET (helper default-fires to fail-closed: `reason='vote_unreadable_fail_closed'`).
