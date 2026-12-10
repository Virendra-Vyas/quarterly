from datetime import date

import httpx
import pytest
import respx
from pydantic import SecretStr

from mtd_mcp.hmrc_client import HmrcApiError, HmrcAuthError, HmrcClient, StaticTokenProvider
from mtd_mcp.models import ObligationStatus, TypeOfBusiness

from .conftest import BASE_URL, NINO

# Run every async test in this module on anyio (asyncio backend; see conftest).
pytestmark = pytest.mark.anyio

OBLIGATIONS_BODY = {
    "obligations": [
        {
            "typeOfBusiness": "self-employment",
            "businessId": "XBIS12345678901",
            "obligationDetails": [
                {
                    "periodStartDate": "2026-04-06",
                    "periodEndDate": "2026-07-05",
                    "dueDate": "2026-08-07",
                    "status": "fulfilled",
                    "receivedDate": "2026-08-01",
                },
                {
                    "periodStartDate": "2026-07-06",
                    "periodEndDate": "2026-10-05",
                    "dueDate": "2026-11-07",
                    "status": "open",
                },
            ],
        }
    ]
}


async def test_list_businesses_sends_versioned_accept_and_token(
    hmrc_client: HmrcClient, hmrc_mock: respx.MockRouter
) -> None:
    route = hmrc_mock.get(f"/individuals/business/details/{NINO}/list").respond(
        json={
            "listOfBusinesses": [
                {"typeOfBusiness": "self-employment", "businessId": "XBIS12345678901"}
            ]
        }
    )

    result = await hmrc_client.list_businesses(NINO)

    request = route.calls.last.request
    assert request.headers["Accept"] == "application/vnd.hmrc.2.0+json"
    assert request.headers["Authorization"] == "Bearer test-token"
    assert result.list_of_businesses[0].business_id == "XBIS12345678901"
    assert result.list_of_businesses[0].type_of_business is TypeOfBusiness.SELF_EMPLOYMENT


async def test_get_obligations_maps_params_and_parses_dates(
    hmrc_client: HmrcClient, hmrc_mock: respx.MockRouter
) -> None:
    route = hmrc_mock.get(f"/obligations/details/{NINO}/income-and-expenditure").respond(
        json=OBLIGATIONS_BODY
    )

    result = await hmrc_client.get_obligations(
        NINO,
        type_of_business=TypeOfBusiness.SELF_EMPLOYMENT,
        business_id="XBIS12345678901",
        from_date=date(2026, 4, 6),
        to_date=date(2027, 4, 5),
        status=ObligationStatus.OPEN,
    )

    params = route.calls.last.request.url.params
    assert dict(params) == {
        "typeOfBusiness": "self-employment",
        "businessId": "XBIS12345678901",
        "fromDate": "2026-04-06",
        "toDate": "2027-04-05",
        "status": "open",
    }
    assert route.calls.last.request.headers["Accept"] == "application/vnd.hmrc.3.0+json"
    details = result.obligations[0].obligation_details
    assert details[0].due_date == date(2026, 8, 7)
    assert details[1].received_date is None


@pytest.mark.parametrize(
    ("kwargs", "message"),
    [
        ({"business_id": "XBIS1"}, "type_of_business is required"),
        ({"from_date": date(2026, 4, 6)}, "must be given together"),
        ({"from_date": date(2026, 4, 6), "to_date": date(2026, 4, 5)}, "must not be before"),
        ({"from_date": date(2026, 1, 1), "to_date": date(2027, 1, 3)}, "at most 366 days"),
    ],
)
async def test_get_obligations_enforces_hmrc_param_rules_before_calling(
    hmrc_client: HmrcClient, hmrc_mock: respx.MockRouter, kwargs: dict[str, object], message: str
) -> None:
    with pytest.raises(ValueError, match=message):
        await hmrc_client.get_obligations(NINO, **kwargs)  # type: ignore[arg-type]
    assert not hmrc_mock.calls  # nothing was sent


async def test_hmrc_error_body_becomes_hmrc_api_error(
    hmrc_client: HmrcClient, hmrc_mock: respx.MockRouter
) -> None:
    hmrc_mock.get(f"/obligations/details/{NINO}/income-and-expenditure").respond(
        404, json={"code": "NO_OBLIGATIONS_FOUND", "message": "No obligations found"}
    )

    with pytest.raises(HmrcApiError) as info:
        await hmrc_client.get_obligations(NINO)

    assert (info.value.status_code, info.value.code) == (404, "NO_OBLIGATIONS_FOUND")


async def test_non_json_error_body_is_handled(
    hmrc_client: HmrcClient, hmrc_mock: respx.MockRouter
) -> None:
    hmrc_mock.get(f"/individuals/business/details/{NINO}/list").respond(502, text="Bad gateway")

    with pytest.raises(HmrcApiError) as info:
        await hmrc_client.list_businesses(NINO)

    assert (info.value.status_code, info.value.code) == (502, "UNKNOWN")


async def test_test_scenario_header_is_sent_when_configured(hmrc_mock: respx.MockRouter) -> None:
    route = hmrc_mock.get(f"/individuals/business/details/{NINO}/list").respond(
        json={"listOfBusinesses": []}
    )
    async with httpx.AsyncClient(base_url=BASE_URL) as http:
        client = HmrcClient(http, StaticTokenProvider(SecretStr("t")), test_scenario="STATEFUL")
        await client.list_businesses(NINO)

    assert route.calls.last.request.headers["Gov-Test-Scenario"] == "STATEFUL"


async def test_missing_token_fails_before_any_request(hmrc_mock: respx.MockRouter) -> None:
    async with httpx.AsyncClient(base_url=BASE_URL) as http:
        client = HmrcClient(http, StaticTokenProvider(None))
        with pytest.raises(HmrcAuthError, match="No HMRC access token"):
            await client.list_businesses(NINO)

    assert not hmrc_mock.calls
