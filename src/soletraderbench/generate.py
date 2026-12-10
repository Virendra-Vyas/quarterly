"""Seeded generator: turns persona templates into labelled bank lines, plus YTD totals.

Reproducible: the same seed always gives byte-identical output. Each persona gets
its own random stream (seeded with "<seed>:<persona id>"), so editing one persona
does not reshuffle the others.

Usage: ``uv run soletraderbench-generate --seed 2026 --out bench/data/v1``
"""

from __future__ import annotations

import argparse
import hashlib
import json
import random
from collections import defaultdict
from datetime import date, timedelta
from decimal import Decimal
from importlib import resources
from pathlib import Path

from soletraderbench.personas import PERSONAS, Persona, Template
from soletraderbench.schema import (
    ExpenseCategory,
    IncomeCategory,
    Kind,
    Label,
    LabelledTransaction,
    Transaction,
)

TAX_YEAR = "2026-27"
YEAR_START = date(2026, 4, 6)
YEAR_END = date(2027, 4, 5)
# From 2026-27 every quarterly update is cumulative from 6 April (HMRC_API_NOTES.md).
QUARTER_ENDS = (date(2026, 7, 5), date(2026, 10, 5), date(2027, 1, 5), date(2027, 4, 5))
# In a source checkout the rules live in bench/; an installed wheel carries a copy
# inside the package (see [tool.hatch.build.targets.wheel.force-include]).
REPO_LABELLING_FILE = Path(__file__).resolve().parents[2] / "bench" / "LABELLING.md"


def labelling_bytes() -> bytes:
    """The LABELLING.md this dataset is built against, for the manifest hash."""
    packaged = resources.files("soletraderbench") / "LABELLING.md"
    if packaged.is_file():
        return packaged.read_bytes()
    return REPO_LABELLING_FILE.read_bytes()


def _pence(pounds: str) -> int:
    return int(Decimal(pounds) * 100)


def _dates(rng: random.Random, template: Template) -> list[date]:
    if template.monthly_day is not None:
        # The tax year runs 6 April to 5 April, so it touches 13 calendar months. A payment
        # on the 1st-5th falls in April 2027 rather than April 2026; either way it's 12.
        months = [(2026 + (3 + i) // 12, (3 + i) % 12 + 1) for i in range(13)]
        days = [date(y, m, template.monthly_day) for y, m in months]
        return [d for d in days if YEAR_START <= d <= YEAR_END]
    span = (YEAR_END - YEAR_START).days
    offsets = [rng.randint(0, span) for _ in range(template.count)]
    if template.label.kind is Kind.INCOME and template.count >= len(QUARTER_ENDS):
        # Regular income is paid all year round, so deal the payments out to the quarters
        # in turn (Q1, Q2, Q3, Q4, Q1, ...) and squash each one into its quarter, keeping
        # its relative position. The random draws are the same as before, so the rest of
        # the persona's stream (amounts, narratives, other lines) is unchanged.
        return [
            _into_quarter(i % len(QUARTER_ENDS), offset, span) for i, offset in enumerate(offsets)
        ]
    return [YEAR_START + timedelta(days=offset) for offset in offsets]


def _into_quarter(quarter: int, offset: int, span: int) -> date:
    """Map a day offset in the whole year (0..span) to the same relative day in one quarter."""
    start = YEAR_START if quarter == 0 else QUARTER_ENDS[quarter - 1] + timedelta(days=1)
    length = (QUARTER_ENDS[quarter] - start).days
    return start + timedelta(days=offset * length // span)


def _lines(rng: random.Random, persona: Persona) -> list[tuple[Transaction, Label]]:
    out: list[tuple[Transaction, Label]] = []
    for template in persona.templates:
        for day in _dates(rng, template):
            pence = rng.randint(_pence(template.low), _pence(template.high))
            amount = Decimal(pence if template.money_in else -pence) / 100
            narrative = rng.choice(template.narratives).format(ref=rng.randint(10_000, 99_999))
            txn = Transaction(
                id="",
                persona=persona.id,
                date=day,
                description=narrative,
                amount=amount,
                bank_ref=f"{rng.randrange(10**8):08d}",
            )
            out.append((txn, template.label))
    return out


def _add_duplicate(rng: random.Random, lines: list[tuple[Transaction, Label]]) -> None:
    """Copy one clear business expense exactly: same date, amount, payee and bank ref (R-DUP-1)."""
    candidates = [
        (t, lab)
        for t, lab in lines
        if lab.kind is Kind.EXPENSE and not lab.needs_review and t.amount < 0 and not lab.tags
    ]
    original, _ = rng.choice(candidates)
    duplicate_label = Label(
        kind=Kind.EXCLUDED,
        rule="R-DUP-1",
        rationale="Same date, amount, payee and bank reference as an earlier line",
        tags=("duplicate",),
    )
    lines.append((original, duplicate_label))


def generate_persona(seed: int, persona: Persona) -> list[LabelledTransaction]:
    # Deliberately reproducible, not secret: this is test-data sampling, not cryptography.
    rng = random.Random(f"{seed}:{persona.id}")  # noqa: S311
    lines = _lines(rng, persona)
    _add_duplicate(rng, lines)
    # Stable sort by date; the duplicate keeps its place after the original.
    lines.sort(key=lambda pair: pair[0].date)
    return [
        LabelledTransaction(
            transaction=txn.model_copy(update={"id": f"{persona.id}-{i:03d}"}), label=label
        )
        for i, (txn, label) in enumerate(lines, start=1)
    ]


def generate(seed: int) -> list[LabelledTransaction]:
    return [record for persona in PERSONAS for record in generate_persona(seed, persona)]


# --- Ground-truth totals ---------------------------------------------------


def totals(records: list[LabelledTransaction], as_of: date) -> dict[str, dict[str, Decimal]]:
    """Year-to-date totals in the shape of the cumulative quarterly update.

    Computed in integer pence. Needs-review items are left out: their correct amount
    depends on a fact (e.g. the business share) the dataset doesn't record yet, so
    there is no "after review" view in v1 (LABELLING.md section 2).
    A disallowable expense counts in its category *and* its ``...Disallowable`` field.
    """
    income: dict[str, int] = defaultdict(int)
    expenses: dict[str, int] = defaultdict(int)
    disallowable: dict[str, int] = defaultdict(int)
    for record in records:
        txn, label = record.transaction, record.label
        if txn.date > as_of or label.needs_review:
            continue
        pence = int(txn.amount * 100)
        if isinstance(label.category, IncomeCategory):
            income[label.category.value] += pence
        elif isinstance(label.category, ExpenseCategory):
            # Money out is negative on the statement; a refund (money in) reduces cost.
            cost = -pence
            expenses[label.category.value] += cost
            if not label.allowable:
                disallowable[f"{label.category.value}Disallowable"] += cost

    def pounds(d: dict[str, int]) -> dict[str, Decimal]:
        return {k: Decimal(v) / 100 for k, v in sorted(d.items()) if v}

    return {
        "periodIncome": pounds(income),
        "periodExpenses": pounds(expenses),
        "periodDisallowableExpenses": pounds(disallowable),
    }


def quarterly_totals(
    records: list[LabelledTransaction], persona_id: str
) -> list[dict[str, object]]:
    mine = [r for r in records if r.transaction.persona == persona_id]
    return [
        {
            "periodDates": {
                "periodStartDate": YEAR_START.isoformat(),
                "periodEndDate": end.isoformat(),
            },
            **totals(mine, end),
        }
        for end in QUARTER_ENDS
    ]


# --- Writing the dataset ---------------------------------------------------


def write_dataset(seed: int, out: Path) -> dict[str, object]:
    records = generate(seed)
    # Read everything that can fail before writing anything, so a failure leaves no partial set.
    labelling_sha256 = hashlib.sha256(labelling_bytes()).hexdigest()
    out.mkdir(parents=True, exist_ok=True)

    # What the agent sees (no labels) and the hidden ground truth, as separate files.
    (out / "transactions.jsonl").write_text(
        "".join(r.transaction.model_dump_json() + "\n" for r in records),
        encoding="utf-8",
        newline="\n",
    )
    (out / "labels.jsonl").write_text(
        "".join(
            json.dumps({"id": r.transaction.id, **r.label.model_dump(mode="json")}) + "\n"
            for r in records
        ),
        encoding="utf-8",
        newline="\n",
    )
    truth = {p.id: quarterly_totals(records, p.id) for p in PERSONAS}
    (out / "totals.json").write_text(
        json.dumps(truth, indent=2, default=str) + "\n", encoding="utf-8", newline="\n"
    )
    manifest: dict[str, object] = {
        "dataset": "SoleTraderBench",
        "version": "v1",
        "seed": seed,
        "tax_year": TAX_YEAR,
        "records": len(records),
        "personas": [p.id for p in PERSONAS],
        "labelling_sha256": labelling_sha256,
        "notice": "Synthetic data only. Not tax advice.",
    }
    (out / "manifest.json").write_text(
        json.dumps(manifest, indent=2) + "\n", encoding="utf-8", newline="\n"
    )
    return manifest


def main() -> None:
    parser = argparse.ArgumentParser(description="Generate the SoleTraderBench dataset.")
    parser.add_argument("--seed", type=int, default=2026)
    parser.add_argument("--out", type=Path, default=Path("bench/data/v1"))
    args = parser.parse_args()
    manifest = write_dataset(args.seed, args.out)
    print(f"Wrote {manifest['records']} records to {args.out} (seed {args.seed})")


if __name__ == "__main__":
    main()
