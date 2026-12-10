"""Fraud prevention headers. Expected strings are HMRC's own examples where possible
(DESKTOP_APP_DIRECT guide, checked 10 December 2026). All values are synthetic."""

from dataclasses import replace
from datetime import UTC, datetime, timedelta

import httpx
import pytest
import respx
from pydantic import SecretStr

from mtd_mcp.fraud_headers import (
    VALIDATE_PATH,
    ClientContext,
    FraudHeaderProvider,
    MissingFraudDataError,
    MultiFactor,
    Screen,
    SystemContextCollector,
    Vendor,
    build_headers,
    encode_list,
    format_timestamp_ms,
    format_utc_offset,
    validate_headers,
)
from mtd_mcp.hmrc_client import HmrcClient, StaticTokenProvider

from .conftest import BASE_URL, NINO

pytestmark = pytest.mark.anyio

CONTEXT = ClientContext(
    device_id="beec798b-b366-47fa-b1f8-92cede14a1ce",
    local_ips=("10.1.2.3", "fc00::"),
    local_ips_timestamp=datetime(2020, 9, 21, 14, 30, 5, 123000, tzinfo=UTC),
    mac_addresses=("ea:43:1a:5d:21:45", "10:12:cc:fa:aa:32"),
    screens=(Screen(1920, 1080, 1, 16), Screen(3000, 2000, 1.25, 16)),
    window_width=1256,
    window_height=803,
    utc_offset=timedelta(hours=1),
    os_family="Windows",
    os_version="Server 2012",
    device_manufacturer="Dell Inc.",
    device_model="OptiPlex 980",
    os_user="domain\\alice",
    app_user_ids={"my-application": "alice123"},
)
VENDOR = Vendor(product_name="Product Name", versions={"my-application": "1.6.0"})

EXPECTED_HEADER_NAMES = {
    "Gov-Client-Connection-Method",
    "Gov-Client-Device-ID",
    "Gov-Client-Local-IPs",
    "Gov-Client-Local-IPs-Timestamp",
    "Gov-Client-MAC-Addresses",
    "Gov-Client-Multi-Factor",
    "Gov-Client-Screens",
    "Gov-Client-Timezone",
    "Gov-Client-User-Agent",
    "Gov-Client-User-IDs",
    "Gov-Client-Window-Size",
    "Gov-Vendor-License-IDs",
    "Gov-Vendor-Product-Name",
    "Gov-Vendor-Version",
}


class FixedCollector:
    def __init__(self, context: ClientContext) -> None:
        self.context = context
        self.calls = 0

    def collect(self) -> ClientContext:
        self.calls += 1
        return self.context


def test_builds_all_fourteen_desktop_headers() -> None:
    assert set(build_headers(CONTEXT, VENDOR)) == EXPECTED_HEADER_NAMES


def test_values_match_hmrc_examples() -> None:
    h = build_headers(CONTEXT, VENDOR)

    assert h["Gov-Client-Connection-Method"] == "DESKTOP_APP_DIRECT"
    assert h["Gov-Client-Device-ID"] == "beec798b-b366-47fa-b1f8-92cede14a1ce"
    assert h["Gov-Client-Local-IPs"] == "10.1.2.3,fc00%3A%3A"
    assert h["Gov-Client-Local-IPs-Timestamp"] == "2020-09-21T14:30:05.123Z"
    assert (
        h["Gov-Client-MAC-Addresses"] == "ea%3A43%3A1a%3A5d%3A21%3A45,10%3A12%3Acc%3Afa%3Aaa%3A32"
    )
    assert h["Gov-Client-Screens"] == (
        "width=1920&height=1080&scaling-factor=1&colour-depth=16,"
        "width=3000&height=2000&scaling-factor=1.25&colour-depth=16"
    )
    assert h["Gov-Client-Timezone"] == "UTC+01:00"
    assert h["Gov-Client-User-Agent"] == (
        "os-family=Windows&os-version=Server%202012"
        "&device-manufacturer=Dell%20Inc.&device-model=OptiPlex%20980"
    )
    assert h["Gov-Client-User-IDs"] == "os=domain%5Calice&my-application=alice123"
    assert h["Gov-Client-Window-Size"] == "width=1256&height=803"
    assert h["Gov-Vendor-Product-Name"] == "Product%20Name"
    assert h["Gov-Vendor-Version"] == "my-application=1.6.0"


def test_multi_factor_matches_hmrc_example() -> None:
    ref = "fc4b5fd6816f75a7c81fc8eaa9499d6a299bd803397166e8c4cf9280b801d62c"
    context = replace(
        CONTEXT,
        multi_factor=(MultiFactor("AUTH_CODE", datetime(2021, 11, 21, 13, 23, tzinfo=UTC), ref),),
    )

    assert build_headers(context, VENDOR)["Gov-Client-Multi-Factor"] == (
        f"type=AUTH_CODE&timestamp=2021-11-21T13%3A23Z&unique-reference={ref}"
    )


def test_timestamps_are_converted_to_utc_with_milliseconds() -> None:
    bst = datetime(2026, 7, 1, 10, 0, 0, tzinfo=UTC).astimezone()  # any aware datetime
    assert format_timestamp_ms(bst) == "2026-07-01T10:00:00.000Z"
    with pytest.raises(ValueError, match="timezone-aware"):
        format_timestamp_ms(datetime(2026, 7, 1, 10, 0))


@pytest.mark.parametrize(
    ("offset", "expected"),
    [
        (timedelta(0), "UTC+00:00"),
        (timedelta(hours=1), "UTC+01:00"),
        (timedelta(hours=-1, minutes=-15), "UTC-01:15"),
        (timedelta(hours=5, minutes=30), "UTC+05:30"),
    ],
)
def test_timezone_format(offset: timedelta, expected: str) -> None:
    assert format_utc_offset(offset) == expected


@pytest.mark.parametrize("items", [(), ("10.0.0.1", "")])
def test_empty_lists_are_refused_not_faked(items: tuple[str, ...]) -> None:
    with pytest.raises(MissingFraudDataError):
        encode_list(items, header="Gov-Client-Local-IPs")


def test_missing_screens_or_device_id_are_refused() -> None:
    with pytest.raises(MissingFraudDataError):
        build_headers(replace(CONTEXT, screens=()))
    with pytest.raises(MissingFraudDataError):
        build_headers(replace(CONTEXT, device_id=""))


def test_system_collector_is_not_written_yet() -> None:
    with pytest.raises(NotImplementedError):
        SystemContextCollector().collect()


async def test_client_sends_fresh_headers_on_every_request(hmrc_mock: respx.MockRouter) -> None:
    route = hmrc_mock.get(f"/individuals/business/details/{NINO}/list").respond(
        json={"listOfBusinesses": []}
    )
    collector = FixedCollector(CONTEXT)
    async with httpx.AsyncClient(base_url=BASE_URL) as http:
        client = HmrcClient(
            http,
            StaticTokenProvider(SecretStr("test-token")),
            fraud_headers=FraudHeaderProvider(collector, VENDOR),
        )
        await client.list_businesses(NINO)
        await client.list_businesses(NINO)

    assert collector.calls == 2
    sent = route.calls.last.request.headers
    assert all(name in sent for name in EXPECTED_HEADER_NAMES)  # case-insensitive lookup
    assert sent["Gov-Client-Connection-Method"] == "DESKTOP_APP_DIRECT"
    assert sent["Authorization"] == "Bearer test-token"


async def test_client_without_provider_sends_no_fraud_headers(
    hmrc_client: HmrcClient, hmrc_mock: respx.MockRouter
) -> None:
    route = hmrc_mock.get(f"/individuals/business/details/{NINO}/list").respond(
        json={"listOfBusinesses": []}
    )
    await hmrc_client.list_businesses(NINO)
    assert not any(k.lower().startswith("gov-client") for k in route.calls.last.request.headers)


@pytest.mark.parametrize("valid", [True, False])
async def test_validate_headers_parses_both_outcomes(
    hmrc_mock: respx.MockRouter, valid: bool
) -> None:
    # HMRC returns 200 for both verdicts (observed live 2026-12-10).
    code = "VALID_HEADERS" if valid else "INVALID_HEADERS"
    route = hmrc_mock.get(VALIDATE_PATH).respond(
        200,
        json={
            "specVersion": "3.3",
            "code": code,
            "message": "x",
            "errors": []
            if valid
            else [{"code": "INVALID_HEADER", "message": "bad", "headers": ["gov-client-timezone"]}],
        },
    )
    async with httpx.AsyncClient(base_url=BASE_URL) as http:
        result = await validate_headers(http, "app-token", build_headers(CONTEXT, VENDOR))

    request = route.calls.last.request
    assert request.headers["Accept"] == "application/vnd.hmrc.1.0+json"
    assert request.headers["Authorization"] == "Bearer app-token"
    assert request.headers["Gov-Client-Timezone"] == "UTC+01:00"
    assert result.is_valid is valid
    assert result.model_extra == {"specVersion": "3.3"}


async def test_validate_headers_raises_on_other_statuses(hmrc_mock: respx.MockRouter) -> None:
    hmrc_mock.get(VALIDATE_PATH).respond(401, json={"code": "INVALID_CREDENTIALS"})
    async with httpx.AsyncClient(base_url=BASE_URL) as http:
        with pytest.raises(httpx.HTTPStatusError):
            await validate_headers(http, "bad", {})
