"""``quarterly run``: one persona, one quarter, end to end against the HMRC sandbox.

    uv run quarterly run --persona plumber --quarter 1 --nino <test NINO> --business-id <id>

Bank lines come from SoleTraderBench (the labels are never read). The final
answer is decided by code from the submit tool's own result, never from the
model's closing text: "submitted" is printed only for a verified read-back.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import sys
from collections.abc import Callable, Sequence
from datetime import date
from pathlib import Path
from typing import Any

from claude_agent_sdk import (
    AssistantMessage,
    ClaudeAgentOptions,
    HookContext,
    HookInput,
    HookMatcher,
    ResultMessage,
    TextBlock,
    query,
)
from claude_agent_sdk.types import SyncHookJSONOutput

from mtd_mcp.models import CumulativeSummary
from quarterly_agent.approval import (
    APPROVAL_TIMEOUT_S,
    SUBMIT,
    ApprovalGate,
    AskHuman,
    Target,
    ask_in_terminal,
)
from quarterly_agent.categoriser import categorise
from soletraderbench.generate import QUARTER_ENDS, totals
from soletraderbench.personas import PERSONAS
from soletraderbench.schema import LabelledTransaction, Transaction

MODEL = "claude-opus-5-5"
TAX_YEAR = "2026-27"
YEAR_START = date(2026, 4, 6)
DATA = Path("bench/data/v1/transactions.jsonl")
PERSONA_IDS = tuple(p.id for p in PERSONAS)
PROFILES = {p.id: p.profile for p in PERSONAS}


# --- step 0: input ----------------------------------------------------------


def load_transactions(persona: str, quarter: int, path: Path = DATA) -> list[Transaction]:
    """Year to date: every line from 6 April to the end of the chosen quarter."""
    # An unknown persona would give no lines and an empty summary, and submitting that
    # would replace the year-to-date figures already held in the sandbox.
    if persona not in PERSONA_IDS:
        raise ValueError(f"unknown persona {persona!r}; expected one of {', '.join(PERSONA_IDS)}")
    end = QUARTER_ENDS[quarter - 1]
    with path.open(encoding="utf-8") as f:
        txns = [Transaction.model_validate_json(line) for line in f if line.strip()]
    return [t for t in txns if t.persona == persona and t.date <= end]


# --- step 1: categorise (model, no tools) -----------------------------------


async def claude_structured(system: str, prompt: str, schema: dict[str, Any]) -> Any:
    options = ClaudeAgentOptions(
        model=MODEL,
        system_prompt=system,
        tools=[],  # no built-in tools: it can only answer
        setting_sources=[],  # ignore the user's Claude Code settings
        output_format={"type": "json_schema", "schema": schema},
        max_turns=3,
    )
    result: ResultMessage | None = None
    async for message in query(prompt=prompt, options=options):
        if isinstance(message, ResultMessage):
            result = message
    if result is None or result.is_error:
        raise RuntimeError(f"Categoriser failed: {result.errors if result else 'no result'}")
    return result.structured_output


# --- step 2: totals (code, no model) ----------------------------------------


def year_to_date(records: Sequence[LabelledTransaction], quarter: int) -> CumulativeSummary:
    end = QUARTER_ENDS[quarter - 1]
    figures = totals(list(records), end)  # integer pence; needs-review lines left out
    return CumulativeSummary.model_validate(
        {"periodDates": {"periodStartDate": YEAR_START, "periodEndDate": end}, **figures}
    )


# --- step 3: submit (model + mtd-mcp, behind the gate) ----------------------


def submission_prompt(target: Target, summary: CumulativeSummary) -> str:
    body = summary.model_dump(mode="json", by_alias=True, exclude_none=True)
    return (
        "Submit this self-employment quarterly update to the HMRC sandbox.\n"
        f"nino: {target.nino}\nbusiness_id: {target.business_id}\ntax_year: {target.tax_year}\n"
        f"summary (pass exactly as given, do not change any figure):\n{json.dumps(body)}\n\n"
        "Steps: call prepare_quarterly_update with these values; then call "
        "submit_quarterly_update with the approval_token it returns. If a call is denied, "
        "stop and say why. Finish with one sentence stating the status the submit tool "
        "returned. Do not call any tool more than once."
    )


def _status_from(tool_response: Any) -> dict[str, Any] | None:
    """Find the submit tool's structured result, whatever wrapper the SDK puts round it."""
    candidates: list[Any] = [tool_response]
    while candidates:
        item = candidates.pop()
        if isinstance(item, dict):
            if "status" in item and "taxYear" in item:
                return item
            candidates.extend(item.values())
        elif isinstance(item, list):
            candidates.extend(item)
        elif isinstance(item, str) and item.lstrip().startswith("{"):
            try:
                candidates.append(json.loads(item))
            except ValueError:
                pass
    return None


async def submit_with_agent(
    target: Target,
    summary: CumulativeSummary,
    review: Sequence[LabelledTransaction],
    ask: AskHuman,
    *,
    allow_open_period: bool = False,
) -> tuple[ApprovalGate, dict[str, Any] | None, str]:
    gate = ApprovalGate(target, summary, review, ask)
    captured: dict[str, Any] = {}
    server_env = {"HMRC_TEST_SCENARIO": "STATEFUL"}  # needed for read-back
    if allow_open_period:
        server_env["HMRC_ALLOW_OPEN_PERIODS"] = "1"

    async def capture(
        hook_input: HookInput, tool_use_id: str | None, context: HookContext
    ) -> SyncHookJSONOutput:
        if hook_input["hook_event_name"] == "PostToolUse" and hook_input["tool_name"] == SUBMIT:
            captured["result"] = _status_from(hook_input["tool_response"])
        return {}

    options = ClaudeAgentOptions(
        model=MODEL,
        system_prompt=(
            "You operate an HMRC sandbox MCP server for a bookkeeping agent. You pass figures "
            "through unchanged; you never compute or alter them. Sandbox only; not tax advice."
        ),
        tools=[],  # no built-in tools (no shell, no files): only the mtd server's tools
        mcp_servers={
            "mtd": {
                "type": "stdio",
                "command": sys.executable,
                "args": ["-m", "mtd_mcp.server"],
                "env": server_env,
            }
        },
        strict_mcp_config=True,
        setting_sources=[],
        hooks={
            # The gate waits for the human, so give it as long as the approval token lasts.
            "PreToolUse": [
                HookMatcher(hooks=[gate], on_failure="block", timeout=APPROVAL_TIMEOUT_S)
            ],
            "PostToolUse": [HookMatcher(matcher=SUBMIT, hooks=[capture])],
        },
        max_turns=6,
    )
    closing = ""
    async for message in query(prompt=submission_prompt(target, summary), options=options):
        if isinstance(message, AssistantMessage):
            texts = [b.text for b in message.content if isinstance(b, TextBlock)]
            if texts:
                closing = " ".join(texts)
    return gate, captured.get("result"), closing


# --- the whole run ----------------------------------------------------------


def verdict(approved: bool, result: dict[str, Any] | None) -> str:
    if not approved:
        return "NOT SUBMITTED: no human approval."
    if result is None:
        return "UNKNOWN: approved, but no submit result was seen. Check get_quarterly_update."
    status = result.get("status")
    if status == "verified":
        return "SUBMITTED and verified: HMRC's copy matches every figure."
    return f"NOT CONFIRMED ({status}): {result.get('message', '')} {result.get('differences', '')}"


async def run(
    args: argparse.Namespace,
    ask: AskHuman = ask_in_terminal,
    today: Callable[[], date] = date.today,
) -> int:
    end = QUARTER_ENDS[args.quarter - 1]
    if end >= today() and not args.allow_open_period:
        # The server refuses this too; stopping here saves a model call that can't be used.
        print(
            f"Q{args.quarter} ends on {end}, which has not passed yet, so it can't be submitted. "
            "For synthetic future-dated bench data, rerun with --allow-open-period."
        )
        return 2
    txns = load_transactions(args.persona, args.quarter)
    print(f"{len(txns)} bank lines for {args.persona}, 6 April to {QUARTER_ENDS[args.quarter - 1]}")
    records = await categorise(txns, claude_structured, profile=PROFILES[args.persona])
    review = [r for r in records if r.label.needs_review]
    print(f"Categorised: {len(records) - len(review)} labelled, {len(review)} need review")

    summary = year_to_date(records, args.quarter)
    target = Target(args.nino, args.business_id, TAX_YEAR)
    gate, result, closing = await submit_with_agent(
        target, summary, review, ask, allow_open_period=args.allow_open_period
    )
    if closing:
        print(f"Agent: {closing}")
    if gate.answer is not None:
        print(f"Answer received: {gate.answer!r}")
    print(verdict(gate.approved, result))
    return 0 if result and result.get("status") == "verified" else 1


def main(argv: Sequence[str] | None = None) -> None:
    parser = argparse.ArgumentParser(prog="quarterly", description=__doc__.splitlines()[0])
    sub = parser.add_subparsers(dest="command", required=True)
    r = sub.add_parser("run", help="categorise, total and submit one quarter")
    r.add_argument("--persona", choices=PERSONA_IDS, required=True)
    r.add_argument("--quarter", type=int, choices=[1, 2, 3, 4], required=True)
    r.add_argument("--nino", required=True, help="the sandbox test user's NINO")
    r.add_argument("--business-id", required=True)
    r.add_argument(
        "--allow-open-period",
        action="store_true",
        help="sandbox bench runs only: allow a quarter that has not ended yet "
        "(SoleTraderBench's 2026-27 data runs ahead of the calendar)",
    )
    args = parser.parse_args(argv)
    raise SystemExit(asyncio.run(run(args)))


if __name__ == "__main__":
    main()
