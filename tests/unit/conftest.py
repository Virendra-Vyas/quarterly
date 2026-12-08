"""Shared fixtures: an HmrcClient wired to a mocked sandbox (no network)."""

from collections.abc import AsyncIterator, Iterator

import httpx
import pytest
import respx
from pydantic import SecretStr

from mtd_mcp.config import SANDBOX_HOST
from mtd_mcp.hmrc_client import HmrcClient, StaticTokenProvider

BASE_URL = f"https://{SANDBOX_HOST}"
NINO = "AA123456A"  # format-valid dummy; never a real person


@pytest.fixture
def anyio_backend() -> str:
    # The MCP SDK is built on anyio; its pytest plugin runs async fixtures and
    # tests in one task, which anyio task groups (used by mcp.Client) require.
    return "asyncio"


@pytest.fixture
def hmrc_mock() -> Iterator[respx.MockRouter]:
    # assert_all_called=False: each test only sets up the routes it needs.
    with respx.mock(base_url=BASE_URL, assert_all_called=False) as router:
        yield router


@pytest.fixture
async def hmrc_client(hmrc_mock: respx.MockRouter) -> AsyncIterator[HmrcClient]:
    async with httpx.AsyncClient(base_url=BASE_URL) as http:
        yield HmrcClient(http, StaticTokenProvider(SecretStr("test-token")))
