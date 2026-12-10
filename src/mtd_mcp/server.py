"""mtd-mcp: an MCP server exposing HMRC MTD Income Tax *sandbox* APIs as tools.

Uses the MCP Python SDK v2 (``MCPServer``; v1 called it ``FastMCP``).

Tools so far (both read-only):
- ``list_businesses``  Business Details API 2.0
- ``get_obligations``  Obligations API 3.0

Write tools (``submit_quarterly_update``) come later and will require an approval
token issued by the human review step.
"""

from __future__ import annotations

from collections.abc import AsyncIterator, Awaitable, Callable
from contextlib import AbstractAsyncContextManager, asynccontextmanager
from dataclasses import dataclass
from datetime import date

import httpx
from mcp.server.mcpserver import Context, MCPServer
from mcp.server.mcpserver.exceptions import ToolError
from mcp.types import ToolAnnotations

from mtd_mcp.config import load_settings
from mtd_mcp.hmrc_client import HmrcApiError, HmrcAuthError, HmrcClient
from mtd_mcp.models import (
    ListBusinessesResponse,
    Nino,
    ObligationsResponse,
    ObligationStatus,
    TypeOfBusiness,
)
from mtd_mcp.oauth import OAuthClient, RefreshingTokenProvider
from mtd_mcp.token_store import EncryptedStore, TokenStoreError

# Read-only tools that call an external system (HMRC), so open_world_hint=True.
READ_ONLY = ToolAnnotations(read_only_hint=True, open_world_hint=True)


@dataclass
class AppContext:
    hmrc: HmrcClient


ClientFactory = Callable[[], AbstractAsyncContextManager[HmrcClient]]


@asynccontextmanager
async def sandbox_client() -> AsyncIterator[HmrcClient]:
    """Real wiring: settings from .env, one shared httpx client, stored OAuth tokens.

    Fails at startup (clear message, no tools served) if HMRC_TOKEN_KEY is missing.
    """
    settings = load_settings()
    store = EncryptedStore(settings.token_dir, settings.token_key)
    async with httpx.AsyncClient(
        base_url=str(settings.base_url), timeout=settings.request_timeout_seconds
    ) as http:
        oauth = OAuthClient(
            http, client_id=settings.client_id, client_secret=settings.client_secret
        )
        yield HmrcClient(
            http,
            RefreshingTokenProvider(store, oauth),
            test_scenario=settings.test_scenario,
        )


def create_server(make_client: ClientFactory = sandbox_client) -> MCPServer:
    @asynccontextmanager
    async def lifespan(_server: MCPServer) -> AsyncIterator[AppContext]:
        async with make_client() as hmrc:
            yield AppContext(hmrc=hmrc)

    mcp = MCPServer("mtd-mcp", lifespan=lifespan)

    @mcp.tool(title="List businesses", annotations=READ_ONLY)
    async def list_businesses(nino: Nino, ctx: Context[AppContext]) -> ListBusinessesResponse:
        """List the taxpayer's income sources (self-employment and property businesses).

        Returns each business's businessId, which other tools need. Sandbox only.
        """
        hmrc = ctx.request_context.lifespan_context.hmrc
        return await _call(hmrc.list_businesses(nino))

    @mcp.tool(title="Get quarterly obligations", annotations=READ_ONLY)
    async def get_obligations(
        nino: Nino,
        ctx: Context[AppContext],
        type_of_business: TypeOfBusiness | None = None,
        business_id: str | None = None,
        from_date: date | None = None,
        to_date: date | None = None,
        status: ObligationStatus | None = None,
    ) -> ObligationsResponse:
        """Get quarterly income-and-expenditure obligations: period dates, due date, status.

        Rules: type_of_business is required if business_id is given; from_date and
        to_date must be given together and be at most 366 days apart. Businesses still
        in their latency period are not returned by HMRC.

        From tax year 2026-27 every period starts on 6 April: quarterly updates are
        cumulative (year to date), not one quarter's figures. Sandbox only.
        """
        hmrc = ctx.request_context.lifespan_context.hmrc
        return await _call(
            hmrc.get_obligations(
                nino,
                type_of_business=type_of_business,
                business_id=business_id,
                from_date=from_date,
                to_date=to_date,
                status=status,
            )
        )

    return mcp


async def _call[T](call: Awaitable[T]) -> T:
    """Await an HMRC call, turning expected failures into ToolError.

    ToolError text is shown to the model, so it can explain or retry.

    Unexpected exceptions are left alone: the SDK hides their text from the model
    and logs the traceback, which is what we want for genuine bugs.
    """
    try:
        return await call
    except HmrcApiError as e:
        raise ToolError(f"HMRC returned {e.status_code} {e.code}: {e.message}") from e
    except (HmrcAuthError, TokenStoreError) as e:
        raise ToolError(str(e)) from e
    except ValueError as e:
        raise ToolError(f"Invalid request: {e}") from e


def main() -> None:
    create_server().run()  # stdio transport by default


if __name__ == "__main__":
    main()
