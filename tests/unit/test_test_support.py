import json

import httpx
import pytest
import respx

from mtd_mcp.test_support import (
    TestSupportError,
    create_business,
    create_individual,
    self_employment_business_body,
)

from .conftest import BASE_URL

pytestmark = pytest.mark.anyio


async def test_create_individual_requests_mtd_income_tax(hmrc_mock: respx.MockRouter) -> None:
    route = hmrc_mock.post("/create-test-user/individuals").respond(
        201,
        json={
            "userId": "945350439195",
            "password": "fake-sandbox-pw",
            "userFullName": "Ida Newton",
            "nino": "AA123456A",
            "mtdItId": "XJIT00000000001",
            "saUtr": "1234567890",
            "emailAddress": "ignored@example.com",
        },
    )
    async with httpx.AsyncClient(base_url=BASE_URL) as http:
        user = await create_individual(http, "app-token")

    request = route.calls.last.request
    assert "mtd-income-tax" in json.loads(request.content)["serviceNames"]
    assert request.headers["Authorization"] == "Bearer app-token"
    assert (user.nino, user.mtd_it_id) == ("AA123456A", "XJIT00000000001")
    assert "fake-sandbox-pw" not in repr(user)  # password masked


async def test_non_201_is_an_error(hmrc_mock: respx.MockRouter) -> None:
    hmrc_mock.post("/create-test-user/individuals").respond(
        401, json={"code": "INVALID_CREDENTIALS"}
    )
    async with httpx.AsyncClient(base_url=BASE_URL) as http:
        with pytest.raises(TestSupportError, match="401"):
            await create_individual(http, "bad")


async def test_create_business_posts_body_with_user_token(hmrc_mock: respx.MockRouter) -> None:
    route = hmrc_mock.post("/individuals/self-assessment-test-support/business/AA123456A").respond(
        201, json={"businessId": "X0IS42008571026"}
    )
    body = self_employment_business_body(
        trading_name="Test Plumbing", trading_type="Plumbing", tax_year_start=2026
    )
    async with httpx.AsyncClient(base_url=BASE_URL) as http:
        business_id = await create_business(http, "user-token", "AA123456A", body)

    request = route.calls.last.request
    assert business_id == "X0IS42008571026"
    assert request.headers["Authorization"] == "Bearer user-token"
    assert request.headers["Accept"] == "application/vnd.hmrc.1.0+json"
    sent = json.loads(request.content)
    assert sent["typeOfBusiness"] == "self-employment"


def test_business_body_is_a_full_tax_year_and_not_latent() -> None:
    body = self_employment_business_body(trading_name="T", trading_type="P", tax_year_start=2026)

    assert body["firstAccountingPeriodStartDate"] == "2026-04-06"
    assert body["firstAccountingPeriodEndDate"] == "2027-04-05"
    assert "latencyDetails" not in body  # latent businesses are hidden from Obligations
    for field in (
        "tradingName",
        "tradingType",
        "businessAddressLineOne",
        "businessAddressCountryCode",
    ):
        assert field in body  # mandatory for self-employment per the spec


async def test_create_business_error_is_reported(hmrc_mock: respx.MockRouter) -> None:
    hmrc_mock.post("/individuals/self-assessment-test-support/business/AA123456A").respond(
        400, json={"code": "RULE_TYPE_OF_BUSINESS_INCORRECT"}
    )
    async with httpx.AsyncClient(base_url=BASE_URL) as http:
        with pytest.raises(TestSupportError, match="RULE_TYPE_OF_BUSINESS_INCORRECT"):
            await create_business(http, "t", "AA123456A", {"typeOfBusiness": "x"})
