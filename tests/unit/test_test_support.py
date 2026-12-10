import json

import httpx
import pytest
import respx

from mtd_mcp.test_support import TestSupportError, create_individual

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
