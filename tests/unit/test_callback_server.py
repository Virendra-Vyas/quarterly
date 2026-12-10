"""Exercises the real local server on a free port (loopback only, no HMRC)."""

import socket
import threading
from collections.abc import Callable

import httpx
import pytest

from mtd_mcp.callback_server import CallbackError, CallbackListener, wait_for_code


def free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return int(s.getsockname()[1])


def run_and_hit(query: str) -> Callable[[], str]:
    """Start wait_for_code in a thread, send one redirect, return a getter for the result."""
    port = free_port()
    redirect_uri = f"http://localhost:{port}/callback"
    result: dict[str, object] = {}

    def target() -> None:
        try:
            result["code"] = wait_for_code(redirect_uri, "expected-state", timeout_seconds=10)
        except CallbackError as e:
            result["error"] = e

    thread = threading.Thread(target=target)
    thread.start()
    for _ in range(50):  # wait for the server to bind
        try:
            httpx.get(f"http://127.0.0.1:{port}/callback?{query}", timeout=1)
            break
        except httpx.ConnectError:
            threading.Event().wait(0.05)
    thread.join(timeout=10)

    def get() -> str:
        if "error" in result:
            raise result["error"]  # type: ignore[misc]
        return str(result["code"])

    return get


def test_returns_code_when_state_matches() -> None:
    assert run_and_hit("code=abc&state=expected-state")() == "abc"


def test_rejects_state_mismatch() -> None:
    with pytest.raises(CallbackError, match="state mismatch"):
        run_and_hit("code=abc&state=attacker")()


def test_reports_hmrc_error_redirect() -> None:
    with pytest.raises(CallbackError, match="user denied"):
        run_and_hit("error=access_denied&error_description=user+denied&state=expected-state")()


def test_refuses_non_local_redirect_uri() -> None:
    with pytest.raises(CallbackError, match="localhost"):
        wait_for_code("https://example.com/callback", "s", timeout_seconds=1)


def test_listener_accepts_redirect_that_arrives_before_waiting() -> None:
    """The race from review: the browser redirects before we start waiting.

    The socket is bound when CallbackListener is created, so the early request
    queues in the OS backlog and is served once wait_for_code runs.
    """
    port = free_port()
    with CallbackListener(f"http://localhost:{port}/callback", "s1") as listener:
        responses: list[int] = []
        early = threading.Thread(
            target=lambda: responses.append(
                httpx.get(
                    f"http://127.0.0.1:{port}/callback?code=early&state=s1", timeout=5
                ).status_code
            )
        )
        early.start()  # redirect sent before wait_for_code is called
        threading.Event().wait(0.2)

        assert listener.wait_for_code(timeout_seconds=5) == "early"
        early.join(timeout=5)

    assert responses == [200]


def test_listener_is_bound_as_soon_as_it_is_created() -> None:
    port = free_port()
    with CallbackListener(f"http://localhost:{port}/callback", "s1"):
        # A plain TCP connect succeeds: something is listening already.
        with socket.create_connection(("127.0.0.1", port), timeout=2):
            pass
