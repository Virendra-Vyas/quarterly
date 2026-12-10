"""Create HMRC sandbox test users (Create Test User API 1.0).

A test user is a fake taxpayer that HMRC's sandbox recognises: it has a NINO, an
MTD Income Tax ID, and a user ID + password for signing in on HMRC's sandbox
sign-in page. Unused test users are deleted after about 90 days.
"""

from __future__ import annotations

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
