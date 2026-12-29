"""Stand-ins for the person who approves a change in driver tests."""

from __future__ import annotations

from nora.drivers.exceptions import AutonomousMutationRejected
from nora.hitl.chat_approval import ApprovalRequest, ChatApproval


def approve(_request: ApprovalRequest) -> ChatApproval:
    return ChatApproval("tester")


def refuse(_request: ApprovalRequest) -> ChatApproval:
    raise AutonomousMutationRejected("not approved")
