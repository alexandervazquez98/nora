---
name: register_device
description: Register a PMP 450i radio by IPv4 address for this server session, using the SNMP community the operator provided.
tier: 0
---

# register_device

## Tier

**Tier 0** — no SNMP SET frame and no change on the radio. Run it only when the operator has provided the community for this radio.

## When to use

Use it when the operator gives an IPv4 address that is not in the inventory. If a tool returns `DeviceNotFoundError` and you do not have a community for that radio, ask the operator for it and stop.

**Never invent, guess or reuse a community.** This includes vendor defaults such as `public` and `private`, which the server rejects.

## Operational impact

With `validate=true`, sends one read-only `sysDescr` GET (`1.3.6.1.2.1.1.1.0`). The device is kept in memory only: `data/devices.yaml` does not change and the registration is lost when the server restarts.

## Inputs

| Name | Type | Required | Description |
|------|------|----------|-------------|
| `host` | `string` | yes | IPv4 address of the radio. |
| `community` | `string` | yes | SNMP v2c community provided by the operator. Use the read-write one before a Tier 1 or Tier 2 operation. |
| `validate` | `boolean` | no | Default `true`: check that the radio answers before registering it. `false` registers it without contacting the radio. |

## Outputs

Typed `DeviceRecord`: `device_id`, `host`, `vendor`, `model`, `firmware`, `snmp_version`, `community` (always masked) and `validated`. Use the returned `device_id` in later calls. Each call creates a new `device_id`, even for the same host; after that, the host alone no longer identifies the radio.

## Failure modes

Nothing is registered when the call fails.

- `DefaultCommunityRejected` — the community is a vendor default. Ask the operator for the right one; do not try another guess. Operators whose radios really use a default can set `NORA_ALLOW_DEFAULT_COMMUNITIES=true`.
- `InvalidHostError` — `host` is not an IPv4 address.
- `DeviceUnreachable` — the radio did not answer.
- `InvalidCommunity` — the radio rejected the community.
