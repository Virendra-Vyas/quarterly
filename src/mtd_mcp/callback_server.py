"""A one-shot local HTTP server that catches HMRC's OAuth redirect.

After sign-in, HMRC redirects the browser to our redirect_uri with ``?code=...&state=...``.
This server listens on localhost only, accepts that single request, and returns
the code once ``state`` matches. The state check stops a forged redirect (CSRF)
from making us exchange an attacker's code.

Standard library only: it handles one request, so a web framework would be overkill.
"""

from __future__ import annotations

import secrets
import time
from http.server import BaseHTTPRequestHandler, HTTPServer
from urllib.parse import parse_qs, urlparse

LOCAL_HOSTS = {"localhost", "127.0.0.1"}


class CallbackError(Exception):
    pass


class CallbackListener:
    """Binds the loopback socket in ``__init__``, then waits for one redirect.

    Binding up front is the point: the caller creates the listener *before*
    opening the browser, so a fast redirect (an already signed-in session) or a
    browser launcher that blocks can never reach a port nobody is listening on.

    Use as a context manager so the socket is always closed.
    """

    def __init__(self, redirect_uri: str, expected_state: str) -> None:
        target = urlparse(redirect_uri)
        if target.hostname not in LOCAL_HOSTS or target.port is None:
            raise CallbackError(
                f"redirect_uri must be http://localhost:<port>/...; got {redirect_uri}"
            )
        self._outcome: dict[str, str] = {}
        outcome = self._outcome  # captured by the handler class below

        class Handler(BaseHTTPRequestHandler):
            def do_GET(self) -> None:
                url = urlparse(self.path)
                if url.path != target.path:
                    self.send_error(404)
                    return
                params = {k: v[0] for k, v in parse_qs(url.query).items()}
                if "error" in params:
                    outcome["error"] = params.get("error_description", params["error"])
                elif not secrets.compare_digest(params.get("state", ""), expected_state):
                    outcome["error"] = (
                        "state mismatch (possible forged redirect); not using this code"
                    )
                elif "code" not in params:
                    outcome["error"] = "no code in redirect"
                else:
                    outcome["code"] = params["code"]
                ok = "code" in outcome
                self.send_response(200 if ok else 400)
                self.send_header("Content-Type", "text/plain; charset=utf-8")
                self.end_headers()
                message = (
                    "Signed in. You can close this tab." if ok else "Sign-in failed: see terminal."
                )
                self.wfile.write(message.encode())

            def log_message(self, format: str, *args: object) -> None:
                pass  # the default logs the URL, which contains the one-time code

        # Bind to loopback only, never 0.0.0.0: nothing else on the network may call this.
        # HTTPServer binds and listens here, in the constructor.
        self._server = HTTPServer(("127.0.0.1", target.port), Handler)
        self._server.timeout = 1.0  # handle_request() returns each second to check the deadline

    def wait_for_code(self, *, timeout_seconds: float = 300) -> str:
        deadline = time.monotonic() + timeout_seconds
        while not self._outcome:
            if time.monotonic() > deadline:
                raise CallbackError("Timed out waiting for the HMRC sign-in redirect")
            self._server.handle_request()
        if "error" in self._outcome:
            raise CallbackError(self._outcome["error"])
        return self._outcome["code"]

    def close(self) -> None:
        self._server.server_close()

    def __enter__(self) -> CallbackListener:
        return self

    def __exit__(self, *_exc: object) -> None:
        self.close()


def wait_for_code(redirect_uri: str, expected_state: str, *, timeout_seconds: float = 300) -> str:
    """Convenience wrapper: bind, wait for one redirect, close."""
    with CallbackListener(redirect_uri, expected_state) as listener:
        return listener.wait_for_code(timeout_seconds=timeout_seconds)
