"""One run of the agent, as the page sees it.

The work is the same code ``quarterly run`` uses: ``categorise``, ``year_to_date`` and
``submit_with_agent`` with its ``ApprovalGate``. Only the question changes: instead of
``ask_in_terminal``, ``Run.ask`` waits for what the human types into the page.

Why threads: the gate's question is a blocking call (it waits for a person). On the web
server's own event loop it would freeze the page that has to answer it, so each piece of
work gets its own thread and event loop.
"""

from __future__ import annotations

import asyncio
import json
import queue
import secrets
import threading
import time
from collections.abc import Awaitable, Callable, Coroutine, Sequence
from dataclasses import dataclass, field
from enum import StrEnum
from pathlib import Path
from typing import Any

from mtd_mcp.models import CumulativeSummary
from quarterly_agent.approval import APPROVAL_TIMEOUT_S, ApprovalGate, AskHuman, Target
from quarterly_agent.categoriser import StructuredCall, categorise
from quarterly_agent.evaluate import fingerprint
from quarterly_agent.run import PROFILES, load_transactions, verdict, year_to_date
from soletraderbench.schema import Label, LabelledTransaction

# The signature of run.submit_with_agent, so tests can pass a fake.
Submit = Callable[..., Awaitable[tuple[ApprovalGate, dict[str, Any] | None, str]]]


class Stage(StrEnum):
    SORTING = "sorting"  # the model is labelling the bank lines
    REVIEW = "review"  # labelled; the human is looking
    PREPARING = "preparing"  # the agent is preparing the update; nothing sent
    APPROVE = "approve"  # the gate is waiting for the typed code
    SENDING = "sending"  # an answer was given; waiting for the result
    DONE = "done"
    FAILED = "failed"  # labelling failed, so there is nothing to show


@dataclass
class Outcome:
    kind: str  # "verified", "not_submitted" or "check"
    message: str
    agent_note: str = ""


@dataclass
class Run:
    persona: str
    quarter: int
    saved: bool  # opened from a saved evaluation: free to view, never submitted
    id: str = field(default_factory=lambda: secrets.token_hex(8))
    stage: Stage = Stage.SORTING
    records: list[LabelledTransaction] = field(default_factory=list)
    summary: CumulativeSummary | None = None
    error: str = ""
    target: Target | None = None
    approve_by: float | None = None  # wall-clock time the question expires
    outcome: Outcome | None = None
    _answers: queue.Queue[str] = field(default_factory=lambda: queue.Queue(maxsize=1))
    _answered: bool = False

    @property
    def review(self) -> list[LabelledTransaction]:
        return [r for r in self.records if r.label.needs_review]

    # --- labelling ---

    def finish_labelling(self, records: Sequence[LabelledTransaction]) -> None:
        self.records = list(records)
        self.summary = year_to_date(self.records, self.quarter)
        self.stage = Stage.REVIEW

    async def label(self, call: StructuredCall) -> None:
        try:
            txns = load_transactions(self.persona, self.quarter)
            self.finish_labelling(await categorise(txns, call, profile=PROFILES[self.persona]))
        except Exception as e:
            self.error = f"{type(e).__name__}: {e}"
            self.stage = Stage.FAILED

    # --- the human's answer ---

    def ask(self, question: str) -> str:
        """Called by the gate. Blocks until the page answers, or the time runs out."""
        # A fresh queue: nothing sent before the question was shown can answer it.
        self._answers = queue.Queue(maxsize=1)
        self.approve_by = time.time() + APPROVAL_TIMEOUT_S
        self.stage = Stage.APPROVE
        try:
            return self._answers.get(timeout=APPROVAL_TIMEOUT_S)
        except queue.Empty:
            return ""  # the gate treats anything but the code as a no

    def answer(self, typed: str) -> bool:
        """Pass on exactly what was typed. The gate, not this code, decides if it is a yes."""
        if self.stage is not Stage.APPROVE:
            return False
        self.stage = Stage.SENDING  # one answer per question
        self._answered = True
        self._answers.put_nowait(typed)
        return True

    # --- submitting ---

    async def submit(self, submit: Submit, *, allow_open_period: bool) -> None:
        assert self.target is not None and self.summary is not None  # noqa: S101 (set by the route)
        ask: AskHuman = self.ask
        try:
            gate, result, closing = await submit(
                self.target, self.summary, self.review, ask, allow_open_period=allow_open_period
            )
            if not gate.approved:
                kind = "not_submitted"
            elif result and result.get("status") == "verified":
                kind = "verified"
            else:
                kind = "check"
            self.outcome = Outcome(kind, verdict(gate.approved, result), closing)
        except Exception as e:
            # Once an answer was given the update may already be with HMRC, so never
            # say "not submitted" unless the question was still unanswered.
            if self._answered:
                message = "UNKNOWN: the run stopped after you answered. Check what HMRC holds."
                self.outcome = Outcome("check", message, f"{type(e).__name__}: {e}")
            else:
                message = "NOT SUBMITTED: the run stopped before you were asked."
                self.outcome = Outcome("not_submitted", message, f"{type(e).__name__}: {e}")
        self.stage = Stage.DONE


def in_thread(work: Callable[[], Coroutine[Any, Any, None]]) -> None:
    threading.Thread(target=lambda: asyncio.run(work()), daemon=True).start()


# --- saved examples -----------------------------------------------------------


def find_saved(persona: str, folder: Path) -> Path | None:
    """The newest saved evaluation answer made with today's data, rules and model."""
    current = fingerprint()
    for path in sorted(folder.glob(f"*/{persona}-*.json"), reverse=True):
        saved = json.loads(path.read_text(encoding="utf-8"))
        if saved.get("fingerprint") == current and "labels" in saved:
            return path
    return None


def open_saved(persona: str, quarter: int, path: Path) -> Run:
    labels = json.loads(path.read_text(encoding="utf-8"))["labels"]
    run = Run(persona, quarter, saved=True)
    run.finish_labelling(
        [
            LabelledTransaction(transaction=t, label=Label.model_validate(labels[t.id]))
            for t in load_transactions(persona, quarter)
        ]
    )
    return run
