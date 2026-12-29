# hitl-approval-tokens Specification

## Purpose

How a person approves a spectrum sweep or a Tier-2 change to a radio. The name is kept from
the JSON approval tokens that this replaced.

## Requirements

### Requirement: Approval Dialog

When `snmp_migrate_radio_frequency`, `snmp_reboot_radio` or
`snmp_run_spectrum_analysis` is called
without `approval_reference`, NORA SHALL ask the signed-in person through an
MCP elicitation that states the radio and the change. It SHALL ask only
after verifying the user identity signed by Open WebUI (HS256, issuer
`open-webui`, unexpired). The approval SHALL be valid for that call only,
and the intervention record, or the result of a sweep, SHALL name who
approved.

#### Scenario: the person approves

- GIVEN a client with dialogs AND a valid signed identity
- WHEN the person chooses `Approve`
- THEN the change is sent AND the record carries `approved_by`

#### Scenario: no approval

- WHEN the person rejects, declines, cancels or does not answer
- THEN `AutonomousMutationRejected` is raised AND zero SET frames are sent

#### Scenario: nobody can be asked

- GIVEN a client without dialogs, OR a missing, forged or expired identity
- WHEN the tool is called without a reference
- THEN `AutonomousMutationRejected` is raised with the literal rejection
  message followed by the reason AND no dialog is shown

### Requirement: Approval Reference

When NORA cannot ask in a dialog, it SHALL store the change and return a
random reference. `nora hitl approve <reference>` SHALL show the change
and approve it only after the person types `yes`. An approval SHALL be
signed, bound to every parameter of the call, limited in time and usable
once, also with simultaneous calls and after a restart.

#### Scenario: approved reference

- GIVEN a reference approved with `nora hitl approve`
- WHEN the same call is repeated with `approval_reference`
- THEN the change is sent AND the record carries `approval_method=terminal`

#### Scenario: rejected reference

- WHEN the reference is unknown, expired, already used, not approved yet,
  or for a different change
- THEN `AutonomousMutationRejected` says which AND zero SET frames are sent

#### Scenario: repeated guesses

- GIVEN 10 unknown references within 15 minutes
- WHEN any reference is sent
- THEN it is rejected until that time passes

### Requirement: No Approval From The Model

NORA SHALL NOT offer any MCP tool that creates or grants an approval, and
SHALL NOT accept an approval value in the tool arguments. A reference only
points to an approval that a person gave in the terminal.

#### Scenario: old token

- WHEN a call carries `approval_token`
- THEN it is rejected AND zero SET frames are sent

### Requirement: Signing Key And Kill Switch

Approvals given in the terminal SHALL be signed with
`Settings.nora_hitl_signing_key: SecretStr`. Without the key NORA SHALL
create no reference. `NORA_HITL_TOKEN_TTL_SECONDS=0` SHALL stop dialogs
and references.

#### Scenario: kill switch

- GIVEN an approved reference AND `NORA_HITL_TOKEN_TTL_SECONDS=0`
- WHEN the call is repeated with it
- THEN `AutonomousMutationRejected` is raised AND zero SET frames are sent

## Cross-References

`pmp450i-radio-tools`, `nora-mcp-server` (`nora hitl approve`),
`secure-configuration` (`nora_hitl_signing_key`).
