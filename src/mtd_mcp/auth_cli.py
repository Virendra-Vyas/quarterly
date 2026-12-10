"""`quarterly-auth`: set up sandbox access from the terminal.

    uv run quarterly-auth new-key            # print a token-encryption key for .env
    uv run quarterly-auth create-test-user   # make a fake MTD taxpayer in the sandbox
    uv run quarterly-auth login              # sign in as that user in your browser
    uv run quarterly-auth status             # what is stored (never prints secrets)
    uv run quarterly-auth create-business    # add a synthetic self-employment business

argparse (standard library) keeps the CLI dependency-free and easy to read.
"""

from __future__ import annotations

import argparse
import asyncio
import secrets
import sys
import threading
import webbrowser
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from datetime import UTC, datetime

import httpx

from mtd_mcp.callback_server import CallbackListener
from mtd_mcp.config import Settings, load_settings
from mtd_mcp.oauth import (
    USER_TOKENS,
    OAuthClient,
    RefreshingTokenProvider,
    build_authorize_url,
    new_pkce_pair,
)
from mtd_mcp.test_support import (
    TEST_USER,
    TestUser,
    create_business,
    create_individual,
    self_employment_business_body,
)
from mtd_mcp.token_store import EncryptedStore, TokenSet, new_key


@asynccontextmanager
async def sandbox_http(settings: Settings) -> AsyncIterator[httpx.AsyncClient]:
    async with httpx.AsyncClient(
        base_url=str(settings.base_url), timeout=settings.request_timeout_seconds
    ) as http:
        yield http


def oauth_client(http: httpx.AsyncClient, settings: Settings) -> OAuthClient:
    return OAuthClient(http, client_id=settings.client_id, client_secret=settings.client_secret)


async def create_test_user(settings: Settings) -> None:
    store = EncryptedStore(settings.token_dir, settings.token_key)
    async with sandbox_http(settings) as http:
        app_token = await oauth_client(http, settings).application_token()
        user = await create_individual(http, app_token)
    store.save(TEST_USER, user)
    # Printing the password to *your* terminal is deliberate: you type it into
    # HMRC's sandbox sign-in page. It is a throwaway sandbox credential.
    print("Created sandbox test user (saved encrypted):")
    print(f"  User ID:  {user.user_id}")
    print(f"  Password: {user.password.get_secret_value()}")
    print(f"  NINO:     {user.nino}")
    print(f"  MTD IT ID: {user.mtd_it_id}")
    print("Next: uv run quarterly-auth login")


async def create_test_business(
    settings: Settings, trading_name: str, trading_type: str, tax_year_start: int
) -> None:
    store = EncryptedStore(settings.token_dir, settings.token_key)
    user = store.load(TEST_USER, TestUser)
    if user is None:
        raise RuntimeError(
            "No test user stored. Run `uv run quarterly-auth create-test-user` first."
        )
    body = self_employment_business_body(
        trading_name=trading_name, trading_type=trading_type, tax_year_start=tax_year_start
    )
    async with sandbox_http(settings) as http:
        # Test Support is user-restricted: it needs the signed-in user's token.
        token = await RefreshingTokenProvider(
            store, oauth_client(http, settings)
        ).get_access_token()
        business_id = await create_business(http, token, user.nino, body)
    print(f"Created self-employment business {business_id} ({trading_name}) for NINO {user.nino}.")
    print("HMRC purges sandbox test businesses after 7 days.")


async def login(settings: Settings) -> None:
    store = EncryptedStore(settings.token_dir, settings.token_key)
    verifier, challenge = new_pkce_pair()
    state = secrets.token_urlsafe(32)
    url = build_authorize_url(
        client_id=settings.client_id,
        redirect_uri=settings.redirect_uri,
        state=state,
        code_challenge=challenge,
    )
    user = store.load(TEST_USER, TestUser)
    if user is not None:
        print(f"Sign in as test user {user.user_id} (password: see create-test-user output).")
    # Bind the callback socket *before* opening the browser: a signed-in browser can
    # redirect at once, and some browser launchers block until the browser exits.
    with CallbackListener(settings.redirect_uri, state) as listener:
        print(f"Opening your browser. If it does not open, visit:\n  {url}")
        # Daemon thread: a blocking launcher must not hold up the login, or the exit.
        threading.Thread(target=webbrowser.open, args=(url,), daemon=True).start()
        # wait_for_code blocks on the socket, so run it off the event loop.
        code = await asyncio.to_thread(listener.wait_for_code)

    async with sandbox_http(settings) as http:
        tokens = await oauth_client(http, settings).exchange_code(
            code=code, redirect_uri=settings.redirect_uri, code_verifier=verifier
        )
    store.save(USER_TOKENS, tokens)
    print(
        f"Signed in. Token valid until {tokens.expires_at:%H:%M UTC}; it refreshes automatically."
    )


def status(settings: Settings) -> None:
    store = EncryptedStore(settings.token_dir, settings.token_key)
    user = store.load(TEST_USER, TestUser)
    tokens = store.load(USER_TOKENS, TokenSet)
    print(f"Test user:  {f'{user.user_id} (NINO {user.nino})' if user else 'none'}")
    if tokens is None:
        print("Signed in:  no")
    else:
        state = "expired (will refresh)" if tokens.expires_at < datetime.now(UTC) else "valid"
        print(f"Signed in:  yes, access token {state}, scopes: {tokens.scope}")


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="quarterly-auth", description=__doc__.splitlines()[0])
    sub = parser.add_subparsers(dest="command", required=True)
    for name, help_text in [
        ("new-key", "print a new HMRC_TOKEN_KEY for .env"),
        ("create-test-user", "create a sandbox test user with MTD Income Tax"),
        ("login", "sign in to the HMRC sandbox in your browser"),
        ("status", "show what is stored, without secrets"),
    ]:
        sub.add_parser(name, help=help_text)
    biz = sub.add_parser("create-business", help="add a synthetic self-employment business")
    biz.add_argument("--trading-name", default="Quarterly Test Plumbing")
    biz.add_argument("--trading-type", default="Plumbing")
    biz.add_argument("--tax-year-start", type=int, default=2026, help="e.g. 2026 for 2026-27")
    args = parser.parse_args(argv)

    if args.command == "new-key":
        print(f"HMRC_TOKEN_KEY={new_key()}")
        return 0

    try:
        settings = load_settings()
        if args.command == "create-test-user":
            asyncio.run(create_test_user(settings))
        elif args.command == "create-business":
            asyncio.run(
                create_test_business(
                    settings, args.trading_name, args.trading_type, args.tax_year_start
                )
            )
        elif args.command == "login":
            asyncio.run(login(settings))
        else:
            status(settings)
    except Exception as e:
        print(f"Error: {e}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
