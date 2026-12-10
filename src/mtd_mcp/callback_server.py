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


def wait_for_code(redirect_uri: str, expected_state: str, *, timeout_seconds: float = 300) -> str:
    target = urlparse(redirect_uri)
    if target.hostname not in LOCAL_HOSTS or target.port is None:
        raise CallbackError(f"redirect_uri must be http://localhost:<port>/...; got {redirect_uri}")

    outcome: dict[str, str] = {}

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
                outcome["error"] = "state mismatch (possible forged redirect); not using this code"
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

    deadline = time.monotonic() + timeout_seconds
    # Bind to loopback only, never 0.0.0.0: nothing else on the network may call this.
    with HTTPServer(("127.0.0.1", target.port), Handler) as server:
        server.timeout = 1.0  # handle_request() returns every second so we can check the deadline
        while not outcome:
            if time.monotonic() > deadline:
                raise CallbackError("Timed out waiting for the HMRC sign-in redirect")
            server.handle_request()

    if "error" in outcome:
        raise CallbackError(outcome["error"])
    return outcome["code"]
