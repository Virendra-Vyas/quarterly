"""HMRC fraud prevention headers for the DESKTOP_APP_DIRECT connection method.

HMRC requires these headers on every MTD API call. Spec:
https://developer.service.hmrc.gov.uk/guides/fraud-prevention/connection-method/desktop-app-direct/
(checked 10 December 2026; 14 headers).

The module is split in two on purpose:

1. ``ClientContext`` + ``build_headers``: turn facts about the device into header
   strings. Pure functions, no I/O, fully unit-tested. Encoding rules live here.
2. ``ContextCollector``: *where the facts come from* (device ID file, network
   interfaces, screens, OS user). That is platform-specific and is the part
   Virendra writes; ``SystemContextCollector`` below is a stub until then.

Encoding rules (HMRC "getting it right" guide):
- US-ASCII only; anything else percent-encoded (RFC 3986).
- Key-value: ``k1=v1&k2=v2``. Keys and values are encoded; ``=`` and ``&`` are not.
- Lists: ``a,b``. Each item is encoded; ``,`` is not. Items must not be empty.
- Never send placeholders such as ``null``/``undefined``. Missing data is only
  allowed after agreeing it with HMRC, so ``build_headers`` refuses empty lists
  rather than inventing a value.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from typing import Literal, Protocol
from urllib.parse import quote

import httpx
from pydantic import BaseModel, ConfigDict

CONNECTION_METHOD = "DESKTOP_APP_DIRECT"
VALIDATE_PATH = "/test/fraud-prevention-headers/validate"
VALIDATOR_ACCEPT = "application/vnd.hmrc.1.0+json"

MfaType = Literal["TOTP", "AUTH_CODE", "OTHER"]


@dataclass(frozen=True)
class Screen:
    width: int
    height: int
    scaling_factor: float
    colour_depth: int


@dataclass(frozen=True)
class MultiFactor:
    type: MfaType
    timestamp: datetime  # when the factor was used; must be timezone-aware
    unique_reference: str  # salted hash identifying the factor, never the secret


@dataclass(frozen=True)
class ClientContext:
    """Everything needed to build the headers for one request.

    Collect it immediately before each request: local IPs and their timestamp
    must describe the moment of the call.
    """

    device_id: str  # persistent UUID, generated once per install
    local_ips: Sequence[str]
    local_ips_timestamp: datetime
    mac_addresses: Sequence[str]
    screens: Sequence[Screen]
    window_width: int
    window_height: int
    utc_offset: timedelta
    os_family: str
    os_version: str
    device_manufacturer: str
    device_model: str
    os_user: str
    # App-level sign-in identifiers, e.g. {"quarterly": "local-user-1"}.
    app_user_ids: Mapping[str, str] = field(default_factory=dict)
    multi_factor: Sequence[MultiFactor] = ()
    # software name -> hashed licence value; Quarterly itself has no licence.
    license_ids: Mapping[str, str] = field(default_factory=dict)


@dataclass(frozen=True)
class Vendor:
    product_name: str = "Quarterly"
    versions: Mapping[str, str] = field(default_factory=lambda: {"quarterly": "0.1.0"})


class MissingFraudDataError(ValueError):
    """A required value is empty. HMRC forbids placeholders, so we stop instead."""


# --- encoding helpers ------------------------------------------------------


def _enc(value: str) -> str:
    # safe="" so "/", ":", "=", "&" and "," inside a value are all encoded.
    return quote(value, safe="")


def encode_kv(pairs: Mapping[str, str]) -> str:
    return "&".join(f"{_enc(k)}={_enc(v)}" for k, v in pairs.items())


def encode_list(items: Sequence[str], *, header: str) -> str:
    if not items or any(not item for item in items):
        raise MissingFraudDataError(f"{header} needs at least one non-empty value")
    return ",".join(_enc(item) for item in items)


def format_timestamp_ms(moment: datetime) -> str:
    """``yyyy-MM-ddThh:mm:ss.sssZ`` in UTC, milliseconds always present."""
    utc = _as_utc(moment)
    return utc.strftime("%Y-%m-%dT%H:%M:%S.") + f"{utc.microsecond // 1000:03d}Z"


def format_utc_offset(offset: timedelta) -> str:
    """``UTC+01:00`` / ``UTC-01:15``."""
    minutes = int(offset.total_seconds() // 60)
    sign = "+" if minutes >= 0 else "-"
    hours, mins = divmod(abs(minutes), 60)
    return f"UTC{sign}{hours:02d}:{mins:02d}"


def _as_utc(moment: datetime) -> datetime:
    if moment.tzinfo is None:
        raise ValueError("timestamps must be timezone-aware")
    return moment.astimezone(UTC)


def _format_number(value: float) -> str:
    # 1.0 -> "1", 1.25 -> "1.25", matching HMRC's examples.
    return f"{value:g}"


# --- the headers -----------------------------------------------------------


def build_headers(context: ClientContext, vendor: Vendor | None = None) -> dict[str, str]:
    """Return the 14 DESKTOP_APP_DIRECT headers for one request."""
    vendor = vendor or Vendor()
    headers = {
        "Gov-Client-Connection-Method": CONNECTION_METHOD,
        "Gov-Client-Device-ID": _required(context.device_id, "Gov-Client-Device-ID"),
        "Gov-Client-Local-IPs": encode_list(context.local_ips, header="Gov-Client-Local-IPs"),
        "Gov-Client-Local-IPs-Timestamp": format_timestamp_ms(context.local_ips_timestamp),
        "Gov-Client-MAC-Addresses": encode_list(
            context.mac_addresses, header="Gov-Client-MAC-Addresses"
        ),
        "Gov-Client-Multi-Factor": ",".join(
            encode_kv(
                {
                    "type": mfa.type,
                    "timestamp": _as_utc(mfa.timestamp).strftime("%Y-%m-%dT%H:%MZ"),
                    "unique-reference": mfa.unique_reference,
                }
            )
            for mfa in context.multi_factor
        ),
        "Gov-Client-Screens": _screens(context.screens),
        "Gov-Client-Timezone": format_utc_offset(context.utc_offset),
        "Gov-Client-User-Agent": encode_kv(
            {
                "os-family": context.os_family,
                "os-version": context.os_version,
                "device-manufacturer": context.device_manufacturer,
                "device-model": context.device_model,
            }
        ),
        "Gov-Client-User-IDs": encode_kv(
            {"os": _required(context.os_user, "os user"), **context.app_user_ids}
        ),
        "Gov-Client-Window-Size": encode_kv(
            {"width": str(context.window_width), "height": str(context.window_height)}
        ),
        "Gov-Vendor-License-IDs": encode_kv(context.license_ids),
        "Gov-Vendor-Product-Name": _enc(vendor.product_name),
        "Gov-Vendor-Version": encode_kv(vendor.versions),
    }
    return headers


def _screens(screens: Sequence[Screen]) -> str:
    if not screens:
        raise MissingFraudDataError("Gov-Client-Screens needs at least one screen")
    return ",".join(
        encode_kv(
            {
                "width": str(s.width),
                "height": str(s.height),
                "scaling-factor": _format_number(s.scaling_factor),
                "colour-depth": str(s.colour_depth),
            }
        )
        for s in screens
    )


def _required(value: str, name: str) -> str:
    if not value:
        raise MissingFraudDataError(f"{name} is empty")
    return value


# --- where the facts come from ---------------------------------------------


class ContextCollector(Protocol):
    def collect(self) -> ClientContext: ...


class SystemContextCollector:
    """Reads the real device. NOT IMPLEMENTED YET: Virendra's part.

    To do, per the HMRC spec:
    - device_id: create a UUID4 once, store it under the token dir, reuse forever
      (regenerate only if the user deletes it).
    - local_ips + timestamp: all local IPv4/IPv6 addresses, read just before the call.
    - mac_addresses: from the network interfaces.
    - screens / window size: a CLI has no window; decide and document what to send.
    - utc_offset, os_family/version, manufacturer/model, os_user.
    """

    def collect(self) -> ClientContext:
        raise NotImplementedError("SystemContextCollector is not written yet")


class FraudHeaderProvider:
    """What HmrcClient calls: collect fresh context, then build the headers."""

    def __init__(self, collector: ContextCollector, vendor: Vendor | None = None) -> None:
        self._collector = collector
        self._vendor = vendor or Vendor()

    def headers(self) -> dict[str, str]:
        return build_headers(self._collector.collect(), self._vendor)


# --- HMRC's Test Fraud Prevention Headers API ------------------------------


class ValidationMessage(BaseModel):
    model_config = ConfigDict(extra="allow")

    code: str
    message: str
    headers: list[str] = []


class ValidationResult(BaseModel):
    """Response of GET /test/fraud-prevention-headers/validate.

    Shape confirmed live on 2026-12-10 (spec version 3.3). ``extra="allow"`` keeps
    fields such as ``specVersion`` rather than dropping them.
    """

    model_config = ConfigDict(extra="allow")

    code: str  # VALID_HEADERS | INVALID_HEADERS | POTENTIALLY_INVALID_HEADERS
    message: str | None = None
    errors: list[ValidationMessage] = []
    warnings: list[ValidationMessage] = []

    @property
    def is_valid(self) -> bool:
        return self.code == "VALID_HEADERS"


async def validate_headers(
    http: httpx.AsyncClient, application_token: str, headers: Mapping[str, str]
) -> ValidationResult:
    """Ask the sandbox validator what it thinks of ``headers`` (app-restricted)."""
    response = await http.get(
        VALIDATE_PATH,
        headers={
            **headers,
            "Accept": VALIDATOR_ACCEPT,
            "Authorization": f"Bearer {application_token}",
        },
    )
    # Observed live 2026-12-10: the verdict is in the body; invalid headers still
    # get 200. Any other status (401, 5xx) is a real failure.
    response.raise_for_status()
    return ValidationResult.model_validate(response.json())
