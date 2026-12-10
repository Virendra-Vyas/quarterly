"""mtd-mcp: an MCP server exposing HMRC MTD Income Tax *sandbox* APIs as tools.

Uses the MCP Python SDK v2 (``MCPServer``; v1 called it ``FastMCP``).

Tools:
- ``list_businesses``           Business Details API 2.0 (read)
- ``get_obligations``           Obligations API 3.0 (read)
- ``prepare_quarterly_update``  validates figures, returns a preview + approval token
                                (no HMRC call)
- ``submit_quarterly_update``   sends the prepared figures, then reads them back
- ``get_quarterly_update``      Self-Employment Business 5.0 cumulative summary (read)

See ``approvals.py`` for what the approval token does and does not guarantee.
"""

from __future__ import annotations

import os
from collections.abc import AsyncIterator, Awaitable, Callable
from contextlib import AbstractAsyncContextManager, asynccontextmanager
from dataclasses import dataclass
from datetime import date, datetime
from decimal import Decimal
from enum import StrEnum

import httpx
from mcp.server.mcpserver import Context, MCPServer
from mcp.server.mcpserver.exceptions import ToolError
from mcp.types import ToolAnnotations

from mtd_mcp.approvals import ApprovalError, ApprovalStore
from mtd_mcp.config import load_settings
from mtd_mcp.hmrc_client import HmrcApiError, HmrcAuthError, HmrcClient
from mtd_mcp.models import (
    CumulativeSummary,
    HmrcModel,
    ListBusinessesResponse,
    Money,
    Nino,
    ObligationsResponse,
    ObligationStatus,
    TaxYear,
    TypeOfBusiness,
    summary_differences,
)
from mtd_mcp.oauth import OAuthClient, RefreshingTokenProvider
from mtd_mcp.token_store import EncryptedStore, TokenStoreError

# Read-only tools that call an external system (HMRC), so open_world_hint=True.
READ_ONLY = ToolAnnotations(read_only_hint=True, open_world_hint=True)
# Preparing only stores figures in this process: nothing leaves the machine.
LOCAL_ONLY = ToolAnnotations(read_only_hint=True, open_world_hint=False)
# Submitting replaces any earlier update for the same tax year: destructive, but
# repeating the same figures gives the same result, so idempotent.
SUBMIT = ToolAnnotations(
    read_only_hint=False, destructive_hint=True, idempotent_hint=True, open_world_hint=True
)


@dataclass
class AppContext:
    hmrc: HmrcClient
    approvals: ApprovalStore


class QuarterlyUpdatePreview(HmrcModel):
    """What the human approves. Totals are plain sums, not a tax calculation."""

    approval_token: str
    expires_at: datetime
    nino: str
    business_id: str
    tax_year: str
    summary: CumulativeSummary
    total_income: Money
    total_expenses: Money
    total_disallowable_expenses: Money


class SubmissionStatus(StrEnum):
    VERIFIED = "verified"  # HMRC accepted it and holds exactly what we sent
    MISMATCH = "mismatch"  # HMRC accepted it but holds different figures
    UNVERIFIED = "unverified"  # HMRC accepted it but the read-back call failed


class SubmissionResult(HmrcModel):
    status: SubmissionStatus
    nino: str
    business_id: str
    tax_year: str
    message: str
    differences: tuple[str, ...] = ()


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


def create_server(
    make_client: ClientFactory = sandbox_client,
    make_approvals: Callable[[], ApprovalStore] = ApprovalStore,
    *,
    today: Callable[[], date] = date.today,
    allow_open_periods: bool = False,
) -> MCPServer:
    """Build the server. ``today`` is injectable so tests don't depend on the clock.

    ``allow_open_periods`` lets a period that hasn't ended yet through. It exists only
    for SoleTraderBench, whose synthetic 2026-27 data runs ahead of the real calendar;
    it is off unless a human turns it on (see ``main``).
    """

    @asynccontextmanager
    async def lifespan(_server: MCPServer) -> AsyncIterator[AppContext]:
        async with make_client() as hmrc:
            yield AppContext(hmrc=hmrc, approvals=make_approvals())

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

    @mcp.tool(title="Prepare quarterly update", annotations=LOCAL_ONLY)
    async def prepare_quarterly_update(
        nino: Nino,
        business_id: str,
        tax_year: TaxYear,
        summary: CumulativeSummary,
        ctx: Context[AppContext],
    ) -> QuarterlyUpdatePreview:
        """Check a self-employment quarterly update and return a preview to show the human.

        Figures are YEAR TO DATE from 6 April (cumulative), in pounds with at most 2
        decimal places. Leave out fields that are zero. A disallowable amount goes in
        its category AND in the matching ...Disallowable field.

        Nothing is sent to HMRC. Show the preview to the human; only if they approve,
        call submit_quarterly_update with the approval_token (valid 15 minutes, once).
        Sandbox only. Not tax advice.
        """
        end = summary.period_dates.period_end_date
        if end >= today() and not allow_open_periods:
            # A quarterly update reports a period that is over. Before its last day has
            # passed, more income or costs can still arrive, so the figures can't be final.
            raise ToolError(
                f"periodEndDate {end.isoformat()} has not passed yet: a quarterly update "
                "can only be prepared once its period has ended."
            )
        approvals = ctx.request_context.lifespan_context.approvals
        token, pending = approvals.issue(
            nino=nino, business_id=business_id, tax_year=tax_year, summary=summary
        )
        expenses = summary.period_expenses.model_dump().values()
        disallowable = summary.period_disallowable_expenses.model_dump().values()
        return QuarterlyUpdatePreview(
            approval_token=token,
            expires_at=pending.expires_at,
            nino=nino,
            business_id=business_id,
            tax_year=tax_year,
            summary=summary,
            total_income=summary.period_income.turnover + summary.period_income.other,
            total_expenses=sum(expenses, Decimal("0.00")),
            total_disallowable_expenses=sum(disallowable, Decimal("0.00")),
        )

    @mcp.tool(title="Submit quarterly update", annotations=SUBMIT)
    async def submit_quarterly_update(
        approval_token: str, ctx: Context[AppContext]
    ) -> SubmissionResult:
        """Send a prepared quarterly update to HMRC, then read it back to verify it.

        Only call this after the human has approved the preview from
        prepare_quarterly_update. Report it as submitted ONLY if status is "verified";
        for "mismatch" or "unverified", tell the human exactly what the message says.
        Sandbox only.
        """
        app = ctx.request_context.lifespan_context
        try:
            pending = app.approvals.redeem(approval_token)
        except ApprovalError as e:
            raise ToolError(str(e)) from e
        where = {
            "nino": pending.nino,
            "business_id": pending.business_id,
            "tax_year": pending.tax_year,
        }

        # If HMRC rejects the PUT, _call raises ToolError: nothing was submitted.
        await _call(
            app.hmrc.submit_cumulative(
                pending.nino, pending.business_id, pending.tax_year, pending.summary
            )
        )
        try:
            held = await app.hmrc.get_cumulative(
                pending.nino, pending.business_id, pending.tax_year
            )
        # ValueError covers a malformed JSON body and pydantic's ValidationError: the
        # write was accepted, so the answer must still be "unverified", not a crash.
        except (HmrcApiError, HmrcAuthError, httpx.HTTPError, ValueError) as e:
            return SubmissionResult(
                status=SubmissionStatus.UNVERIFIED,
                message=f"HMRC accepted the update but reading it back failed ({e}). "
                "Do not report it as submitted; check with get_quarterly_update.",
                **where,
            )
        differences = summary_differences(pending.summary, held)
        if differences:
            return SubmissionResult(
                status=SubmissionStatus.MISMATCH,
                message="HMRC accepted the update but holds different figures.",
                differences=differences,
                **where,
            )
        return SubmissionResult(
            status=SubmissionStatus.VERIFIED,
            message="Submitted, and HMRC's copy matches every figure sent.",
            **where,
        )

    @mcp.tool(title="Get quarterly update", annotations=READ_ONLY)
    async def get_quarterly_update(
        nino: Nino, business_id: str, tax_year: TaxYear, ctx: Context[AppContext]
    ) -> CumulativeSummary:
        """Read the year-to-date quarterly update HMRC holds for a self-employment
        business and tax year (e.g. 2026-27). Sandbox only."""
        hmrc = ctx.request_context.lifespan_context.hmrc
        return await _call(hmrc.get_cumulative(nino, business_id, tax_year))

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
    # Read from the process environment, not .env, so the opt-in is made per run
    # (e.g. `quarterly run --allow-open-period`) and can't be left switched on by accident.
    allow_open_periods = os.environ.get("HMRC_ALLOW_OPEN_PERIODS") == "1"
    create_server(allow_open_periods=allow_open_periods).run()  # stdio transport by default


if __name__ == "__main__":
    main()
