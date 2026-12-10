"""A small async client for the HMRC MTD Income Tax sandbox APIs.

Responsibilities, deliberately narrow:
- add the versioned ``Accept`` header and the bearer token to each request;
- turn HMRC error bodies (``{"code": ..., "message": ...}``) into ``HmrcApiError``;
- parse success bodies into pydantic models.

It knows nothing about MCP. That keeps it testable on its own and reusable by the
agent and the eval harness.
"""

from __future__ import annotations

from datetime import date
from typing import Protocol

import httpx
from pydantic import SecretStr

from mtd_mcp.fraud_headers import FraudHeaderProvider
from mtd_mcp.models import (
    ListBusinessesResponse,
    ObligationsResponse,
    ObligationStatus,
    TypeOfBusiness,
)

BUSINESS_DETAILS_ACCEPT = "application/vnd.hmrc.2.0+json"
OBLIGATIONS_ACCEPT = "application/vnd.hmrc.3.0+json"
MAX_OBLIGATION_RANGE_DAYS = 366  # Obligations 3.0 spec: fromDate/toDate at most 366 days apart


class TokenProvider(Protocol):
    """Anything that can hand us a current user-restricted access token.

    A Protocol is Python's structural interface: any class with a matching
    ``get_access_token`` method qualifies, without inheriting from this.
    """

    async def get_access_token(self) -> str: ...


class StaticTokenProvider:
    """Always returns the same token. Used in tests; real runs use RefreshingTokenProvider."""

    def __init__(self, token: SecretStr | None) -> None:
        self._token = token

    async def get_access_token(self) -> str:
        if self._token is None:
            raise HmrcAuthError("No HMRC access token available.")
        return self._token.get_secret_value()


class HmrcAuthError(Exception):
    """We could not obtain a token; no request was sent."""


class HmrcApiError(Exception):
    """HMRC answered with a non-success status."""

    def __init__(self, status_code: int, code: str, message: str) -> None:
        super().__init__(f"HMRC {status_code} {code}: {message}")
        self.status_code = status_code
        self.code = code
        self.message = message


class HmrcClient:
    def __init__(
        self,
        http: httpx.AsyncClient,
        tokens: TokenProvider,
        *,
        test_scenario: str | None = None,
        fraud_headers: FraudHeaderProvider | None = None,
    ) -> None:
        # ``http`` must already have base_url set to the sandbox (see server lifespan).
        self._http = http
        self._tokens = tokens
        self._test_scenario = test_scenario
        # None until SystemContextCollector is written; HMRC requires these on every
        # call, so submissions must not ship without them.
        self._fraud_headers = fraud_headers

    async def list_businesses(self, nino: str) -> ListBusinessesResponse:
        body = await self._get(
            f"/individuals/business/details/{nino}/list",
            accept=BUSINESS_DETAILS_ACCEPT,
        )
        return ListBusinessesResponse.model_validate(body)

    async def get_obligations(
        self,
        nino: str,
        *,
        type_of_business: TypeOfBusiness | None = None,
        business_id: str | None = None,
        from_date: date | None = None,
        to_date: date | None = None,
        status: ObligationStatus | None = None,
    ) -> ObligationsResponse:
        # Enforce HMRC's parameter rules here so the caller gets a clear message
        # instead of a generic 400 from the API.
        if business_id is not None and type_of_business is None:
            raise ValueError("type_of_business is required when business_id is given")
        if (from_date is None) != (to_date is None):
            raise ValueError("from_date and to_date must be given together")
        if from_date is not None and to_date is not None:
            if to_date < from_date:
                raise ValueError("to_date must not be before from_date")
            if (to_date - from_date).days > MAX_OBLIGATION_RANGE_DAYS:
                raise ValueError(
                    f"from_date and to_date can be at most {MAX_OBLIGATION_RANGE_DAYS} days apart"
                )

        params: dict[str, str] = {}
        if type_of_business is not None:
            params["typeOfBusiness"] = type_of_business.value
        if business_id is not None:
            params["businessId"] = business_id
        if from_date is not None and to_date is not None:
            params["fromDate"] = from_date.isoformat()
            params["toDate"] = to_date.isoformat()
        if status is not None:
            params["status"] = status.value

        body = await self._get(
            f"/obligations/details/{nino}/income-and-expenditure",
            accept=OBLIGATIONS_ACCEPT,
            params=params,
        )
        return ObligationsResponse.model_validate(body)

    async def _get(self, path: str, *, accept: str, params: dict[str, str] | None = None) -> object:
        headers = {
            "Accept": accept,
            "Authorization": f"Bearer {await self._tokens.get_access_token()}",
        }
        if self._test_scenario:
            headers["Gov-Test-Scenario"] = self._test_scenario
        if self._fraud_headers is not None:
            # Built fresh per request: local IPs and their timestamp must be current.
            headers.update(self._fraud_headers.headers())

        response = await self._http.get(path, headers=headers, params=params)
        if response.is_success:
            return response.json()
        raise _to_error(response)


def _to_error(response: httpx.Response) -> HmrcApiError:
    try:
        body = response.json()
        code = str(body.get("code", "UNKNOWN"))
        message = str(body.get("message", response.reason_phrase))
    except ValueError:  # body was not JSON
        code, message = "UNKNOWN", response.reason_phrase
    return HmrcApiError(response.status_code, code, message)
