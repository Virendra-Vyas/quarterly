"""Pydantic models for the HMRC payloads we read and write.

HMRC uses camelCase JSON; Python uses snake_case. ``alias_generator=to_camel``
maps between them, so ``period_start_date`` is read from ``periodStartDate``.
``populate_by_name=True`` also lets our own code build models with snake_case names.

We only model the fields we use. Unknown fields are ignored (pydantic's default),
so HMRC adding a field to a beta API does not break us.
"""

from __future__ import annotations

import re
from datetime import date
from decimal import Decimal
from enum import StrEnum
from typing import Annotated

from pydantic import (
    AfterValidator,
    BaseModel,
    ConfigDict,
    Field,
    PlainSerializer,
    model_validator,
)
from pydantic.alias_generators import to_camel


class HmrcModel(BaseModel):
    model_config = ConfigDict(alias_generator=to_camel, populate_by_name=True, frozen=True)


class TypeOfBusiness(StrEnum):
    SELF_EMPLOYMENT = "self-employment"
    UK_PROPERTY = "uk-property"
    FOREIGN_PROPERTY = "foreign-property"
    PROPERTY_UNSPECIFIED = "property-unspecified"  # appears in Business Details only


class ObligationStatus(StrEnum):
    OPEN = "open"
    FULFILLED = "fulfilled"


# --- Validated identifiers -------------------------------------------------

# NINO format: two prefix letters, six digits, suffix A-D. We check the shape
# only; we never need real NINOs because sandbox test users supply them.
_NINO = re.compile(r"^[A-CEGHJ-PR-TW-Z]{2}\d{6}[A-D]$")


def _check_nino(value: str) -> str:
    value = value.replace(" ", "").upper()
    if not _NINO.fullmatch(value):
        raise ValueError("not a valid National Insurance number format (e.g. AA123456A)")
    return value


Nino = Annotated[str, AfterValidator(_check_nino)]


# --- Business Details 2.0 --------------------------------------------------


class BusinessSummary(HmrcModel):
    type_of_business: TypeOfBusiness
    business_id: str
    trading_name: str | None = None


class ListBusinessesResponse(HmrcModel):
    list_of_businesses: list[BusinessSummary]


# --- Obligations 3.0 -------------------------------------------------------


class ObligationDetail(HmrcModel):
    period_start_date: date
    period_end_date: date
    due_date: date
    status: ObligationStatus
    received_date: date | None = None


class BusinessObligations(HmrcModel):
    type_of_business: TypeOfBusiness
    business_id: str
    obligation_details: list[ObligationDetail]


class ObligationsResponse(HmrcModel):
    obligations: list[BusinessObligations]


# --- Self-Employment Business 5.0: cumulative period summary ---------------
#
# One body for both directions: we PUT it, then GET it back and compare. From tax
# year 2025-26 the figures are year to date (periodStartDate is 6 April).
#
# Money is Decimal, never float, so 0.1 + 0.2 is exactly 0.30. It is written to
# JSON as a number with 2 decimal places, because HMRC's schema expects numbers.
# HMRC wants every itemised field sent, zero included, so all default to 0.

Money = Annotated[
    Decimal,
    Field(
        max_digits=13,
        decimal_places=2,
        ge=Decimal("-99999999999.99"),
        le=Decimal("99999999999.99"),
    ),
    PlainSerializer(float, return_type=float, when_used="json"),
]
NonNegativeMoney = Annotated[Money, Field(ge=Decimal(0))]

ZERO = Decimal("0.00")


class WriteModel(HmrcModel):
    """For bodies we send. Unknown keys are an error, not silently dropped: a typo
    such as ``travelCosts`` would otherwise lose the figure and under-report."""

    model_config = ConfigDict(extra="forbid")


# Tax years are written "2026-27". The cumulative endpoint starts at 2025-26.
_TAX_YEAR = re.compile(r"^(\d{4})-(\d{2})$")
FIRST_CUMULATIVE_TAX_YEAR = 2025


def _check_tax_year(value: str) -> str:
    match = _TAX_YEAR.fullmatch(value)
    if not match or (int(match[1]) + 1) % 100 != int(match[2]):
        raise ValueError("tax year must look like 2026-27")
    if int(match[1]) < FIRST_CUMULATIVE_TAX_YEAR:
        raise ValueError("cumulative updates start at tax year 2025-26")
    return value


TaxYear = Annotated[str, AfterValidator(_check_tax_year)]


class PeriodDates(WriteModel):
    period_start_date: date
    period_end_date: date


class PeriodIncome(WriteModel):
    turnover: NonNegativeMoney = ZERO
    other: NonNegativeMoney = ZERO
    # Tax already deducted from trading income (rare for sole traders). Optional in
    # HMRC's schema, so it is left out of the body when absent, and it is not income.
    tax_taken_off_trading_income: NonNegativeMoney | None = None


class PeriodExpenses(WriteModel):
    """The 15 itemised fields. ``consolidatedExpenses`` is not supported: the
    agent always itemises, and HMRC rejects a body that mixes the two."""

    cost_of_goods: Money = ZERO
    payments_to_subcontractors: Money = ZERO
    wages_and_staff_costs: Money = ZERO
    car_van_travel_expenses: Money = ZERO
    premises_running_costs: Money = ZERO
    maintenance_costs: Money = ZERO
    admin_costs: Money = ZERO
    business_entertainment_costs: Money = ZERO
    advertising_costs: Money = ZERO
    interest_on_bank_other_loans: Money = ZERO
    finance_charges: Money = ZERO
    irrecoverable_debts: Money = ZERO
    professional_fees: Money = ZERO
    depreciation: Money = ZERO
    other_expenses: Money = ZERO


class PeriodDisallowableExpenses(WriteModel):
    cost_of_goods_disallowable: Money = ZERO
    payments_to_subcontractors_disallowable: Money = ZERO
    wages_and_staff_costs_disallowable: Money = ZERO
    car_van_travel_expenses_disallowable: Money = ZERO
    premises_running_costs_disallowable: Money = ZERO
    maintenance_costs_disallowable: Money = ZERO
    admin_costs_disallowable: Money = ZERO
    business_entertainment_costs_disallowable: Money = ZERO
    advertising_costs_disallowable: Money = ZERO
    interest_on_bank_other_loans_disallowable: Money = ZERO
    finance_charges_disallowable: Money = ZERO
    irrecoverable_debts_disallowable: Money = ZERO
    professional_fees_disallowable: Money = ZERO
    depreciation_disallowable: Money = ZERO
    other_expenses_disallowable: Money = ZERO


class CumulativeSummary(WriteModel):
    period_dates: PeriodDates
    period_income: PeriodIncome = PeriodIncome()
    period_expenses: PeriodExpenses = PeriodExpenses()
    period_disallowable_expenses: PeriodDisallowableExpenses = PeriodDisallowableExpenses()

    @model_validator(mode="after")
    def _check_period(self) -> CumulativeSummary:
        start, end = self.period_dates.period_start_date, self.period_dates.period_end_date
        if end < start:
            raise ValueError("periodEndDate is before periodStartDate")
        if (start.month, start.day) != (4, 6):
            raise ValueError("cumulative periods start on 6 April")
        return self


def summary_differences(sent: CumulativeSummary, received: CumulativeSummary) -> list[str]:
    """Field-by-field comparison for read-back, e.g. ``periodExpenses.adminCosts:
    sent 120.00, HMRC has 0.00``. An empty list means HMRC holds what we sent."""
    a = sent.model_dump(by_alias=True)
    b = received.model_dump(by_alias=True)
    out: list[str] = []
    for section, fields in a.items():
        for name, value in fields.items():
            other = b[section][name]
            if value != other:
                out.append(f"{section}.{name}: sent {value}, HMRC has {other}")
    return out
