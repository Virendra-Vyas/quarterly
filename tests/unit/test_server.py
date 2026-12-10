"""End-to-end through the MCP protocol layer, with HMRC mocked by respx."""

from collections.abc import AsyncIterator
from contextlib import asynccontextmanager

import pytest
import respx
from mcp import Client

from mtd_mcp.hmrc_client import HmrcClient
from mtd_mcp.server import create_server

from .conftest import NINO

# Run every async test in this module on anyio (asyncio backend; see conftest).
pytestmark = pytest.mark.anyio


@pytest.fixture
async def client(hmrc_client: HmrcClient) -> AsyncIterator[Client]:
    @asynccontextmanager
    async def fake_factory() -> AsyncIterator[HmrcClient]:
        yield hmrc_client

    async with Client(create_server(fake_factory), raise_exceptions=True) as c:
        yield c


async def test_tools_and_their_annotations(client: Client) -> None:
    tools = {t.name: t for t in (await client.list_tools()).tools}

    assert set(tools) == {
        "list_businesses",
        "get_obligations",
        "get_quarterly_update",
        "prepare_quarterly_update",
        "submit_quarterly_update",
    }
    for name, tool in tools.items():
        assert tool.annotations is not None
        assert tool.output_schema is not None  # structured output is declared
        # Only the submit tool may change anything at HMRC.
        assert tool.annotations.read_only_hint is (name != "submit_quarterly_update")
    assert tools["prepare_quarterly_update"].annotations.open_world_hint is False
    assert tools["submit_quarterly_update"].annotations.destructive_hint is True


async def test_list_businesses_returns_structured_content(
    client: Client, hmrc_mock: respx.MockRouter
) -> None:
    hmrc_mock.get(f"/individuals/business/details/{NINO}/list").respond(
        json={
            "listOfBusinesses": [
                {
                    "typeOfBusiness": "uk-property",
                    "businessId": "XPIS12345678901",
                    "tradingName": "Two flats",
                }
            ]
        }
    )

    result = await client.call_tool("list_businesses", {"nino": "aa 12 34 56 a"})

    assert not result.is_error
    assert result.structured_content is not None
    # Output uses HMRC's own camelCase field names (pydantic aliases), so what the
    # model sees matches HMRC's documentation.
    business = result.structured_content["listOfBusinesses"][0]
    assert business["businessId"] == "XPIS12345678901"


async def test_invalid_nino_is_rejected_without_calling_hmrc(
    client: Client, hmrc_mock: respx.MockRouter
) -> None:
    result = await client.call_tool("list_businesses", {"nino": "NOT-A-NINO"})

    assert result.is_error
    assert not hmrc_mock.calls


async def test_hmrc_error_reaches_the_model_as_a_readable_message(
    client: Client, hmrc_mock: respx.MockRouter
) -> None:
    hmrc_mock.get(f"/obligations/details/{NINO}/income-and-expenditure").respond(
        404, json={"code": "NO_OBLIGATIONS_FOUND", "message": "No obligations found"}
    )

    result = await client.call_tool("get_obligations", {"nino": NINO})

    assert result.is_error
    text = " ".join(getattr(c, "text", "") for c in result.content)
    assert "NO_OBLIGATIONS_FOUND" in text


async def test_param_rule_violation_is_a_tool_error(
    client: Client, hmrc_mock: respx.MockRouter
) -> None:
    result = await client.call_tool("get_obligations", {"nino": NINO, "business_id": "XBIS1"})

    assert result.is_error
    text = " ".join(getattr(c, "text", "") for c in result.content)
    assert "type_of_business is required" in text
    assert not hmrc_mock.calls
