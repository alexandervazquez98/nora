"""Changes waiting for a person to approve them in the terminal.

When NORA cannot show a dialog, it stores the change and returns a short
reference. A person reviews and approves that exact change with
``nora hitl approve <reference>``; the model then repeats the call with
the reference. The reference proves nothing by itself, so it is safe for
the model to see and copy it.

The server and the CLI are different processes and share a SQLite file.
Approvals are signed with ``NORA_HITL_SIGNING_KEY``, so editing the file
does not approve anything. Communities and other parameters are kept only
as a keyed fingerprint.
"""

from __future__ import annotations

import hashlib
import hmac
import logging
import os
import secrets
import sqlite3
import threading
import time
from collections import deque
from collections.abc import Iterator
from contextlib import closing, contextmanager, suppress
from dataclasses import dataclass
from pathlib import Path
from typing import Final

from pydantic import SecretStr

from nora.config import Settings, hitl_kill_switch_active
from nora.drivers.exceptions import AutonomousMutationRejected
from nora.hitl.chat_approval import ApprovalRequest

logger = logging.getLogger(__name__)

# No 0/O or 1/I: a person may type the reference.
_ALPHABET: Final[str] = "23456789ABCDEFGHJKLMNPQRSTUVWXYZ"
_MAX_UNKNOWN: Final[int] = 10
_UNKNOWN_WINDOW_SECONDS: Final[int] = 900
_KEEP_SECONDS: Final[int] = 86_400

_unknown_attempts: deque[float] = deque()
_attempts_lock = threading.Lock()


@dataclass(frozen=True)
class TerminalApproval:
    """An approved proposal, still unspent when it was checked."""

    operator_id: str
    reference: str
    store: ProposalStore

    def spend(self) -> None:
        """Use the approval; call it right before the first SET."""
        self.store.spend(self.reference)


@dataclass(frozen=True)
class Proposal:
    """A stored change, as the person sees it."""

    reference: str
    message: str


class ProposalStore:
    """Proposals and their approvals, shared by the server and the CLI."""

    def __init__(self, path: Path, signing_key: SecretStr | None, *, ttl_seconds: int) -> None:
        key = signing_key.get_secret_value() if signing_key else ""
        if not key:
            raise _rejected("Approval references need NORA_HITL_SIGNING_KEY.")
        if ttl_seconds <= 0 or hitl_kill_switch_active():
            raise _rejected("Approvals are turned off on this server.")
        self._path = path
        self._key = key.encode()
        self._ttl = ttl_seconds

    @classmethod
    def from_settings(cls, settings: Settings) -> ProposalStore:
        return cls(
            settings.nora_approvals_path,
            settings.nora_hitl_signing_key,
            ttl_seconds=settings.nora_hitl_token_ttl_seconds,
        )

    def create(self, request: ApprovalRequest) -> str:
        """Store ``request`` and return its reference."""
        now = time.time()
        raw = "".join(secrets.choice(_ALPHABET) for _ in range(8))
        reference = f"{raw[:4]}-{raw[4:]}"
        message, fingerprint = request.message(), self._fingerprint(request)
        seal = self._mac("proposal", reference, message, fingerprint)
        with self._db() as db:
            db.execute("DELETE FROM proposals WHERE expires_at < ?", (now - _KEEP_SECONDS,))
            db.execute(
                "INSERT INTO proposals (reference, message, fingerprint, seal, expires_at)"
                " VALUES (?, ?, ?, ?, ?)",
                (reference, message, fingerprint, seal, now + self._ttl),
            )
        return reference

    def pending(self, reference: str) -> Proposal:
        """Return a proposal that can still be approved."""
        reference, row = self._waiting(reference)
        return Proposal(reference, row["message"])

    def approve(self, reference: str, operator_id: str) -> None:
        """Record that ``operator_id`` approved the proposal."""
        operator_id = operator_id.strip()
        if not operator_id:
            raise _rejected("The operator id is empty.")
        reference, row = self._waiting(reference)
        expires_at = time.time() + self._ttl
        signature = self._sign(reference, row["fingerprint"], operator_id, expires_at)
        with self._db() as db:
            done = db.execute(
                "UPDATE proposals SET operator_id = ?, expires_at = ?, signature = ?"
                " WHERE reference = ? AND operator_id IS NULL",
                (operator_id, expires_at, signature, reference),
            )
        if done.rowcount != 1:
            raise _rejected("The approval reference was already approved.")

    def check(self, reference: str, request: ApprovalRequest) -> TerminalApproval:
        """Return the approval of exactly ``request``, without spending it."""
        with _attempts_lock:
            now = time.time()
            while _unknown_attempts and _unknown_attempts[0] < now - _UNKNOWN_WINDOW_SECONDS:
                _unknown_attempts.popleft()
            if len(_unknown_attempts) >= _MAX_UNKNOWN:
                raise _rejected("Too many unknown approval references. Try again in 15 minutes.")
        reference, row = self._find(reference, count_unknown=True)
        if row["operator_id"] is None:
            raise _rejected(
                "The approval reference is not approved yet. "
                f"Ask the operator to run `nora hitl approve {reference}`."
            )
        expected = self._sign(reference, row["fingerprint"], row["operator_id"], row["expires_at"])
        if not hmac.compare_digest(expected.encode(), str(row["signature"]).encode()):
            raise _rejected("The approval signature is not valid.")
        if not hmac.compare_digest(self._fingerprint(request), row["fingerprint"]):
            raise _rejected("The approval reference is for a different change.")
        return TerminalApproval(row["operator_id"], reference, self)

    def spend(self, reference: str) -> None:
        """Use an approval once, even with simultaneous calls."""
        with self._db() as db:
            done = db.execute(
                "UPDATE proposals SET used_at = ?"
                " WHERE reference = ? AND used_at IS NULL AND expires_at > ?",
                (time.time(), reference, time.time()),
            )
        if done.rowcount != 1:
            self._find(reference)  # says whether it expired or was used
            raise _rejected("The approval could not be used.")

    def _waiting(self, reference: str) -> tuple[str, sqlite3.Row]:
        """Find a proposal nobody approved yet, exactly as NORA stored it."""
        reference, row = self._find(reference)
        if row["operator_id"] is not None:
            raise _rejected("The approval reference was already approved.")
        seal = self._mac("proposal", reference, str(row["message"]), str(row["fingerprint"]))
        if not hmac.compare_digest(seal.encode(), str(row["seal"]).encode()):
            raise _rejected("The stored change was altered. Ask for it again.")
        return reference, row

    def _find(self, reference: str, *, count_unknown: bool = False) -> tuple[str, sqlite3.Row]:
        reference = reference.strip().upper()
        with self._db() as db:
            row: sqlite3.Row | None = db.execute(
                "SELECT * FROM proposals WHERE reference = ?", (reference,)
            ).fetchone()
        if row is None:
            if count_unknown:
                with _attempts_lock:
                    _unknown_attempts.append(time.time())
            raise _rejected("The approval reference is unknown.")
        if row["used_at"] is not None:
            raise _rejected(
                "The approval reference was already used. This request changed nothing, "
                "but the earlier one may have: check the radio first."
            )
        if row["expires_at"] <= time.time():
            raise _rejected("The approval reference expired.")
        return reference, row

    @contextmanager
    def _db(self) -> Iterator[sqlite3.Connection]:
        """Open the file for one transaction."""
        try:
            self._path.parent.mkdir(parents=True, exist_ok=True)
            # SQLite would create the file with the default permissions. Never
            # open an existing one here: closing it would drop the locks that
            # SQLite holds for other threads.
            with suppress(FileExistsError):
                os.close(os.open(self._path, os.O_CREAT | os.O_EXCL | os.O_RDWR, 0o600))
            with closing(sqlite3.connect(self._path, timeout=5)) as db, db:
                db.row_factory = sqlite3.Row
                db.execute(
                    "CREATE TABLE IF NOT EXISTS proposals ("
                    "reference TEXT PRIMARY KEY, message TEXT NOT NULL,"
                    "fingerprint TEXT NOT NULL, seal TEXT NOT NULL, expires_at REAL NOT NULL,"
                    "operator_id TEXT, signature TEXT, used_at REAL)"
                )
                yield db
        except (OSError, sqlite3.Error) as exc:
            logger.error("approvals: cannot use %s. error=%r", self._path, exc)
            raise _rejected(
                "NORA cannot use its approvals file. Check NORA_APPROVALS_PATH, "
                "its permissions and the server log."
            ) from None

    def _fingerprint(self, request: ApprovalRequest) -> str:
        return self._mac("request", request.message(), request.parameters)

    def _sign(self, reference: str, fingerprint: str, operator_id: str, expires_at: float) -> str:
        return self._mac("approval", reference, fingerprint, operator_id, repr(expires_at))

    def _mac(self, *parts: str) -> str:
        # Length prefixes keep ("ab", "c") and ("a", "bc") apart.
        body = "".join(f"{len(part)}:{part}" for part in parts)
        return hmac.new(self._key, body.encode(), hashlib.sha256).hexdigest()


def _rejected(reason: str) -> AutonomousMutationRejected:
    return AutonomousMutationRejected(f"autonomous device mutation rejected: {reason}")


__all__ = ["Proposal", "ProposalStore", "TerminalApproval"]
