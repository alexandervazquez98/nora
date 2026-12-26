---
name: hitl_mint_token
description: Create the approval token for one migration or one reboot, after the operator approved that specific action.
tier: 2
requires_hitl_token: true
---

# hitl_mint_token

## Tier

**Tier 2** — it never contacts a radio, but the token it creates authorizes a change on one. The tool itself takes no approval token: the `requires_hitl_token` flag above is mandatory for every Tier 2 spec.

## When to use

Use it only when all of these are true:

- The operator approved this specific action: the device, and the target frequency or the reboot.
- You know who approved it. If you do not, ask; never use your own name or a placeholder.
- The operator did not give you a token. If they did, use that one.

**The server cannot check that a person approved.** It signs any `operator_id` it receives, so calling this tool without a real approval bypasses the human gate.

## Inputs

| Name | Type | Required | Description |
|------|------|----------|-------------|
| `operator_id` | `string` | yes | Identifier of the person who approved the action. |
| `ttl_seconds` | `integer` | no | Token lifetime in seconds. Default `900` (15 minutes). |

## Outputs

An object with `token`, `operator_id`, `issued_at`, `expires_at` and `signature`. Pass the whole object, encoded as JSON, as `approval_token`. The `token` field alone is rejected.

Each token authorizes one migration or one reboot. A reboot after a migration needs a new approval and a new token.

## Failure modes

No token is created when the call fails.

- `hitl_mint_token is disabled on this server` — ask the operator for a token created with `nora hitl mint`. Operators control this with `NORA_HITL_ADMIN_ENABLED`.
- `HITL approval token required` — the server has no signing key (`NORA_HITL_SIGNING_KEY`). Report it to the operator.
