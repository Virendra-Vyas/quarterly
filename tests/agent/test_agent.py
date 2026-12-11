"""The agent's code paths, with no model and no network.

The model is replaced by a fake that returns SoleTraderBench's ground truth, so a
perfect categoriser must reproduce the bench's own year-to-date totals exactly.
"""

import argparse
import json
from datetime import date
from pathlib import Path
from typing import Any

import pytest

from mtd_mcp.approvals import DEFAULT_TTL
from mtd_mcp.models import CumulativeSummary
from quarterly_agent.approval import (
    APPROVAL_TIMEOUT_S,
    PREPARE,
    READ_BACK,
    SUBMIT,
    ApprovalGate,
    Target,
    ask_in_terminal,
    describe,
)
from quarterly_agent.categoriser import (
    LABEL_SCHEMA,
    categorise,
    system_prompt,
    to_labels,
    user_prompt,
)
from quarterly_agent.run import (
    PROFILES,
    _status_from,
    load_transactions,
    main,
    run,
    submit_with_agent,
    verdict,
    year_to_date,
)

pytestmark = pytest.mark.anyio

DATA = Path("bench/data/v1")
TARGET = Target("AA123456A", "XAIS12345678901", "2026-27")


def ground_truth() -> dict[str, dict[str, Any]]:
    with (DATA / "labels.jsonl").open(encoding="utf-8") as f:
        return {row["id"]: row for row in map(json.loads, f)}


def perfect_answer(ids: list[str]) -> dict[str, Any]:
    truth = ground_truth()
    return {"labels": [{k: v for k, v in truth[i].items() if k != "tags"} for i in ids]}


@pytest.fixture
def anyio_backend() -> str:
    return "asyncio"


# --- categoriser -------------------------------------------------------------


@pytest.mark.parametrize("persona", ["plumber", "taxi", "hairdresser"])
@pytest.mark.parametrize("quarter", [1, 4])
async def test_perfect_categoriser_reproduces_bench_totals(persona: str, quarter: int) -> None:
    txns = load_transactions(persona, quarter)

    async def fake_call(system: str, prompt: str, schema: dict[str, Any]) -> Any:
        assert schema is LABEL_SCHEMA
        return perfect_answer([t.id for t in txns])

    records = await categorise(txns, fake_call, profile="Plumber.")
    summary = year_to_date(records, quarter)

    bench = json.loads((DATA / "totals.json").read_text(encoding="utf-8"))[persona][quarter - 1]
    assert summary == CumulativeSummary.model_validate(bench)


def test_invalid_missing_and_duplicate_labels_become_review_items() -> None:
    txns = load_transactions("plumber", 1)[:4]
    a, b, c, d = (t.id for t in txns)
    good = perfect_answer([a])["labels"][0]
    answer = {
        "labels": [
            good,
            # income with an allowable flag breaks the Label rules
            {**good, "id": b, "kind": "income", "category": "turnover", "allowable": True},
            {**good, "id": c},
            {**good, "id": c},  # two labels for one line: ambiguous
            # d is missing
        ]
    }

    labels = {r.transaction.id: r.label for r in to_labels(txns, answer)}

    assert not labels[a].needs_review
    assert labels[b].needs_review and "invalid" in labels[b].rationale
    assert labels[c].needs_review
    assert labels[d].needs_review


def test_garbage_answer_flags_every_line() -> None:
    txns = load_transactions("plumber", 1)[:3]
    assert all(r.label.needs_review for r in to_labels(txns, "not json"))


def test_review_lines_are_left_out_of_totals() -> None:
    txns = load_transactions("plumber", 1)
    nothing = year_to_date(to_labels(txns, {}), 1)  # every line needs review
    assert (
        nothing.period_expenses.model_dump()
        == CumulativeSummary.model_validate(
            {"periodDates": nothing.period_dates.model_dump(by_alias=True)}
        ).period_expenses.model_dump()
    )


def test_prompt_carries_the_rules_and_the_abstention_instruction() -> None:
    prompt = system_prompt()
    assert "<labelling_rules>" in prompt and "R-UNK-1" in prompt
    assert "needs_review" in prompt


def test_prompt_says_review_and_excluded_lines_still_need_valid_fields() -> None:
    # Live runs lost two correct labels to validation: a review expense with allowable
    # null (designer home energy) and an R-TRV-6 line sent as an expense (photographer).
    prompt = system_prompt()
    assert "a needs-review expense still gives its best-guess category and allowable" in prompt
    assert "R-TRV-6" in prompt and "is kind excluded" in prompt


def test_load_is_year_to_date_for_one_persona() -> None:
    q1, q2 = load_transactions("courier", 1), load_transactions("courier", 2)
    assert {t.persona for t in q2} == {"courier"}
    assert set(q1) < set(q2)
    assert max(t.date for t in q1).isoformat() <= "2026-07-05"


def test_unknown_persona_is_refused() -> None:
    # A typo must stop the run, not submit an empty year-to-date update.
    with pytest.raises(ValueError, match="unknown persona"):
        load_transactions("plumbr", 1)
    with pytest.raises(SystemExit):
        main(["run", "--persona", "plumbr", "--quarter", "1", "--nino", "x", "--business-id", "y"])


def test_prompt_carries_bank_refs_for_the_duplicate_rule() -> None:
    txns = load_transactions("plumber", 1)
    lines = json.loads(user_prompt(txns, "Plumber.").split("Label these bank lines:\n", 1)[1])
    assert [line["bank_ref"] for line in lines] == [t.bank_ref for t in txns]


async def test_the_model_is_told_about_the_business_before_the_bank_lines() -> None:
    # The same fuel bill is cost of goods for the taxi driver, travel for the courier
    # and excluded for the photographer on mileage: only the profile tells them apart.
    prompts: list[str] = []

    async def fake_call(system: str, prompt: str, schema: dict[str, Any]) -> Any:
        prompts.append(prompt)
        return {"labels": []}

    await categorise(load_transactions("taxi", 1), fake_call, profile=PROFILES["taxi"])

    assert prompts[0].startswith(f"About this business: {PROFILES['taxi']}\n")
    assert "only for private-hire work" in PROFILES["taxi"]


# --- approval gate -------------------------------------------------------------


def summary() -> CumulativeSummary:
    return CumulativeSummary.model_validate(
        {
            "periodDates": {"periodStartDate": "2026-04-06", "periodEndDate": "2026-07-05"},
            "periodIncome": {"turnover": "1000.00"},
            "periodExpenses": {"adminCosts": "50.00"},
        }
    )


def pre(tool: str, args: dict[str, Any]) -> Any:
    return {"hook_event_name": "PreToolUse", "tool_name": tool, "tool_input": args}


def prepare_args(**changes: Any) -> dict[str, Any]:
    args = {
        "nino": TARGET.nino,
        "business_id": TARGET.business_id,
        "tax_year": TARGET.tax_year,
        "summary": summary().model_dump(mode="json", by_alias=True, exclude_none=True),
    }
    return {**args, **changes}


def decision(output: Any) -> str:
    return str(output["hookSpecificOutput"]["permissionDecision"])


async def test_prepare_allowed_only_with_the_computed_figures() -> None:
    gate = ApprovalGate(TARGET, summary(), [], ask=lambda q: "8901")
    changed = prepare_args()
    changed["summary"]["periodExpenses"]["adminCosts"] = 5000.0

    assert decision(await gate(pre(PREPARE, prepare_args()), "t1", {"signal": None})) == "allow"
    assert decision(await gate(pre(PREPARE, changed), "t2", {"signal": None})) == "deny"
    assert (
        decision(await gate(pre(PREPARE, prepare_args(summary={})), "t3", {"signal": None}))
        == "deny"
    )


async def test_prepare_denied_for_a_different_business() -> None:
    gate = ApprovalGate(TARGET, summary(), [], ask=lambda q: "8901")
    args = prepare_args(business_id="XAIS99999999999")
    assert decision(await gate(pre(PREPARE, args), "t", {"signal": None})) == "deny"


@pytest.mark.parametrize(
    ("answer", "expected"),
    [("8901", "allow"), (" 8901\n", "allow"), ("yes", "deny"), ("", "deny"), ("1234", "deny")],
)
async def test_submit_needs_the_business_ids_last_4_characters(answer: str, expected: str) -> None:
    # A plain "yes" (typed ahead, or meant for another window) must not approve.
    asked: list[str] = []

    def ask(question: str) -> str:
        asked.append(question)
        return answer

    gate = ApprovalGate(TARGET, summary(), [], ask)
    out = await gate(pre(SUBMIT, {"approval_token": "x"}), "t", {"signal": None})

    assert decision(out) == expected
    assert gate.approved is (expected == "allow")
    assert gate.answer == answer
    assert "type 8901" in asked[0]
    assert "£    1,000.00" in asked[0] and "Not tax advice" in asked[0]


async def test_a_yes_after_the_hook_timed_out_is_not_an_approval() -> None:
    # The SDK blocks the call once the hook times out, so a late yes approves nothing.
    times = iter([0.0, float(APPROVAL_TIMEOUT_S)])
    gate = ApprovalGate(TARGET, summary(), [], ask=lambda q: "8901", clock=lambda: next(times))
    out = await gate(pre(SUBMIT, {"approval_token": "x"}), "t", {"signal": None})

    assert decision(out) == "deny"
    assert gate.approved is False


async def test_the_gate_hook_waits_as_long_as_the_approval_token_lasts(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    seen: list[Any] = []

    async def fake_query(*, prompt: str, options: Any) -> Any:
        seen.append(options)
        return
        yield

    monkeypatch.setattr("quarterly_agent.run.query", fake_query)
    await submit_with_agent(TARGET, summary(), [], ask=lambda q: "8901")

    gate_matcher = seen[0].hooks["PreToolUse"][0]
    assert gate_matcher.timeout == APPROVAL_TIMEOUT_S == DEFAULT_TTL.total_seconds()
    assert gate_matcher.on_failure == "block"


def test_terminal_ask_returns_exactly_what_was_typed(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    # stdin is not a terminal here, so clearing typed-ahead input is skipped safely.
    monkeypatch.setattr("builtins.input", lambda prompt: " 8901 ")
    assert ask_in_terminal("Submit?") == " 8901 "
    assert "Submit?" in capsys.readouterr().out


async def test_other_tools_are_denied_and_read_back_allowed() -> None:
    gate = ApprovalGate(TARGET, summary(), [], ask=lambda q: "8901")
    assert decision(await gate(pre("Bash", {}), "t", {"signal": None})) == "deny"
    assert decision(await gate(pre(READ_BACK, {}), "t", {"signal": None})) == "allow"


def test_description_lists_review_lines() -> None:
    txns = load_transactions("plumber", 1)[:2]
    review = to_labels(txns, {})
    text = describe(summary(), review)
    assert "NOT included: 2 line(s)" in text
    assert txns[0].description[:20] in text


# --- result handling -----------------------------------------------------------


@pytest.mark.parametrize(
    "wrapped",
    [
        {"status": "verified", "taxYear": "2026-27"},
        [{"type": "text", "text": json.dumps({"status": "verified", "taxYear": "2026-27"})}],
        {"structuredContent": {"status": "verified", "taxYear": "2026-27"}, "content": []},
    ],
)
def test_status_found_in_any_wrapper(wrapped: Any) -> None:
    result = _status_from(wrapped)
    assert result is not None and result["status"] == "verified"


def test_verdict_only_claims_submitted_when_verified() -> None:
    assert verdict(False, None).startswith("NOT SUBMITTED")
    assert verdict(True, None).startswith("UNKNOWN")
    assert verdict(True, {"status": "verified"}).startswith("SUBMITTED")
    assert verdict(True, {"status": "mismatch", "message": "m"}).startswith("NOT CONFIRMED")


async def test_open_quarter_stops_before_any_model_call(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    async def no_model(*_: Any) -> Any:
        raise AssertionError("the model must not be called for an open quarter")

    monkeypatch.setattr("quarterly_agent.run.claude_structured", no_model)
    args = argparse.Namespace(
        persona="plumber", quarter=4, nino="x", business_id="y", allow_open_period=False
    )
    code = await run(args, ask=lambda _: "8901", today=lambda: date(2027, 4, 5))
    assert code == 2
    assert "2027-04-05, which has not passed yet" in capsys.readouterr().out
