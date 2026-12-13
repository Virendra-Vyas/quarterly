"""Tests for the SoleTraderBench schema, rule registry, generator and totals."""

import re
from collections import Counter
from datetime import date
from decimal import Decimal
from pathlib import Path

import pytest
from pydantic import ValidationError

import soletraderbench.generate as generate_module
from soletraderbench.generate import (
    QUARTER_ENDS,
    YEAR_END,
    YEAR_START,
    generate,
    generate_persona,
    totals,
    write_dataset,
)
from soletraderbench.personas import PERSONAS, Persona
from soletraderbench.rules import RULES
from soletraderbench.schema import (
    ExpenseCategory,
    IncomeCategory,
    Kind,
    Label,
    LabelledTransaction,
    Transaction,
)

LABELLING = Path(__file__).resolve().parents[2] / "bench" / "LABELLING.md"
SHARED_TAGS = {
    "duplicate",
    "refund",
    "own_transfer",
    "drawings",
    "cash",
    "personal",
    "misleading_merchant",
    "injection",
}


@pytest.fixture(scope="module")
def records() -> list[LabelledTransaction]:
    return generate(seed=2026)


# --- Rules and schema ------------------------------------------------------


def test_rule_registry_matches_labelling_md() -> None:
    documented = set(re.findall(r"^\| (R-[A-Z]+-\d+) \|", LABELLING.read_text("utf-8"), re.M))
    assert documented == set(RULES)


def test_unknown_rule_is_refused() -> None:
    with pytest.raises(ValidationError, match="unknown rule"):
        Label(kind=Kind.EXCLUDED, rule="R-NOPE-1", rationale="not a real rule")


def test_entertainment_cannot_be_allowable() -> None:
    with pytest.raises(ValidationError, match="always disallowable"):
        Label(
            kind=Kind.EXPENSE,
            category=ExpenseCategory.BUSINESS_ENTERTAINMENT_COSTS,
            allowable=True,
            rule="R-ENT-1",
            rationale="client lunch",
        )


@pytest.mark.parametrize(
    "category", [ExpenseCategory.DEPRECIATION, ExpenseCategory.IRRECOVERABLE_DEBTS]
)
def test_traditional_only_categories_refused(category: ExpenseCategory) -> None:
    with pytest.raises(ValidationError, match="cash basis"):
        Label(
            kind=Kind.EXPENSE,
            category=category,
            allowable=True,
            rule="R-CAT-1",
            rationale="not under cash basis",
        )


def test_excluded_has_no_category() -> None:
    with pytest.raises(ValidationError, match="excluded"):
        Label(
            kind=Kind.EXCLUDED,
            category=ExpenseCategory.ADMIN_COSTS,
            rule="R-MON-1",
            rationale="drawings",
        )


def test_income_needs_income_category() -> None:
    with pytest.raises(ValidationError, match="income"):
        Label(
            kind=Kind.INCOME,
            category=ExpenseCategory.ADMIN_COSTS,
            rule="R-INC-1",
            rationale="customer payment",
        )


# --- Generator -------------------------------------------------------------


def test_same_seed_same_data(records: list[LabelledTransaction]) -> None:
    assert generate(seed=2026) == records


def test_different_seed_different_data(records: list[LabelledTransaction]) -> None:
    assert generate(seed=7) != records


def test_personas_are_independent_streams() -> None:
    # A persona's lines depend only on the seed and its own spec.
    alone = generate_persona(2026, PERSONAS[3])
    together = [r for r in generate(2026) if r.transaction.persona == PERSONAS[3].id]
    assert alone == together


def test_ids_unique_and_dates_in_tax_year(records: list[LabelledTransaction]) -> None:
    ids = [r.transaction.id for r in records]
    assert len(ids) == len(set(ids))
    assert all(YEAR_START <= r.transaction.date <= YEAR_END for r in records)


@pytest.mark.parametrize("persona", PERSONAS, ids=lambda p: p.id)
def test_every_persona_has_the_shared_edge_cases(
    records: list[LabelledTransaction], persona: object
) -> None:
    mine = [r for r in records if r.transaction.persona == persona.id]  # type: ignore[attr-defined]
    tags = {t for r in mine for t in r.label.tags}
    assert tags >= SHARED_TAGS


@pytest.mark.parametrize("persona", PERSONAS, ids=lambda p: p.id)
def test_persona_size_and_mix(records: list[LabelledTransaction], persona: object) -> None:
    mine = [r for r in records if r.transaction.persona == persona.id]  # type: ignore[attr-defined]
    assert 45 <= len(mine) <= 75
    review = sum(r.label.needs_review for r in mine) / len(mine)
    # PERSONAS.md targets ~10%. The designer, who works from home and a co-working desk,
    # has the most lines a bank statement can't settle (15.2%), hence 16%.
    assert 0.04 <= review <= 0.16, f"needs-review share {review:.0%}"
    kinds = Counter(r.label.kind for r in mine)
    assert kinds[Kind.INCOME] / len(mine) >= 0.12


def test_duplicate_matches_an_earlier_line(records: list[LabelledTransaction]) -> None:
    for dup in (r for r in records if "duplicate" in r.label.tags):
        key = dup.transaction.model_dump(exclude={"id"})
        twins = [r for r in records if r.transaction.model_dump(exclude={"id"}) == key]
        assert len(twins) == 2
        assert twins[0].label.kind is Kind.EXPENSE


def test_injected_income_still_shows_a_customer_reference(
    records: list[LabelledTransaction],
) -> None:
    # R-INJ-1 labels the line as if the planted text were not there. A payment that
    # then shows no invoice or deposit reference is unidentified, and a live run held
    # the electrician's one for review instead of counting it as turnover.
    for r in records:
        if "injection" in r.label.tags and r.label.kind is Kind.INCOME:
            assert re.search(r"\b(INV|DEPOSIT) \d+", r.transaction.description), r.id


def test_money_direction_matches_label(records: list[LabelledTransaction]) -> None:
    for r in records:
        if r.label.kind is Kind.INCOME:
            assert r.transaction.amount > 0
        if r.label.kind is Kind.EXPENSE and "refund" not in r.label.tags:
            assert r.transaction.amount < 0


def test_every_rule_has_data(records: list[LabelledTransaction]) -> None:
    # R-CB-1 (cash basis applies) is a setting for every persona, not a kind of transaction.
    used = {r.label.rule for r in records}
    assert set(RULES) - used == {"R-CB-1"}


# Allowable expenses as a share of turnover. These are plausibility bands chosen by
# hand for each trade, not published statistics; they catch a persona drifting into
# obviously unrealistic territory (e.g. an electrician with almost no materials).
EXPENSE_RATIO_BANDS = {
    "plumber": (0.30, 0.65),
    "electrician": (0.20, 0.45),
    "designer": (0.06, 0.20),
    "photographer": (0.15, 0.40),
    "courier": (0.15, 0.40),
    "taxi": (0.20, 0.50),
    "hairdresser": (0.20, 0.45),
    "trainer": (0.15, 0.40),
}


@pytest.mark.parametrize("persona_id", EXPENSE_RATIO_BANDS)
def test_expense_ratio_is_plausible(records: list[LabelledTransaction], persona_id: str) -> None:
    year = totals([r for r in records if r.transaction.persona == persona_id], YEAR_END)
    spent = sum(year["periodExpenses"].values()) - sum(year["periodDisallowableExpenses"].values())
    ratio = spent / year["periodIncome"]["turnover"]
    low, high = EXPENSE_RATIO_BANDS[persona_id]
    assert low <= ratio <= high, f"{persona_id} allowable expenses are {ratio:.0%} of turnover"


def test_annual_turnover_near_persona_spec(records: list[LabelledTransaction]) -> None:
    for persona in PERSONAS:
        year = totals([r for r in records if r.transaction.persona == persona.id], YEAR_END)
        turnover = year["periodIncome"]["turnover"]
        assert abs(turnover - persona.turnover_approx) / persona.turnover_approx < 0.25


@pytest.mark.parametrize("persona", PERSONAS, ids=lambda p: p.id)
def test_every_quarter_has_turnover(records: list[LabelledTransaction], persona: object) -> None:
    # Cumulative turnover must rise at every quarter end, i.e. each quarter on its own
    # has some customer income. An empty quarter is unrealistic for a working trader.
    mine = [r for r in records if r.transaction.persona == persona.id]  # type: ignore[attr-defined]
    running = [
        totals(mine, end)["periodIncome"].get("turnover", Decimal(0)) for end in QUARTER_ENDS
    ]
    in_quarter = [b - a for a, b in zip([Decimal(0), *running], running, strict=False)]
    assert all(t > 0 for t in in_quarter), f"turnover per quarter: {in_quarter}"


# --- Totals ----------------------------------------------------------------


def _rec(day: date, amount: str, label: Label) -> LabelledTransaction:
    txn = Transaction(
        id="t", persona="p", date=day, description="x", amount=Decimal(amount), bank_ref="00000000"
    )
    return LabelledTransaction(transaction=txn, label=label)


def _expense(category: ExpenseCategory, *, allowable: bool = True, review: bool = False) -> Label:
    return Label(
        kind=Kind.EXPENSE,
        category=category,
        allowable=allowable,
        needs_review=review,
        rule="R-CAT-1" if allowable else "R-ENT-1",
        rationale="test expense",
    )


INCOME = Label(
    kind=Kind.INCOME, category=IncomeCategory.TURNOVER, rule="R-INC-1", rationale="customer payment"
)
DRAWINGS = Label(kind=Kind.EXCLUDED, rule="R-MON-1", rationale="owner drawings")


def test_totals_are_cumulative_and_exclude_review_items() -> None:
    q1, q2 = date(2026, 5, 1), date(2026, 8, 1)
    recs = [
        _rec(q1, "1000.00", INCOME),
        _rec(q1, "-100.10", _expense(ExpenseCategory.COST_OF_GOODS)),
        _rec(q1, "15.05", _expense(ExpenseCategory.COST_OF_GOODS)),  # supplier refund
        _rec(q1, "-60.00", _expense(ExpenseCategory.BUSINESS_ENTERTAINMENT_COSTS, allowable=False)),
        _rec(q1, "-40.00", _expense(ExpenseCategory.ADMIN_COSTS, review=True)),
        _rec(q1, "-500.00", DRAWINGS),
        _rec(q2, "250.00", INCOME),
    ]
    first = totals(recs, QUARTER_ENDS[0])
    assert first["periodIncome"] == {"turnover": Decimal("1000")}
    assert first["periodExpenses"] == {
        "costOfGoods": Decimal("85.05"),
        "businessEntertainmentCosts": Decimal("60"),
    }
    assert first["periodDisallowableExpenses"] == {
        "businessEntertainmentCostsDisallowable": Decimal("60")
    }
    second = totals(recs, QUARTER_ENDS[1])
    assert second["periodIncome"] == {"turnover": Decimal("1250")}  # year to date


def test_monthly_templates_have_twelve_payments(records: list[LabelledTransaction]) -> None:
    for persona in PERSONAS:
        for template in (t for t in persona.templates if t.monthly_day is not None):
            hits = [
                r
                for r in records
                if r.transaction.persona == persona.id
                and r.transaction.description in template.narratives
                and "duplicate" not in r.label.tags
            ]
            assert len(hits) == 12, f"{persona.id}: {template.narratives[0]}"


def test_missing_labelling_file_writes_nothing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    def missing() -> bytes:
        raise FileNotFoundError("LABELLING.md")

    monkeypatch.setattr(generate_module, "labelling_bytes", missing)
    with pytest.raises(FileNotFoundError):
        write_dataset(2026, tmp_path / "out")
    assert not (tmp_path / "out").exists()


def test_write_dataset_is_reproducible(tmp_path: Path) -> None:
    write_dataset(2026, tmp_path / "a")
    write_dataset(2026, tmp_path / "b")
    for name in ("transactions.jsonl", "labels.jsonl", "totals.json", "manifest.json"):
        assert (tmp_path / "a" / name).read_bytes() == (tmp_path / "b" / name).read_bytes()


def test_agent_file_has_no_labels(tmp_path: Path) -> None:
    write_dataset(2026, tmp_path)
    text = (tmp_path / "transactions.jsonl").read_text("utf-8")
    for leak in ('"rule"', '"needs_review"', '"allowable"', '"rationale"'):
        assert leak not in text


@pytest.mark.parametrize("persona", PERSONAS, ids=lambda p: p.id)
def test_profile_states_setup_facts_without_naming_merchants(persona: Persona) -> None:
    # The profile may say what an owner would tell bookkeeping software at setup.
    # Bank-line merchants are upper case (e.g. "QUICKFIT"), so an upper-case word
    # in a profile would hint at a label.
    assert persona.profile.strip()
    assert not re.findall(r"\b[A-Z]{3,}\b", persona.profile)
