"""OAuth 2.0 against the HMRC sandbox.

Two kinds of token (see docs/HMRC_API_NOTES.md):
- **application-restricted** (client credentials): for Create Test User and the
  fraud-header validator. No user involved.
- **user-restricted** (authorization code + PKCE): for the taxpayer's own data.
  The user signs in on HMRC's page in their browser; we only ever see the
  one-time ``code`` that HMRC redirects back with.

HMRC refresh tokens are single-use: every refresh returns a new refresh token,
and the old one stops working. ``RefreshingTokenProvider`` saves the new pair
before returning, so a crash cannot leave us holding a dead refresh token.
"""

from __future__ import annotations

import asyncio
import base64
import hashlib
import secrets
from datetime import UTC, datetime, timedelta
from urllib.parse import urlencode

import httpx
from pydantic import BaseModel, SecretStr

from mtd_mcp.hmrc_client import HmrcAuthError
from mtd_mcp.token_store import EncryptedStore, TokenSet

SANDBOX_AUTHORIZE_URL = "https://test-www.tax.service.gov.uk/oauth/authorize"
# A URL path, not a secret (bandit S105 matches the word "TOKEN").
# On the API host; the guide wins over the OAS refreshUrl.
TOKEN_PATH = "/oauth/token"  # noqa: S105
USER_SCOPES = "read:self-assessment write:self-assessment"
USER_TOKENS = "user-tokens"  # EncryptedStore file name

# Refresh a little early so a token cannot expire between our check and HMRC's.
REFRESH_MARGIN = timedelta(minutes=5)


class OAuthError(HmrcAuthError):
    """Sign-in or token problem. Subclasses HmrcAuthError so the server reports it to the model."""


class _TokenResponse(BaseModel):
    """HMRC's token endpoint response (only the fields we use)."""

    access_token: str
    expires_in: int
    refresh_token: str | None = None
    scope: str = ""


# --- PKCE (RFC 7636) -------------------------------------------------------


def new_pkce_pair() -> tuple[str, str]:
    """Return (code_verifier, code_challenge) using the S256 method.

    The verifier stays with us; only its SHA-256 hash goes in the browser URL.
    A stolen ``code`` is useless without the verifier.
    """
    verifier = secrets.token_urlsafe(64)  # 86 chars, within RFC's 43-128
    digest = hashlib.sha256(verifier.encode("ascii")).digest()
    challenge = base64.urlsafe_b64encode(digest).rstrip(b"=").decode("ascii")
    return verifier, challenge


def build_authorize_url(
    *, client_id: str, redirect_uri: str, state: str, code_challenge: str
) -> str:
    query = urlencode(
        {
            "response_type": "code",
            "client_id": client_id,
            "scope": USER_SCOPES,
            "redirect_uri": redirect_uri,
            "state": state,
            "code_challenge": code_challenge,
            "code_challenge_method": "S256",
        }
    )
    return f"{SANDBOX_AUTHORIZE_URL}?{query}"


# --- Token endpoint calls --------------------------------------------------


class OAuthClient:
    def __init__(
        self, http: httpx.AsyncClient, *, client_id: str, client_secret: SecretStr
    ) -> None:
        self._http = http  # base_url = sandbox API host
        self._client_id = client_id
        self._client_secret = client_secret

    async def application_token(self) -> str:
        body = await self._post({"grant_type": "client_credentials"})
        return body.access_token

    async def exchange_code(self, *, code: str, redirect_uri: str, code_verifier: str) -> TokenSet:
        body = await self._post(
            {
                "grant_type": "authorization_code",
                "code": code,
                "redirect_uri": redirect_uri,
                "code_verifier": code_verifier,
            }
        )
        return _to_token_set(body)

    async def refresh(self, tokens: TokenSet) -> TokenSet:
        body = await self._post(
            {
                "grant_type": "refresh_token",
                "refresh_token": tokens.refresh_token.get_secret_value(),
            }
        )
        return _to_token_set(body)

    async def _post(self, form: dict[str, str]) -> _TokenResponse:
        form = {
            **form,
            "client_id": self._client_id,
            "client_secret": self._client_secret.get_secret_value(),
        }
        response = await self._http.post(TOKEN_PATH, data=form)  # data= sends form-encoded
        if not response.is_success:
            # Never include the request (it holds the client secret) in the message.
            raise OAuthError(
                f"HMRC token endpoint returned {response.status_code}: {_error_text(response)}"
            )
        return _TokenResponse.model_validate(response.json())


def _to_token_set(body: _TokenResponse) -> TokenSet:
    if body.refresh_token is None:
        raise OAuthError("HMRC did not return a refresh token for a user-restricted grant")
    return TokenSet(
        access_token=SecretStr(body.access_token),
        refresh_token=SecretStr(body.refresh_token),
        expires_at=datetime.now(UTC) + timedelta(seconds=body.expires_in),
        scope=body.scope,
    )


def _error_text(response: httpx.Response) -> str:
    try:
        body = response.json()
    except ValueError:
        return response.reason_phrase
    # OAuth errors use error/error_description; HMRC API errors use code/message.
    return str(body.get("error_description") or body.get("message") or body.get("error") or body)


# --- TokenProvider for HmrcClient -----------------------------------------


class RefreshingTokenProvider:
    """Hands out a valid user access token, refreshing and re-saving as needed."""

    def __init__(self, store: EncryptedStore, oauth: OAuthClient) -> None:
        self._store = store
        self._oauth = oauth
        # Two tool calls at once must not both refresh: the second would use a
        # refresh token the first had already spent.
        self._lock = asyncio.Lock()

    async def get_access_token(self) -> str:
        async with self._lock:
            tokens = self._store.load(USER_TOKENS, TokenSet)
            if tokens is None:
                raise OAuthError(
                    "Not signed in to the HMRC sandbox. Run `uv run quarterly-auth login`."
                )
            if tokens.expires_within(REFRESH_MARGIN):
                tokens = await self._oauth.refresh(tokens)
                self._store.save(
                    USER_TOKENS, tokens
                )  # save before use: old refresh token is now dead
            return tokens.access_token.get_secret_value()
