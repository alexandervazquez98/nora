"""Ask the signed-in chat user to approve one device change.

The question travels as an MCP elicitation: the chat client shows a
dialog and returns the person's answer straight to NORA. The model
neither sees the question nor carries the answer, and the approval never
leaves the call that asked for it, so it cannot be reused for another
device, action or frequency.

Who answered comes from the identity Open WebUI signs for each request
(``FORWARD_USER_INFO_HEADER_JWT_SECRET``). Without that signature any MCP
client could answer its own dialog, so nobody is asked.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass, field
from functools import partial
from typing import Any, Final, Literal

import anyio
import jwt
from anyio import from_thread
from fastmcp.server.dependencies import get_context, get_http_headers
from mcp.types import ClientCapabilities, ElicitationCapability

from nora.config import Settings, hitl_kill_switch_active
from nora.drivers.exceptions import AutonomousMutationRejected

logger = logging.getLogger(__name__)

REJECTED_MESSAGE: Final[str] = "autonomous device mutation rejected: operator approval required"
_IDENTITY_HEADER: Final[str] = "x-openwebui-user-jwt"
_IDENTITY_ISSUER: Final[str] = "open-webui"
# RFC 7518 section 3.2: an HS256 key needs at least 256 bits.
_MIN_SECRET_BYTES: Final[int] = 32
# Tolerated clock difference between Open WebUI and NORA.
_CLOCK_LEEWAY_SECONDS: Final[int] = 30
# Open WebUI closes the dialog after 120 s; this only bounds other clients.
_DIALOG_TIMEOUT_SECONDS: float = 180


@dataclass(frozen=True)
class ApprovalRequest:
    """What the person is asked to approve."""

    action: str
    details: tuple[tuple[str, str], ...]
    # Every parameter of the call, for binding an approval to it. May hold
    # communities, so it is never shown, logged or stored as is.
    parameters: str = field(default="", repr=False)

    def message(self) -> str:
        """Text for the person. Values stay on one line, so none can fake another."""
        lines = [f"{label}: {_one_line(value)}" for label, value in self.details]
        return "\n".join([self.action, *lines])


def _one_line(value: str) -> str:
    # Also drops terminal escapes and invisible direction marks.
    return " ".join("".join(c if c.isprintable() else " " for c in value).split())


class NobodyToAsk(AutonomousMutationRejected):
    """NORA could not show a dialog to an identified person."""


@dataclass(frozen=True)
class ChatApproval:
    """A person's approval of one request."""

    operator_id: str


def request_chat_approval(request: ApprovalRequest, settings: Settings) -> ChatApproval:
    """Show ``request`` to the signed-in person and wait for the answer.

    Call it from a synchronous tool: FastMCP runs those in a worker
    thread, and this function goes back to the event loop for the dialog.

    Raises:
        NobodyToAsk: there is no dialog or no verified person.
        AutonomousMutationRejected: approvals are off, or the person did
            not approve.
    """
    if hitl_kill_switch_active() or settings.nora_hitl_token_ttl_seconds <= 0:
        raise AutonomousMutationRejected(
            f"{REJECTED_MESSAGE}. Approvals are turned off on this server."
        )
    context = get_context()
    dialogs = ClientCapabilities(elicitation=ElicitationCapability())
    if not context.session.check_client_capability(dialogs):
        raise _rejected("This client cannot show approval dialogs.")
    operator_id = _signed_in_operator(settings)

    answer = from_thread.run(partial(_ask, request))
    logger.info("approval: action=%r operator=%r answer=%s", request.action, operator_id, answer)
    if answer != "Approve":
        raise AutonomousMutationRejected(
            f"autonomous device mutation rejected: not approved ({answer}). "
            "Nothing was changed. Do not retry unless the operator asks for it again."
        )
    return ChatApproval(operator_id=operator_id)


async def _ask(request: ApprovalRequest) -> str:
    """Return ``Approve``, or the reason there is no approval."""
    try:
        with anyio.fail_after(_DIALOG_TIMEOUT_SECONDS):
            result = await get_context().elicit(
                request.message(),
                response_type=Literal["Approve", "Reject"],  # type: ignore[arg-type]
                response_title="Decision",
            )
    except TimeoutError:
        return "no answer"
    except Exception as exc:  # noqa: BLE001 — without a clear answer there is no approval
        logger.warning("approval: the dialog failed. error=%r", exc)
        return "the dialog failed"
    if result.action == "accept":
        decision: Any = result.data
        return "Approve" if decision == "Approve" else "rejected"
    return "declined" if result.action == "decline" else "cancelled or no answer"


def _signed_in_operator(settings: Settings) -> str:
    """Identify the chat user from the identity signed by Open WebUI."""
    secret = settings.nora_chat_identity_jwt_secret
    key = secret.get_secret_value() if secret else ""
    if len(key.encode()) < _MIN_SECRET_BYTES:
        raise _rejected(
            "Approval dialogs are not configured: NORA_CHAT_IDENTITY_JWT_SECRET "
            f"needs at least {_MIN_SECRET_BYTES} bytes."
        )
    header = get_http_headers(include={_IDENTITY_HEADER}).get(_IDENTITY_HEADER)
    if not header:
        raise _rejected("The chat did not send a signed user identity.")
    try:
        claims = jwt.decode(
            header,
            key,
            algorithms=["HS256"],
            issuer=_IDENTITY_ISSUER,
            leeway=_CLOCK_LEEWAY_SECONDS,
            options={"require": ["exp", "iat", "iss", "sub"]},
        )
    except jwt.ExpiredSignatureError:
        raise _rejected(
            "The signed user identity expired. Ask the operator to send the request again."
        ) from None
    except jwt.InvalidTokenError:
        raise _rejected("The signed user identity is not valid.") from None
    operator_id = str(claims.get("email") or claims["sub"]).strip()
    if not operator_id:
        raise _rejected("The signed user identity names nobody.")
    return operator_id


def _rejected(reason: str) -> NobodyToAsk:
    return NobodyToAsk(f"{REJECTED_MESSAGE}. {reason}")


__all__ = ["ApprovalRequest", "ChatApproval", "NobodyToAsk", "request_chat_approval"]
