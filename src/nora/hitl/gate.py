"""Get a person's approval for one device change, by whatever way is available."""

from __future__ import annotations

from nora.config import Settings
from nora.drivers.exceptions import AutonomousMutationRejected
from nora.hitl.chat_approval import (
    ApprovalRequest,
    ChatApproval,
    NobodyToAsk,
    request_chat_approval,
)
from nora.hitl.proposals import ProposalStore, TerminalApproval
from nora.hitl.tokens import HitlApprovalToken, consume_approval_token

Approval = HitlApprovalToken | ChatApproval | TerminalApproval


def request_approval(
    request: ApprovalRequest, settings: Settings, reference: str | None = None
) -> ChatApproval | TerminalApproval:
    """Check ``reference``, or ask in the chat, or leave a proposal to approve.

    Raises:
        AutonomousMutationRejected: there is no approval yet. If NORA could
            not ask, the message carries the reference to approve.
    """
    if reference:
        return ProposalStore.from_settings(settings).check(reference, request)
    try:
        return request_chat_approval(request, settings)
    except NobodyToAsk as exc:
        try:
            new = ProposalStore.from_settings(settings).create(request)
        except AutonomousMutationRejected as store_error:
            raise AutonomousMutationRejected(f"{exc} {store_error}") from None
        raise AutonomousMutationRejected(
            f"{exc} Ask the operator to review and approve this change in the terminal with "
            f"`nora hitl approve {new}`. Once they confirm it, repeat this call with "
            f"approval_reference={new}."
        ) from None


def reject_two_approvals(token: str | None, reference: str | None) -> None:
    """Refuse a call with both, instead of silently ignoring one."""
    if token and reference:
        raise AutonomousMutationRejected(
            "autonomous device mutation rejected: send approval_reference or "
            "approval_token, not both. Nothing was changed."
        )


def spend_approval(approval: Approval) -> None:
    """Use up an approval; call it right before the first SET."""
    if isinstance(approval, HitlApprovalToken):
        consume_approval_token(approval)
    elif isinstance(approval, TerminalApproval):
        approval.spend()
    # A dialog approval never leaves the call that asked for it.


def approval_note(approval: Approval | None) -> str:
    """Text for the intervention record: who approved, and how."""
    if approval is None:
        return ""
    if isinstance(approval, HitlApprovalToken):
        method = "token"
    else:
        method = "terminal" if isinstance(approval, TerminalApproval) else "chat_dialog"
    return f"; approved_by={approval.operator_id!r}; approval_method={method}"


__all__ = [
    "Approval",
    "approval_note",
    "reject_two_approvals",
    "request_approval",
    "spend_approval",
]
