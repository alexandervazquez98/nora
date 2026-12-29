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

Approval = ChatApproval | TerminalApproval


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


def spend_approval(approval: Approval) -> None:
    """Use up an approval; call it right before the first SET."""
    if isinstance(approval, TerminalApproval):
        approval.spend()
    # A dialog approval never leaves the call that asked for it.


def approval_note(approval: Approval | None) -> str:
    """Text for the intervention record: who approved, and how."""
    if approval is None:
        return ""
    return f"; approved_by={approval.operator_id!r}; approval_method={approval_method(approval)}"


def approval_method(approval: Approval) -> str:
    """How the person approved: ``terminal`` or ``chat_dialog``."""
    return "terminal" if isinstance(approval, TerminalApproval) else "chat_dialog"


__all__ = [
    "Approval",
    "approval_method",
    "approval_note",
    "request_approval",
    "spend_approval",
]
