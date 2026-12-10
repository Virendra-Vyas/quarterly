"""Approval tokens for the write path.

Submitting is two tool calls:

1. ``prepare_quarterly_update`` validates the figures, stores them here and returns
   a preview plus an approval token. Nothing is sent to HMRC.
2. ``submit_quarterly_update`` takes *only* the token. It sends exactly the stored
   figures, so nothing can change between what the human saw and what HMRC gets.

What the token does and does not prove (be precise about this in interviews):

- It DOES guarantee the submitted figures are byte-for-byte the previewed ones,
  that each preview is submitted at most once, and that stale previews expire.
- It does NOT prove a human said yes. The model holds the token and could call
  submit itself. The human gate is the agent's job: its approval hook intercepts
  ``submit_quarterly_update``, shows the preview, and only lets the call through
  on an explicit yes. Server-side binding + agent-side gate = defence in depth.

Tokens live in memory only: restarting the server cancels every pending preview,
which is the safe direction to fail.
"""

from __future__ import annotations

import secrets
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta

from mtd_mcp.models import CumulativeSummary

DEFAULT_TTL = timedelta(minutes=15)


@dataclass(frozen=True)
class PendingSubmission:
    nino: str
    business_id: str
    tax_year: str
    summary: CumulativeSummary
    expires_at: datetime


class ApprovalError(Exception):
    """The token is unknown, already used or expired. Prepare the update again."""


class ApprovalStore:
    def __init__(
        self,
        ttl: timedelta = DEFAULT_TTL,
        clock: Callable[[], datetime] = lambda: datetime.now(UTC),
    ) -> None:
        self._ttl = ttl
        self._clock = clock
        self._pending: dict[str, PendingSubmission] = {}

    def issue(
        self, *, nino: str, business_id: str, tax_year: str, summary: CumulativeSummary
    ) -> tuple[str, PendingSubmission]:
        self._drop_expired()
        token = secrets.token_urlsafe(16)  # 128 bits: unguessable
        pending = PendingSubmission(
            nino=nino,
            business_id=business_id,
            tax_year=tax_year,
            summary=summary,
            expires_at=self._clock() + self._ttl,
        )
        self._pending[token] = pending
        return token, pending

    def redeem(self, token: str) -> PendingSubmission:
        """Remove and return the pending submission. Single use: a second call fails,
        even if the first submission then failed at HMRC (prepare again)."""
        pending = self._pending.pop(token, None)
        if pending is None:
            raise ApprovalError("Unknown or already-used approval token. Prepare the update again.")
        if self._clock() >= pending.expires_at:
            raise ApprovalError("Approval token has expired. Prepare the update again.")
        return pending

    def _drop_expired(self) -> None:
        now = self._clock()
        for token in [t for t, p in self._pending.items() if now >= p.expires_at]:
            del self._pending[token]
