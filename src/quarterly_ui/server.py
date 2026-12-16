"""``quarterly-ui``: the Quarterly agent as a web page on this computer.

    uv run quarterly-ui            # opens http://127.0.0.1:8770

It listens on 127.0.0.1 only, so other machines can't reach it. Other *websites* open in
the same browser could still try to, so every request must be addressed to this computer
(stops DNS rebinding) and every POST must come from this page (stops cross-site requests).

What this does not stop: another program running on this computer could call these routes,
as it could also type into a terminal. The agent itself can't: it has no tools but HMRC's.
"""

from __future__ import annotations

import argparse
import os
import threading
import webbrowser
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from datetime import date
from decimal import Decimal
from pathlib import Path
from typing import Any

import httpx
import uvicorn
from starlette.applications import Starlette
from starlette.middleware import Middleware
from starlette.middleware.base import BaseHTTPMiddleware, RequestResponseEndpoint
from starlette.middleware.trustedhost import TrustedHostMiddleware
from starlette.requests import Request
from starlette.responses import FileResponse, JSONResponse, Response
from starlette.routing import Mount, Route
from starlette.staticfiles import StaticFiles

from mtd_mcp.config import SettingsError, load_settings
from mtd_mcp.hmrc_client import HmrcApiError, HmrcAuthError
from mtd_mcp.models import CumulativeSummary, TypeOfBusiness
from mtd_mcp.server import sandbox_client
from mtd_mcp.test_support import TEST_USER, TestUser
from mtd_mcp.token_store import EncryptedStore, TokenStoreError
from quarterly_agent.approval import Target
from quarterly_agent.categoriser import StructuredCall
from quarterly_agent.run import DATA, TAX_YEAR, YEAR_START, claude_structured, submit_with_agent
from quarterly_ui.runs import Run, Stage, Submit, find_saved, in_thread, open_saved
from soletraderbench.generate import QUARTER_ENDS
from soletraderbench.personas import PERSONAS
from soletraderbench.schema import LabelledTransaction

STATIC = Path(__file__).parent / "static"
SAVED = Path("runs")
PORT = 8770  # 8765 is the OAuth sign-in callback

# HMRC's field names in plain words.
NAMES = {
    "turnover": "Sales",
    "other": "Other business income",
    "costOfGoods": "Cost of goods",
    "paymentsToSubcontractors": "Subcontractors",
    "wagesAndStaffCosts": "Wages and staff",
    "carVanTravelExpenses": "Car, van and travel",
    "premisesRunningCosts": "Premises",
    "maintenanceCosts": "Repairs and maintenance",
    "adminCosts": "Phone, office and admin",
    "businessEntertainmentCosts": "Business entertainment",
    "advertisingCosts": "Advertising",
    "interestOnBankOtherLoans": "Loan interest",
    "financeCharges": "Bank and finance charges",
    "professionalFees": "Professional fees",
    "otherExpenses": "Other expenses",
}


# --- HMRC sandbox, read only --------------------------------------------------


@dataclass(frozen=True)
class SandboxBusiness:
    id: str
    name: str


class Sandbox:
    """Reads the test user's businesses and what HMRC holds. It has no way to send."""

    def nino(self) -> str:
        settings = load_settings()
        user = EncryptedStore(settings.token_dir, settings.token_key).load(TEST_USER, TestUser)
        if user is None:
            raise HmrcAuthError("No sandbox test user is stored on this computer.")
        return str(user.nino)

    async def businesses(self) -> list[SandboxBusiness]:
        async with sandbox_client() as hmrc:
            found = await hmrc.list_businesses(self.nino())
        return [
            SandboxBusiness(b.business_id, b.trading_name or "Unnamed business")
            for b in found.list_of_businesses
            if b.type_of_business is TypeOfBusiness.SELF_EMPLOYMENT
        ]

    async def held(self, business_id: str) -> CumulativeSummary | None:
        async with sandbox_client() as hmrc:
            try:
                return await hmrc.get_cumulative(self.nino(), business_id, TAX_YEAR)
            except HmrcApiError as e:
                if e.status_code == httpx.codes.NOT_FOUND:
                    return None  # nothing submitted yet
                raise


SANDBOX_ERRORS = (HmrcApiError, HmrcAuthError, SettingsError, TokenStoreError, httpx.HTTPError)


# --- what the page is told ----------------------------------------------------


def money(value: Decimal) -> str:
    return f"{value:.2f}"  # text, never a float, so the page shows exact pence


def summary_view(summary: CumulativeSummary) -> dict[str, Any]:
    income = summary.period_income.model_dump(by_alias=True)
    # Tax someone else already deducted. It is not income, so it stays out of the total.
    tax_taken_off = income.pop("taxTakenOffTradingIncome") or Decimal(0)
    expenses = summary.period_expenses.model_dump(by_alias=True)
    not_allowed = summary.period_disallowable_expenses.model_dump(by_alias=True)
    return {
        "from": summary.period_dates.period_start_date.isoformat(),
        "to": summary.period_dates.period_end_date.isoformat(),
        "income": [{"name": NAMES.get(k, k), "amount": money(v)} for k, v in income.items() if v],
        "expenses": [
            {
                "name": NAMES.get(k, k),
                "amount": money(v),
                "notAllowable": money(not_allowed[f"{k}Disallowable"]),
            }
            for k, v in expenses.items()
            if v or not_allowed[f"{k}Disallowable"]
        ],
        "totalIncome": money(sum(income.values(), Decimal(0))),
        "taxTakenOff": money(tax_taken_off),
        "totalExpenses": money(sum(expenses.values(), Decimal(0))),
        "totalNotAllowable": money(sum(not_allowed.values(), Decimal(0))),
    }


def line_view(record: LabelledTransaction) -> dict[str, Any]:
    txn, label = record.transaction, record.label
    if label.needs_review:
        group = "review"
    elif label.category is None:
        group = "excluded"
    else:
        group = label.kind.value
    return {
        "id": txn.id,
        "date": txn.date.isoformat(),
        "description": txn.description,
        "amount": money(txn.amount),
        "group": group,
        "category": NAMES.get(label.category.value, "") if label.category else "",
        "notAllowable": label.allowable is False,
        "reason": label.rationale,
        "rule": label.rule,
    }


def run_view(run: Run, today: date) -> dict[str, Any]:
    return {
        "id": run.id,
        "persona": run.persona,
        "trade": next(p.trade for p in PERSONAS if p.id == run.persona),
        "quarter": run.quarter,
        "ended": QUARTER_ENDS[run.quarter - 1] < today,
        "saved": run.saved,
        "stage": run.stage.value,
        "error": run.error,
        "summary": summary_view(run.summary) if run.summary else None,
        "lines": [line_view(r) for r in run.records],
        "businessId": run.target.business_id if run.target else None,
        "approveBy": run.approve_by,
        "outcome": vars(run.outcome) if run.outcome else None,
    }


# --- routes -------------------------------------------------------------------


def problem(message: str, status: int = 400) -> JSONResponse:
    return JSONResponse({"error": message}, status_code=status)


class OnlyThisPage(BaseHTTPMiddleware):
    """Refuse POSTs from other sites, and tell the browser to load nothing from outside."""

    async def dispatch(self, request: Request, call_next: RequestResponseEndpoint) -> Response:
        own_origin = f"http://{request.headers.get('host', '')}"
        if request.method != "GET" and request.headers.get("origin") != own_origin:
            return problem("This request did not come from the Quarterly page.", 403)
        response = await call_next(request)
        response.headers["Content-Security-Policy"] = (
            "default-src 'self'; frame-ancestors 'none'; base-uri 'none'; form-action 'self'"
        )
        response.headers["X-Content-Type-Options"] = "nosniff"
        response.headers["Cache-Control"] = "no-store"
        return response


def create_app(
    *,
    call: StructuredCall = claude_structured,
    submit: Submit = submit_with_agent,
    sandbox: Sandbox | None = None,
    saved: Path = SAVED,
    today: Callable[[], date] = date.today,
) -> Starlette:
    """Everything outside this process is a parameter, so tests need no model or network."""
    hmrc = sandbox or Sandbox()
    runs: dict[str, Run] = {}

    async def home(request: Request) -> Response:
        return FileResponse(STATIC / "index.html")

    async def setup(request: Request) -> Response:
        return JSONResponse(
            {
                "taxYear": TAX_YEAR,
                "businesses": [
                    {
                        "id": p.id,
                        "trade": p.trade,
                        "profile": p.profile,
                        "saved": find_saved(p.id, saved) is not None,
                    }
                    for p in PERSONAS
                ],
                "quarters": [
                    {
                        "number": n,
                        "from": YEAR_START.isoformat(),
                        "to": end.isoformat(),
                        "ended": end < today(),
                    }
                    for n, end in enumerate(QUARTER_ENDS, start=1)
                ],
            }
        )

    async def start_run(request: Request) -> Response:
        body = await request.json()
        persona, quarter, source = body.get("persona"), body.get("quarter"), body.get("source")
        if persona not in {p.id for p in PERSONAS} or quarter not in (1, 2, 3, 4):
            return problem("Choose a business and a quarter.")
        if source == "saved":
            path = find_saved(persona, saved)
            if path is None:
                return problem("There is no saved example for this business.", 404)
            run = open_saved(persona, quarter, path)
        elif source == "claude":
            run = Run(persona, quarter, saved=False)
            in_thread(lambda: run.label(call))
        else:
            return problem("Choose a saved example or a new run.")
        runs[run.id] = run
        return JSONResponse(run_view(run, today()))

    async def show_run(request: Request) -> Response:
        run = runs.get(request.path_params["id"])
        return JSONResponse(run_view(run, today())) if run else problem("Run not found.", 404)

    async def list_businesses(request: Request) -> Response:
        return await _sandbox_answer(_businesses)

    async def _businesses() -> Any:
        return {"businesses": [vars(b) for b in await hmrc.businesses()]}

    async def show_held(request: Request) -> Response:
        async def held() -> Any:
            summary = await hmrc.held(request.path_params["id"])
            return {"held": summary_view(summary) if summary else None}

        return await _sandbox_answer(held)

    async def start_submit(request: Request) -> Response:
        run = runs.get(request.path_params["id"])
        body = await request.json()
        if run is None:
            return problem("Run not found.", 404)
        if run.saved:
            return problem("A saved example can't be submitted. Start a new run first.", 409)
        busy = {Stage.PREPARING, Stage.APPROVE, Stage.SENDING}
        if any(r.stage in busy for r in runs.values()):
            return problem("Another submission is already in progress.", 409)
        if run.stage is not Stage.REVIEW:
            return problem("This run is not ready to submit.", 409)
        practice = body.get("practice") is True
        if QUARTER_ENDS[run.quarter - 1] >= today() and not practice:
            return problem("This quarter has not ended. Confirm this is a sandbox practice run.")
        run.stage = Stage.PREPARING  # before the awaits below, so a double click can't start two
        try:
            known = {b.id for b in await hmrc.businesses()}
            nino = hmrc.nino()
        except SANDBOX_ERRORS as e:
            run.stage = Stage.REVIEW
            return problem(str(e), 502)
        if body.get("businessId") not in known:
            run.stage = Stage.REVIEW
            return problem("Choose one of the sandbox businesses listed.")
        run.target = Target(nino, body["businessId"], TAX_YEAR)
        in_thread(lambda: run.submit(submit, allow_open_period=practice))
        return JSONResponse(run_view(run, today()))

    async def answer(request: Request) -> Response:
        run = runs.get(request.path_params["id"])
        typed = (await request.json()).get("typed")
        if run is None or not isinstance(typed, str):
            return problem("Run not found.", 404)
        if not run.answer(typed):
            return problem("Nothing is waiting for an answer.", 409)
        return JSONResponse(run_view(run, today()))

    return Starlette(
        routes=[
            Route("/", home),
            Route("/api/setup", setup),
            Route("/api/runs", start_run, methods=["POST"]),
            Route("/api/runs/{id}", show_run),
            Route("/api/runs/{id}/submit", start_submit, methods=["POST"]),
            Route("/api/runs/{id}/answer", answer, methods=["POST"]),
            Route("/api/sandbox", list_businesses),
            Route("/api/sandbox/{id}", show_held),
            Mount("/static", StaticFiles(directory=STATIC)),
        ],
        middleware=[
            Middleware(TrustedHostMiddleware, allowed_hosts=["127.0.0.1", "localhost"]),
            Middleware(OnlyThisPage),
        ],
    )


async def _sandbox_answer(read: Callable[[], Awaitable[Any]]) -> Response:
    try:
        return JSONResponse(await read())
    except SANDBOX_ERRORS as e:
        return problem(str(e), 502)


def main() -> None:
    parser = argparse.ArgumentParser(prog="quarterly-ui", description=__doc__.splitlines()[0])
    parser.add_argument("--port", type=int, default=PORT)
    parser.add_argument("--no-browser", action="store_true", help="don't open the page")
    args = parser.parse_args()
    if not DATA.exists():
        parser.error("run this from the quarterly project folder")
    # HMRC's sandbox only remembers submitted figures in this mode (see run.py).
    os.environ["HMRC_TEST_SCENARIO"] = "STATEFUL"
    url = f"http://127.0.0.1:{args.port}"
    print(f"Quarterly is running at {url}  (HMRC sandbox only; press Ctrl+C to stop)")
    if not args.no_browser:
        threading.Timer(1.0, webbrowser.open, args=(url,)).start()
    uvicorn.run(create_app(), host="127.0.0.1", port=args.port, log_level="warning")


if __name__ == "__main__":
    main()
