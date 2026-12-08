"""Pydantic models for the HMRC payloads we read.

HMRC uses camelCase JSON; Python uses snake_case. ``alias_generator=to_camel``
maps between them, so ``period_start_date`` is read from ``periodStartDate``.
``populate_by_name=True`` also lets our own code build models with snake_case names.

We only model the fields we use. Unknown fields are ignored (pydantic's default),
so HMRC adding a field to a beta API does not break us.
"""

from __future__ import annotations

import re
from datetime import date
from enum import StrEnum
from typing import Annotated

from pydantic import AfterValidator, BaseModel, ConfigDict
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
