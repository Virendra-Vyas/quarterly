"""The human approval gate, as a PreToolUse hook.

Why a PreToolUse hook and not ``can_use_tool``: the hook runs for every tool call,
whatever the permission rules or settings say, so nothing can route around it. It
is registered with ``on_failure="block"``: if the gate itself crashes, the call is
blocked, never allowed.

What it enforces, per tool:

- ``prepare_quarterly_update``: allowed only if the figures are exactly the ones the
  code computed. The model passes the summary along; it may not edit it.
- ``submit_quarterly_update``: shows the human the figures and every needs-review
  line, and allows the call only if the human types the last 4 characters of the
  business ID. A plain "yes" typed ahead or sent to the wrong window can't do it.
- ``get_quarterly_update``: read-only, allowed.
- anything else: denied.

Together with the server's approval token (exact figures, once, 15 minutes) this
means: what HMRC receives is what code computed and what the human approved.
"""

from __future__ import annotations

import sys
import time
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from decimal import Decimal
from typing import Any, Literal

from claude_agent_sdk import HookContext, HookInput
from claude_agent_sdk.types import SyncHookJSONOutput
from pydantic import ValidationError

from mtd_mcp.models import CumulativeSummary
from soletraderbench.schema import LabelledTransaction

SERVER = "mtd"
PREPARE = f"mcp__{SERVER}__prepare_quarterly_update"
SUBMIT = f"mcp__{SERVER}__submit_quarterly_update"
READ_BACK = f"mcp__{SERVER}__get_quarterly_update"

# Shows the human a question and returns exactly what they typed.
AskHuman = Callable[[str], str]

# How long the human has to answer, in seconds. The question is asked inside the
# hook, and with on_failure="block" a timed-out gate blocks the submit. 15 minutes
# matches the server's approval token, which cannot be used after that anyway.
APPROVAL_TIMEOUT_S = 15 * 60


@dataclass(frozen=True)
class Target:
    """Who and what the update is for. The model may not change these either."""

    nino: str
    business_id: str
    tax_year: str


def _decision(decision: Literal["allow", "deny"], reason: str) -> SyncHookJSONOutput:
    return {
        "hookSpecificOutput": {
            "hookEventName": "PreToolUse",
            "permissionDecision": decision,
            "permissionDecisionReason": reason,
        }
    }


def describe(summary: CumulativeSummary, review: Sequence[LabelledTransaction]) -> str:
    """The text the human approves. Plain sums only: not a tax calculation."""
    dates = summary.period_dates
    lines = [
        f"Quarterly update, year to date {dates.period_start_date} to {dates.period_end_date}",
        "",
        "Income:",
    ]
    for name, value in summary.period_income.model_dump(by_alias=True).items():
        if value:
            lines.append(f"  {name:<34} £{value:>12,.2f}")
    lines.append("Expenses (of which disallowable):")
    disallowable = summary.period_disallowable_expenses.model_dump(by_alias=True)
    for name, value in summary.period_expenses.model_dump(by_alias=True).items():
        if value:
            dis = disallowable.get(f"{name}Disallowable") or Decimal(0)
            extra = f"  (£{dis:,.2f})" if dis else ""
            lines.append(f"  {name:<34} £{value:>12,.2f}{extra}")
    if review:
        lines += ["", f"NOT included: {len(review)} line(s) need your review first:"]
        for r in review:
            t = r.transaction
            lines.append(
                f"  {t.date} {t.description[:40]:<40} £{t.amount:>10,.2f}  {r.label.rationale}"
            )
    lines += ["", "Not tax advice. HMRC sandbox only."]
    return "\n".join(lines)


class ApprovalGate:
    def __init__(
        self,
        target: Target,
        expected: CumulativeSummary,
        review: Sequence[LabelledTransaction],
        ask: AskHuman,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self._target = target
        self._expected = expected
        self._review = review
        self._ask = ask
        self._clock = clock
        self.approved = False  # for the run report: did a human approve?
        self.answer: str | None = None  # for the run report: what they typed

    async def __call__(
        self, hook_input: HookInput, tool_use_id: str | None, context: HookContext
    ) -> SyncHookJSONOutput:
        if hook_input["hook_event_name"] != "PreToolUse":
            return _decision("deny", "The approval gate only handles PreToolUse.")
        tool = hook_input["tool_name"]
        args = hook_input["tool_input"]

        if tool == READ_BACK:
            return _decision("allow", "Read-only.")
        if tool == PREPARE:
            return self._check_prepare(args)
        if tool == SUBMIT:
            t = self._target
            code = confirmation_code(t)
            question = (
                describe(self._expected, self._review)
                + f"\n\nBusiness {t.business_id}, tax year {t.tax_year}. To submit this to "
                f"HMRC, type {code} (the business ID's last 4 characters). Anything else cancels."
            )
            asked_at = self._clock()
            self.answer = self._ask(question)
            yes = self.answer.strip().upper() == code
            if self._clock() - asked_at >= APPROVAL_TIMEOUT_S:
                # The SDK has already timed the hook out and blocked the call, so a
                # yes now would approve nothing. Don't report it as an approval.
                return _decision("deny", "The answer came too late. Do not retry; report this.")
            if yes:
                self.approved = True
                return _decision("allow", "The human approved this submission.")
            return _decision("deny", "The human did not approve. Do not retry; report this.")
        return _decision("deny", f"{tool} is not available in this run.")

    def _check_prepare(self, args: dict[str, Any]) -> SyncHookJSONOutput:
        t = self._target
        if (args.get("nino"), args.get("business_id"), args.get("tax_year")) != (
            t.nino,
            t.business_id,
            t.tax_year,
        ):
            return _decision("deny", "Wrong taxpayer, business or tax year. Use the ones given.")
        try:
            proposed = CumulativeSummary.model_validate(args.get("summary"))
        except ValidationError:
            return _decision("deny", "The summary is not valid. Pass the computed totals as given.")
        if proposed != self._expected:
            return _decision(
                "deny",
                "These figures differ from the totals computed in code. Pass the "
                "computed totals exactly as given; do not change any figure.",
            )
        return _decision("allow", "Figures match the computed totals.")


def confirmation_code(target: Target) -> str:
    """What the human must type: specific to this business, so a stray "yes" can't approve."""
    return target.business_id[-4:].upper()


def ask_in_terminal(question: str) -> str:
    _discard_typed_ahead()
    print(question)
    return input("Type it here: ")


def _discard_typed_ahead() -> None:
    """Drop anything typed before the question was shown, so it can't answer it."""
    if not sys.stdin.isatty():
        return
    if sys.platform == "win32":
        import msvcrt

        while msvcrt.kbhit():
            msvcrt.getwch()
    else:
        import termios

        termios.tcflush(sys.stdin, termios.TCIFLUSH)
