"""Create HMRC sandbox test users (Create Test User API 1.0).

A test user is a fake taxpayer that HMRC's sandbox recognises: it has a NINO, an
MTD Income Tax ID, and a user ID + password for signing in on HMRC's sandbox
sign-in page. Unused test users are deleted after about 90 days.
"""

from __future__ import annotations

from datetime import date

import httpx
from pydantic import ConfigDict, SecretStr
from pydantic.alias_generators import to_camel

from mtd_mcp.token_store import StoredModel

CREATE_INDIVIDUAL_PATH = "/create-test-user/individuals"
# Not stated in HMRC's spec; confirmed working against the sandbox on 2026-12-10.
CREATE_TEST_USER_ACCEPT = "application/vnd.hmrc.1.0+json"
SERVICES = ["national-insurance", "self-assessment", "mtd-income-tax"]
TEST_USER = "test-user"  # EncryptedStore file name


class TestUser(StoredModel):
    model_config = ConfigDict(alias_generator=to_camel, populate_by_name=True)
    __test__ = False  # tell pytest this is not a test class despite the name

    user_id: str
    password: SecretStr
    user_full_name: str
    nino: str
    mtd_it_id: str
    sa_utr: str | None = None


class TestSupportError(Exception):
    __test__ = False


async def create_individual(http: httpx.AsyncClient, application_token: str) -> TestUser:
    response = await http.post(
        CREATE_INDIVIDUAL_PATH,
        json={"serviceNames": SERVICES},
        headers={
            "Accept": CREATE_TEST_USER_ACCEPT,
            "Authorization": f"Bearer {application_token}",
        },
    )
    if response.status_code != httpx.codes.CREATED:
        raise TestSupportError(
            f"Create Test User returned {response.status_code}: {response.text[:300]}"
        )
    return TestUser.model_validate(response.json())


# --- Self Assessment Test Support API 1.0 (user-restricted) ----------------

TEST_SUPPORT_ACCEPT = "application/vnd.hmrc.1.0+json"


def tax_year_bounds(start_year: int) -> tuple[date, date]:
    """UK tax year starting in ``start_year``: 6 April to 5 April the next year."""
    return date(start_year, 4, 6), date(start_year + 1, 4, 5)


def self_employment_business_body(
    *, trading_name: str, trading_type: str, tax_year_start: int
) -> dict[str, object]:
    """Request body for a synthetic, non-latent self-employment business.

    - No ``latencyDetails`` and a commencement date years in the past, so the
      business is *not* in latency: Obligations does not return latent businesses.
    - One accounting period covering a full tax year, as MTD requires.
    - Address is obviously fictional; the postcode is HMRC's own spec example.
    """
    start, end = tax_year_bounds(tax_year_start)
    return {
        "typeOfBusiness": "self-employment",
        "tradingName": trading_name,
        "tradingType": trading_type,
        "commencementDate": "2020-04-06",
        "firstAccountingPeriodStartDate": start.isoformat(),
        "firstAccountingPeriodEndDate": end.isoformat(),
        "accountingType": "CASH",
        "businessAddressLineOne": "1 Example Street",
        "businessAddressPostcode": "M1 1AG",
        "businessAddressCountryCode": "GB",
    }


async def create_business(
    http: httpx.AsyncClient, user_token: str, nino: str, body: dict[str, object]
) -> str:
    """Create a sandbox test business; returns its businessId. Purged by HMRC after 7 days."""
    response = await http.post(
        f"/individuals/self-assessment-test-support/business/{nino}",
        json=body,
        headers={"Accept": TEST_SUPPORT_ACCEPT, "Authorization": f"Bearer {user_token}"},
    )
    if response.status_code != httpx.codes.CREATED:
        raise TestSupportError(
            f"Create Test Business returned {response.status_code}: {response.text[:300]}"
        )
    return str(response.json()["businessId"])
