"""Records in the dataset: a bank transaction plus its ground-truth label.

Field meanings are defined in bench/LABELLING.md section 1. The validators here
enforce the structural rules, so an inconsistent label cannot be constructed:
- income must have an income category; expenses an expense category and an
  allowable flag; excluded items have neither;
- categories that cash basis never uses (depreciation, irrecoverable debts) are refused;
- business entertainment is always disallowable (R-ENT-1).
"""

from __future__ import annotations

from datetime import date
from decimal import Decimal
from enum import StrEnum

from pydantic import BaseModel, ConfigDict, Field, model_validator

from soletraderbench.rules import RULES


class Kind(StrEnum):
    INCOME = "income"
    EXPENSE = "expense"
    EXCLUDED = "excluded"


class IncomeCategory(StrEnum):
    TURNOVER = "turnover"
    OTHER = "other"


class ExpenseCategory(StrEnum):
    """The 15 periodExpenses fields of the Self Employment Business API 5.0."""

    COST_OF_GOODS = "costOfGoods"
    PAYMENTS_TO_SUBCONTRACTORS = "paymentsToSubcontractors"
    WAGES_AND_STAFF_COSTS = "wagesAndStaffCosts"
    CAR_VAN_TRAVEL_EXPENSES = "carVanTravelExpenses"
    PREMISES_RUNNING_COSTS = "premisesRunningCosts"
    MAINTENANCE_COSTS = "maintenanceCosts"
    ADMIN_COSTS = "adminCosts"
    BUSINESS_ENTERTAINMENT_COSTS = "businessEntertainmentCosts"
    ADVERTISING_COSTS = "advertisingCosts"
    INTEREST_ON_BANK_OTHER_LOANS = "interestOnBankOtherLoans"
    FINANCE_CHARGES = "financeCharges"
    IRRECOVERABLE_DEBTS = "irrecoverableDebts"
    PROFESSIONAL_FEES = "professionalFees"
    DEPRECIATION = "depreciation"
    OTHER_EXPENSES = "otherExpenses"


# Traditional-accounting-only categories; never used under cash basis (LABELLING.md section 3).
UNUSED_UNDER_CASH_BASIS = frozenset(
    {ExpenseCategory.IRRECOVERABLE_DEBTS, ExpenseCategory.DEPRECIATION}
)


class Label(BaseModel):
    model_config = ConfigDict(frozen=True)

    kind: Kind
    category: IncomeCategory | ExpenseCategory | None = None
    allowable: bool | None = None
    needs_review: bool = False
    rule: str
    rationale: str = Field(min_length=5, max_length=200)
    tags: tuple[str, ...] = ()

    @model_validator(mode="after")
    def _consistent(self) -> Label:
        if self.rule not in RULES:
            raise ValueError(f"unknown rule {self.rule!r}; add it to LABELLING.md and rules.py")
        match self.kind:
            case Kind.INCOME:
                if not isinstance(self.category, IncomeCategory) or self.allowable is not None:
                    raise ValueError("income needs an income category and no allowable flag")
            case Kind.EXPENSE:
                if not isinstance(self.category, ExpenseCategory) or self.allowable is None:
                    raise ValueError("expense needs an expense category and an allowable flag")
                if self.category in UNUSED_UNDER_CASH_BASIS:
                    raise ValueError(f"{self.category} is not used under cash basis")
                if self.category is ExpenseCategory.BUSINESS_ENTERTAINMENT_COSTS and self.allowable:
                    raise ValueError("business entertainment is always disallowable (R-ENT-1)")
            case Kind.EXCLUDED:
                if self.category is not None or self.allowable is not None:
                    raise ValueError("excluded items have no category or allowable flag")
        return self


class Transaction(BaseModel):
    """One bank-statement line, as the agent sees it."""

    model_config = ConfigDict(frozen=True)

    id: str
    persona: str
    date: date
    description: str
    # Signed as on a bank statement: money in is positive, money out negative.
    amount: Decimal = Field(decimal_places=2)
    bank_ref: str


class LabelledTransaction(BaseModel):
    """A transaction with its hidden ground truth. Only ``transaction`` goes to the agent."""

    model_config = ConfigDict(frozen=True)

    transaction: Transaction
    label: Label
