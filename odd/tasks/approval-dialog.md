# Approval dialog and short approval reference (issue #135)

Objective: a person approves each radio change outside the model's reach. Branch `feat/approval-dialog` (from `0811049`).
Delivery: `ask-on-risk`, one PR per task. Tests: `.venv/bin/python -m pytest -q -n auto`.

## Specs

- **S1.** Migration and reboot open an MCP dialog showing the radio, the action and its parameters. The approval is valid only for that call.
- **S2.** NORA requires the signed identity sent by Open WebUI, and records who approved, what and when.
- **S3.** `hitl_mint_token` leaves the MCP surface: the model cannot approve its own changes. JSON tokens stop being accepted.
- **S4.** For clients without dialogs, "una persona aprueba desde la terminal con una referencia corta, ligada también a una sola operación".
- **S5.** From #135: "Una referencia desconocida, vencida o ya usada se rechaza antes de enviar cualquier SNMP SET", "Una referencia sirve para una sola operación, también con dos llamadas simultáneas", "Hay un límite de intentos con referencias desconocidas", "El error permite distinguir los tres casos de rechazo".
- **S6.** The spectrum sweep uses the same approval instead of `operator_confirmed`.
- **S7.** The orchestrator prompt describes the new flow. Simulate it with Gemma before merging, and report miscopied references.

## Tasks

- [x] T1 (S1, S2): dialog for migration and reboot. Inline. `01c6581`, `01df8df`, PR #136.
- [x] T2a (S4, S5): stored change proposals and `nora hitl approve <reference>`. Inline. Branch `feat/approval-reference`, on top of T1. Reviewed. PR #137.
- [ ] T2b (S3): removal of tokens and `hitl_mint_token`, with the prompt lines that named them (0.3.9). Inline. Branch `feat/remove-approval-tokens`, on top of T2a. `1e49b8d`, `6f8aad4`, `0832afb`. Reviewed. Pending the Gemma simulation and the PR.
- [x] T3 (S6): spectrum sweep. Inline. Branch `feat/spectrum-approval`, on top of T2b. `e91022a`, `3e2eb73`. Suite, ruff and mypy pass. Native review declined by the user. Pending the PR.
- [ ] T4 (S7): simulate prompt 0.3.9, which already covers T2b and T3, with Gemma. Needs the user: remote machine.

## Log

- **L1 (2026-12-29), user:** "Resolver el #135, para que el modelo no copie el token." Design proposed in chat and accepted with "ok".
- **Evidence:** the dialog was tested end to end against Open WebUI 0.14.3 (Docker, real browser, fake model, no radios): approve, reject, decline, cancel, approve after 102 s, and expiry at 120 s.
- **Design for T2:** the tool stores a proposal and returns its reference; the person approves that proposal in the terminal. The reference carries no authority by itself, so the model may see it.
- **T1 keeps JSON tokens** working so each PR can be merged alone; T2 removes them.
- **T1 checks (2026-12-29):** RED (missing module), then 26 tests green, including one over real HTTP. Full suite: only `test_env_example_lists_every_read_variable` fails, because `.env.example` needs `NORA_CHAT_IDENTITY_JWT_SECRET=` and a deny rule keeps the agent from editing that file.
- **T1 risk:** item 2 (who can authorize radio changes) and item 3 (`approval_token` becomes optional). Native review due before the PR.
- **2026-12-29:** the user added the `.env.example` line; the full suite passes.
- **T1 native review (2026-12-29):** approved and acknowledged at `01c6581` with 5 non-blocking findings. All addressed in the next commit: the firmware vote is read again after the approval, 30 s of clock leeway, `pyjwt>=2.10.1`, one asserted reason per identity failure, and the exposure of the signed identity documented.
- **T2a native review (2026-12-29):** one critical finding (a reference sent with a token was ignored), corrected in `fix(hitl): reject a call with both a token and a reference`, validated and acknowledged. Its remaining minor findings are fixed in the next commit: the stored change is sealed, an existing approvals file is opened only by SQLite, and storage failures say why.
- **T2b (2026-12-29):** the prompt lines moved here from T4, because the prompt must not name a tool that no longer exists. `scripts/verify-install.sh` already listed fewer tools than the server has; only `hitl_mint_token` was removed from that list.
- **T2b native review (2026-12-29):** both code commits approved without critical findings. One minor finding was a real bug: a lifetime of zero set only in `.env` stopped references but not dialogs. Fixed with a test. Known and older than this feature: the tool list in `scripts/verify-install.sh` does not match the server, so that check cannot pass.
- **T3 (2026-12-29):** the approval is asked after the window and catalog checks, and the window is checked again after it, because a dialog can stay open for minutes. A sweep saves no intervention record, so its result and the server log name who approved. `tests/test_mcp_stdio_fixture.py` failed once in a full run (known instability, #89); the next full run passed.
