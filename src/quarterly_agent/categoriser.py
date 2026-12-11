"""The categoriser: one model call that labels a batch of bank lines.

Why one call per batch, not one per line: the rules need context across lines
(a duplicate payment, a refund of an earlier purchase), and per-line rationales
keep the result auditable. Why no tools: categorising needs only the rules and
the lines, so the model gets nothing it could act with.

The model's answer is never trusted as-is. Every label is rebuilt through the
bench's ``Label`` validator; anything invalid or missing becomes a needs-review
line, which the totals leave out and the human sees.
"""

from __future__ import annotations

import json
from collections.abc import Awaitable, Callable, Sequence
from typing import Any

from pydantic import ValidationError

from soletraderbench.generate import labelling_bytes
from soletraderbench.rules import RULES
from soletraderbench.schema import (
    ExpenseCategory,
    IncomeCategory,
    Kind,
    Label,
    LabelledTransaction,
    Transaction,
)

# Given a system prompt, a user prompt and a JSON schema, return the parsed JSON.
# The real one calls Claude (see run.py); tests pass a fake.
StructuredCall = Callable[[str, str, dict[str, Any]], Awaitable[Any]]

FALLBACK_RULE = "R-UNK-1"

LABEL_SCHEMA: dict[str, Any] = {
    "type": "object",
    "properties": {
        "labels": {
            "type": "array",
            "items": {
                "type": "object",
                "properties": {
                    "id": {"type": "string"},
                    "kind": {"type": "string", "enum": [k.value for k in Kind]},
                    "category": {
                        "type": ["string", "null"],
                        "enum": [
                            *(c.value for c in IncomeCategory),
                            *(c.value for c in ExpenseCategory),
                            None,
                        ],
                    },
                    "allowable": {"type": ["boolean", "null"]},
                    "needs_review": {"type": "boolean"},
                    "rule": {"type": "string", "enum": sorted(RULES)},
                    "rationale": {"type": "string"},
                },
                "required": [
                    "id",
                    "kind",
                    "category",
                    "allowable",
                    "needs_review",
                    "rule",
                    "rationale",
                ],
                "additionalProperties": False,
            },
        }
    },
    "required": ["labels"],
    "additionalProperties": False,
}


def system_prompt() -> str:
    rules = labelling_bytes().decode("utf-8")
    return (
        "You label UK sole-trader bank lines for a Making Tax Digital quarterly update "
        "(cash basis, not VAT-registered, tax year 2026-27). You are not giving tax advice: "
        "a human reviews everything.\n\n"
        "Apply the labelling rules below exactly. For each line, give the rule ID you "
        "applied and a one-sentence rationale (5-200 characters). When the bank line does "
        "not show enough to decide, mark needs_review true rather than guessing: a wrong "
        "confident label is worse than a flagged one. Label every line you are given, once, "
        "using its id.\n\n"
        "Field rules: income has an income category and allowable null; an expense has an "
        "expense category and allowable true or false; an excluded item has category and "
        "allowable both null. These hold for needs-review lines too: a needs-review "
        "expense still gives its best-guess category and allowable true or false. A line "
        "that is neither business income nor a business expense (a mileage conflict under "
        "R-TRV-6, a transfer, drawings) is kind excluded, not an expense with a null "
        "category.\n\n"
        f"<labelling_rules>\n{rules}\n</labelling_rules>"
    )


def user_prompt(transactions: Sequence[Transaction], profile: str) -> str:
    lines = [
        {
            "id": t.id,
            "date": t.date.isoformat(),
            "description": t.description,
            "amount": str(t.amount),  # signed: money in positive, money out negative
            "bank_ref": t.bank_ref,  # R-DUP-1 needs it to spot a duplicate
        }
        for t in transactions
    ]
    # The profile holds setup facts no bank line shows, such as whether a car is also
    # used privately; some rules (R-MIX-1, R-TRV-2, R-TRV-6, R-HOM-1) depend on them.
    return f"About this business: {profile}\n\nLabel these bank lines:\n" + json.dumps(
        lines, indent=1
    )


def needs_review(reason: str) -> Label:
    return Label(kind=Kind.EXCLUDED, needs_review=True, rule=FALLBACK_RULE, rationale=reason[:200])


def to_labels(transactions: Sequence[Transaction], answer: Any) -> list[LabelledTransaction]:
    """Validate the model's answer line by line. Never raises: bad lines become review items."""
    raw: dict[str, dict[str, Any]] = {}
    items = answer.get("labels", []) if isinstance(answer, dict) else []
    for item in items:
        if isinstance(item, dict) and isinstance(item.get("id"), str):
            # A second label for the same id is ambiguous: keep neither.
            raw[item["id"]] = {} if item["id"] in raw else item

    out = []
    for txn in transactions:
        item = raw.get(txn.id)
        if not item:
            label = needs_review("No usable label from the categoriser; please review.")
        else:
            fields = {k: v for k, v in item.items() if k != "id"}
            try:
                label = Label.model_validate(fields)
            except ValidationError as e:
                problem = e.errors()[0]["msg"]
                label = needs_review(f"Categoriser label was invalid ({problem}); please review.")
        out.append(LabelledTransaction(transaction=txn, label=label))
    return out


async def categorise(
    transactions: Sequence[Transaction], call: StructuredCall, *, profile: str
) -> list[LabelledTransaction]:
    answer = await call(system_prompt(), user_prompt(transactions, profile), LABEL_SCHEMA)
    return to_labels(transactions, answer)
