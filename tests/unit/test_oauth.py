import asyncio
from collections.abc import AsyncIterator
from datetime import UTC, datetime, timedelta
from pathlib import Path
from urllib.parse import parse_qs, urlparse

import httpx
import pytest
import respx
from pydantic import SecretStr

from mtd_mcp.hmrc_client import HmrcAuthError
from mtd_mcp.oauth import (
    USER_TOKENS,
    OAuthClient,
    OAuthError,
    RefreshingTokenProvider,
    build_authorize_url,
    new_pkce_pair,
)
from mtd_mcp.token_store import EncryptedStore, TokenSet, new_key

from .conftest import BASE_URL

pytestmark = pytest.mark.anyio


@pytest.fixture
async def oauth(hmrc_mock: respx.MockRouter) -> AsyncIterator[OAuthClient]:
    async with httpx.AsyncClient(base_url=BASE_URL) as http:
        yield OAuthClient(http, client_id="cid", client_secret=SecretStr("csecret"))


@pytest.fixture
def store(tmp_path: Path) -> EncryptedStore:
    return EncryptedStore(tmp_path, SecretStr(new_key()))


def token_response(access: str, refresh: str) -> dict[str, object]:
    return {
        "access_token": access,
        "refresh_token": refresh,
        "expires_in": 14400,
        "scope": "read:self-assessment write:self-assessment",
        "token_type": "bearer",
    }


def saved(store: EncryptedStore, *, expires_in: timedelta) -> None:
    store.save(
        USER_TOKENS,
        TokenSet(
            access_token=SecretStr("old-access"),
            refresh_token=SecretStr("old-refresh"),
            expires_at=datetime.now(UTC) + expires_in,
            scope="read:self-assessment",
        ),
    )


# --- PKCE and the authorize URL -------------------------------------------


def test_pkce_matches_rfc7636_example(monkeypatch: pytest.MonkeyPatch) -> None:
    # RFC 7636 Appendix B publishes this verifier and its S256 challenge
    # (https://www.rfc-editor.org/rfc/rfc7636#appendix-B).
    verifier = "dBjftJeZ4CVP-mB92K27uhbUJU1p1r_wW1gFWFOEjXk"
    monkeypatch.setattr("mtd_mcp.oauth.secrets.token_urlsafe", lambda _n: verifier)

    _, challenge = new_pkce_pair()

    assert challenge == "E9Melhoa2OwvFrEMTJguCHaoeK1t8URWbuGJSstw-cM"


def test_authorize_url_has_pkce_state_and_both_scopes() -> None:
    url = build_authorize_url(
        client_id="cid",
        redirect_uri="http://localhost:8765/callback",
        state="s1",
        code_challenge="c1",
    )
    parsed = urlparse(url)
    q = {k: v[0] for k, v in parse_qs(parsed.query).items()}

    assert parsed.netloc == "test-www.tax.service.gov.uk"  # sandbox sign-in host
    assert q["scope"] == "read:self-assessment write:self-assessment"
    assert (q["state"], q["code_challenge"], q["code_challenge_method"]) == ("s1", "c1", "S256")


# --- Token endpoint --------------------------------------------------------


async def test_exchange_code_posts_form_with_verifier(
    oauth: OAuthClient, hmrc_mock: respx.MockRouter
) -> None:
    route = hmrc_mock.post("/oauth/token").respond(json=token_response("a1", "r1"))

    tokens = await oauth.exchange_code(
        code="c", redirect_uri="http://localhost/cb", code_verifier="v"
    )

    form = parse_qs(route.calls.last.request.content.decode())
    assert form["grant_type"] == ["authorization_code"]
    assert form["code_verifier"] == ["v"]
    assert form["client_secret"] == ["csecret"]
    assert tokens.refresh_token.get_secret_value() == "r1"
    assert tokens.expires_at > datetime.now(UTC) + timedelta(hours=3)


async def test_application_token_uses_client_credentials(
    oauth: OAuthClient, hmrc_mock: respx.MockRouter
) -> None:
    route = hmrc_mock.post("/oauth/token").respond(
        json={"access_token": "app", "expires_in": 14400}
    )

    assert await oauth.application_token() == "app"
    assert parse_qs(route.calls.last.request.content.decode())["grant_type"] == [
        "client_credentials"
    ]


async def test_token_error_does_not_leak_client_secret(
    oauth: OAuthClient, hmrc_mock: respx.MockRouter
) -> None:
    hmrc_mock.post("/oauth/token").respond(
        400, json={"error": "invalid_grant", "error_description": "code expired"}
    )

    with pytest.raises(OAuthError) as info:
        await oauth.exchange_code(code="c", redirect_uri="x", code_verifier="v")

    assert "code expired" in str(info.value)
    assert "csecret" not in str(info.value)
    assert isinstance(info.value, HmrcAuthError)  # so the MCP server reports it to the model


# --- RefreshingTokenProvider ----------------------------------------------


async def test_fresh_token_is_used_without_refreshing(
    oauth: OAuthClient, store: EncryptedStore, hmrc_mock: respx.MockRouter
) -> None:
    saved(store, expires_in=timedelta(hours=2))

    assert await RefreshingTokenProvider(store, oauth).get_access_token() == "old-access"
    assert not hmrc_mock.calls


async def test_expiring_token_is_refreshed_and_new_pair_saved(
    oauth: OAuthClient, store: EncryptedStore, hmrc_mock: respx.MockRouter
) -> None:
    saved(store, expires_in=timedelta(minutes=1))
    route = hmrc_mock.post("/oauth/token").respond(json=token_response("new-access", "new-refresh"))

    token = await RefreshingTokenProvider(store, oauth).get_access_token()

    assert token == "new-access"
    form = parse_qs(route.calls.last.request.content.decode())
    assert form["refresh_token"] == ["old-refresh"]
    stored = store.load(USER_TOKENS, TokenSet)
    assert stored is not None
    # Refresh tokens are single-use: the new one must be persisted.
    assert stored.refresh_token.get_secret_value() == "new-refresh"


async def test_concurrent_calls_refresh_only_once(
    oauth: OAuthClient, store: EncryptedStore, hmrc_mock: respx.MockRouter
) -> None:
    saved(store, expires_in=timedelta(minutes=1))
    route = hmrc_mock.post("/oauth/token").respond(json=token_response("new-access", "new-refresh"))
    provider = RefreshingTokenProvider(store, oauth)

    results = await asyncio.gather(*(provider.get_access_token() for _ in range(5)))

    assert set(results) == {"new-access"}
    assert route.call_count == 1  # a second refresh would have used a spent token


async def test_not_signed_in_says_how_to_sign_in(oauth: OAuthClient, store: EncryptedStore) -> None:
    with pytest.raises(OAuthError, match="quarterly-auth login"):
        await RefreshingTokenProvider(store, oauth).get_access_token()
