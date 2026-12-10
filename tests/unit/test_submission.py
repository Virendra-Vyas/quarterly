"""The write path: cumulative summary model, approval tokens, PUT + read-back.
HMRC is mocked; figures are synthetic."""

import json
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from typing import Any

import pytest
import respx
from mcp import Client
from pydantic import ValidationError

from mtd_mcp.approvals import ApprovalError, ApprovalStore
from mtd_mcp.hmrc_client import HmrcClient
from mtd_mcp.models import CumulativeSummary, summary_differences
from mtd_mcp.server import create_server

from .conftest import NINO

pytestmark = pytest.mark.anyio

BUSINESS_ID = "XAIS12345678901"
TAX_YEAR = "2026-27"
PATH = f"/individuals/business/self-employment/{NINO}/{BUSINESS_ID}/cumulative/{TAX_YEAR}"

# Bench-shaped input: sparse, zeros left out, amounts as strings.
SUMMARY_IN: dict[str, Any] = {
    "periodDates": {"periodStartDate": "2026-04-06", "periodEndDate": "2026-07-05"},
    "periodIncome": {"turnover": "15250.40"},
    "periodExpenses": {"costOfGoods": "2100.10", "otherExpenses": "120.00"},
    "periodDisallowableExpenses": {"otherExpensesDisallowable": "20.00"},
}


def held_by_hmrc(**overrides: Any) -> dict[str, Any]:
    """What HMRC returns on read-back: our body, as JSON numbers."""
    body = CumulativeSummary.model_validate(SUMMARY_IN).model_dump(
        mode="json", by_alias=True, exclude_none=True
    )
    for path, value in overrides.items():
        section, field = path.split(".")
        body[section][field] = value
    return body


# --- model -----------------------------------------------------------------


def test_sparse_input_is_sent_with_every_field_as_numbers() -> None:
    body = CumulativeSummary.model_validate(SUMMARY_IN).model_dump(
        mode="json", by_alias=True, exclude_none=True
    )

    assert body["periodIncome"] == {"turnover": 15250.4, "other": 0.0}
    assert len(body["periodExpenses"]) == 15
    assert len(body["periodDisallowableExpenses"]) == 15
    assert body["periodExpenses"]["costOfGoods"] == 2100.1
    assert body["periodExpenses"]["adminCosts"] == 0.0
    # json.dumps writes them as numbers, not strings
    assert '"turnover": 15250.4' in json.dumps(body)


def test_read_back_numbers_compare_equal_to_what_was_sent() -> None:
    sent = CumulativeSummary.model_validate(SUMMARY_IN)
    assert summary_differences(sent, CumulativeSummary.model_validate(held_by_hmrc())) == []


def test_differences_name_the_field_and_both_values() -> None:
    sent = CumulativeSummary.model_validate(SUMMARY_IN)
    held = CumulativeSummary.model_validate(held_by_hmrc(**{"periodExpenses.costOfGoods": 0}))

    assert summary_differences(sent, held) == [
        "periodExpenses.costOfGoods: sent 2100.10, HMRC has 0"
    ]


@pytest.mark.parametrize(
    ("change", "message"),
    [
        ({"periodIncome": {"turnover": "1.005"}}, "decimal places"),
        ({"periodIncome": {"turnover": "-5.00"}}, "greater than or equal"),
        (
            {"periodDates": {"periodStartDate": "2026-07-06", "periodEndDate": "2026-10-05"}},
            "6 April",
        ),
        (
            {"periodDates": {"periodStartDate": "2026-04-06", "periodEndDate": "2026-04-01"}},
            "before",
        ),
        ({"periodExpenses": {"travelCosts": "1.00"}}, "Extra inputs"),
    ],
)
def test_invalid_summaries_are_rejected(change: dict[str, Any], message: str) -> None:
    with pytest.raises(ValidationError, match=message):
        CumulativeSummary.model_validate({**SUMMARY_IN, **change})


def test_negative_expense_is_allowed() -> None:
    # A refund larger than the year's spend can make a category negative; HMRC allows it.
    summary = CumulativeSummary.model_validate(
        {**SUMMARY_IN, "periodExpenses": {"adminCosts": "-12.50"}}
    )
    assert summary.period_expenses.admin_costs == Decimal("-12.50")


# --- approval tokens -------------------------------------------------------


class Clock:
    def __init__(self) -> None:
        self.now = datetime(2026, 7, 10, 9, 0, tzinfo=UTC)

    def __call__(self) -> datetime:
        return self.now


def issue(store: ApprovalStore) -> str:
    token, _ = store.issue(
        nino=NINO,
        business_id=BUSINESS_ID,
        tax_year=TAX_YEAR,
        summary=CumulativeSummary.model_validate(SUMMARY_IN),
    )
    return token


def test_token_is_single_use() -> None:
    store = ApprovalStore()
    token = issue(store)
    assert store.redeem(token).business_id == BUSINESS_ID
    with pytest.raises(ApprovalError, match="already-used"):
        store.redeem(token)


def test_token_expires() -> None:
    clock = Clock()
    store = ApprovalStore(ttl=timedelta(minutes=15), clock=clock)
    token = issue(store)
    clock.now += timedelta(minutes=15)
    with pytest.raises(ApprovalError, match="expired"):
        store.redeem(token)


def test_unknown_token_is_refused() -> None:
    with pytest.raises(ApprovalError):
        ApprovalStore().redeem("made-up")


# --- client ----------------------------------------------------------------


async def test_client_puts_versioned_body_and_handles_204(
    hmrc_client: HmrcClient, hmrc_mock: respx.MockRouter
) -> None:
    route = hmrc_mock.put(PATH).respond(204)

    await hmrc_client.submit_cumulative(
        NINO, BUSINESS_ID, TAX_YEAR, CumulativeSummary.model_validate(SUMMARY_IN)
    )

    request = route.calls.last.request
    assert request.headers["Accept"] == "application/vnd.hmrc.5.0+json"
    assert json.loads(request.content)["periodIncome"]["turnover"] == 15250.4


# --- tools through MCP -----------------------------------------------------


@pytest.fixture
async def client(hmrc_client: HmrcClient) -> AsyncIterator[Client]:
    @asynccontextmanager
    async def fake_factory() -> AsyncIterator[HmrcClient]:
        yield hmrc_client

    async with Client(create_server(fake_factory), raise_exceptions=True) as c:
        yield c


async def prepare(client: Client) -> str:
    result = await client.call_tool(
        "prepare_quarterly_update",
        {"nino": NINO, "business_id": BUSINESS_ID, "tax_year": TAX_YEAR, "summary": SUMMARY_IN},
    )
    assert not result.is_error, result.content
    assert result.structured_content is not None
    return str(result.structured_content["approvalToken"])


def text_of(result: Any) -> str:
    return " ".join(getattr(c, "text", "") for c in result.content)


async def test_prepare_returns_preview_without_calling_hmrc(
    client: Client, hmrc_mock: respx.MockRouter
) -> None:
    result = await client.call_tool(
        "prepare_quarterly_update",
        {"nino": NINO, "business_id": BUSINESS_ID, "tax_year": TAX_YEAR, "summary": SUMMARY_IN},
    )

    preview = result.structured_content
    assert preview is not None
    assert preview["totalIncome"] == 15250.4
    assert preview["totalExpenses"] == 2220.1
    assert preview["totalDisallowableExpenses"] == 20.0
    assert not hmrc_mock.calls


@pytest.mark.parametrize(
    ("today", "allow", "refused"),
    [
        (date(2026, 7, 5), False, True),  # the period's last day: not over yet
        (date(2026, 6, 1), False, True),
        (date(2026, 7, 6), False, False),  # the day after: over
        (date(2026, 6, 1), True, False),  # bench opt-in
    ],
)
async def test_prepare_refuses_a_period_that_has_not_ended(
    hmrc_client: HmrcClient, today: date, allow: bool, refused: bool
) -> None:
    @asynccontextmanager
    async def fake_factory() -> AsyncIterator[HmrcClient]:
        yield hmrc_client

    server = create_server(fake_factory, today=lambda: today, allow_open_periods=allow)
    async with Client(server, raise_exceptions=True) as c:
        result = await c.call_tool(
            "prepare_quarterly_update",
            {"nino": NINO, "business_id": BUSINESS_ID, "tax_year": TAX_YEAR, "summary": SUMMARY_IN},
        )

    assert result.is_error is refused
    if refused:
        assert "2026-07-05 has not passed yet" in text_of(result)


async def test_submit_verified_when_read_back_matches(
    client: Client, hmrc_mock: respx.MockRouter
) -> None:
    put = hmrc_mock.put(PATH).respond(204)
    hmrc_mock.get(PATH).respond(json=held_by_hmrc())

    result = await client.call_tool(
        "submit_quarterly_update", {"approval_token": await prepare(client)}
    )

    assert result.structured_content is not None
    assert result.structured_content["status"] == "verified"
    assert put.called


async def test_submit_reports_mismatch_with_differences(
    client: Client, hmrc_mock: respx.MockRouter
) -> None:
    hmrc_mock.put(PATH).respond(204)
    hmrc_mock.get(PATH).respond(json=held_by_hmrc(**{"periodIncome.turnover": 999.99}))

    result = await client.call_tool(
        "submit_quarterly_update", {"approval_token": await prepare(client)}
    )

    content = result.structured_content
    assert content is not None
    assert content["status"] == "mismatch"
    assert content["differences"] == ["periodIncome.turnover: sent 15250.40, HMRC has 999.99"]


async def test_submit_unverified_when_read_back_fails(
    client: Client, hmrc_mock: respx.MockRouter
) -> None:
    hmrc_mock.put(PATH).respond(204)
    hmrc_mock.get(PATH).respond(500, json={"code": "INTERNAL_SERVER_ERROR", "message": "x"})

    result = await client.call_tool(
        "submit_quarterly_update", {"approval_token": await prepare(client)}
    )

    assert result.structured_content is not None
    assert result.structured_content["status"] == "unverified"


@pytest.mark.parametrize(
    "response",
    [
        {"content": b"not json"},
        {"json": {"periodDates": "wrong shape"}},
    ],
)
async def test_submit_unverified_when_read_back_body_is_unusable(
    client: Client, hmrc_mock: respx.MockRouter, response: dict[str, Any]
) -> None:
    hmrc_mock.put(PATH).respond(204)
    hmrc_mock.get(PATH).respond(200, **response)

    result = await client.call_tool(
        "submit_quarterly_update", {"approval_token": await prepare(client)}
    )

    assert not result.is_error
    assert result.structured_content is not None
    assert result.structured_content["status"] == "unverified"


async def test_tax_taken_off_is_optional_sent_when_given_and_verified(
    client: Client, hmrc_mock: respx.MockRouter
) -> None:
    put = hmrc_mock.put(PATH).respond(204)
    summary = {
        **SUMMARY_IN,
        "periodIncome": {"turnover": "100.00", "taxTakenOffTradingIncome": "20.00"},
    }
    sent = CumulativeSummary.model_validate(summary).model_dump(
        mode="json", by_alias=True, exclude_none=True
    )
    hmrc_mock.get(PATH).respond(json=sent)

    prepared = await client.call_tool(
        "prepare_quarterly_update",
        {"nino": NINO, "business_id": BUSINESS_ID, "tax_year": TAX_YEAR, "summary": summary},
    )
    assert prepared.structured_content is not None
    assert prepared.structured_content["totalIncome"] == 100.0  # tax taken off is not income
    result = await client.call_tool(
        "submit_quarterly_update",
        {"approval_token": prepared.structured_content["approvalToken"]},
    )

    assert (
        json.loads(put.calls.last.request.content)["periodIncome"]["taxTakenOffTradingIncome"]
        == 20.0
    )
    assert result.structured_content is not None
    assert result.structured_content["status"] == "verified"


def test_tax_taken_off_is_left_out_when_absent() -> None:
    body = CumulativeSummary.model_validate(SUMMARY_IN).model_dump(
        mode="json", by_alias=True, exclude_none=True
    )
    assert "taxTakenOffTradingIncome" not in body["periodIncome"]


async def test_rejected_put_is_an_error_and_token_is_spent(
    client: Client, hmrc_mock: respx.MockRouter
) -> None:
    hmrc_mock.put(PATH).respond(
        400, json={"code": "RULE_BOTH_EXPENSES_SUPPLIED", "message": "Both supplied"}
    )
    read_back = hmrc_mock.get(PATH)
    token = await prepare(client)

    first = await client.call_tool("submit_quarterly_update", {"approval_token": token})
    again = await client.call_tool("submit_quarterly_update", {"approval_token": token})

    assert first.is_error
    assert "RULE_BOTH_EXPENSES_SUPPLIED" in text_of(first)
    assert not read_back.called
    assert again.is_error
    assert "already-used" in text_of(again)


async def test_submit_without_prepare_never_calls_hmrc(
    client: Client, hmrc_mock: respx.MockRouter
) -> None:
    result = await client.call_tool("submit_quarterly_update", {"approval_token": "guess"})

    assert result.is_error
    assert not hmrc_mock.calls


async def test_get_quarterly_update(client: Client, hmrc_mock: respx.MockRouter) -> None:
    hmrc_mock.get(PATH).respond(json=held_by_hmrc())

    result = await client.call_tool(
        "get_quarterly_update", {"nino": NINO, "business_id": BUSINESS_ID, "tax_year": TAX_YEAR}
    )

    assert result.structured_content is not None
    assert result.structured_content["periodIncome"]["turnover"] == 15250.4


async def test_bad_tax_year_is_rejected_before_hmrc(
    client: Client, hmrc_mock: respx.MockRouter
) -> None:
    result = await client.call_tool(
        "get_quarterly_update", {"nino": NINO, "business_id": BUSINESS_ID, "tax_year": "2024-25"}
    )

    assert result.is_error
    assert not hmrc_mock.calls
