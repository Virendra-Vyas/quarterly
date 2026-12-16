"""The local web page's routes, with no model and no network.

The submit step uses the real ApprovalGate with a stand-in for the agent, so these tests
check that the page cannot approve anything the terminal could not.
"""

import json
import time
from collections.abc import Iterator
from datetime import date
from pathlib import Path
from typing import Any

import pytest
from starlette.testclient import TestClient

from mtd_mcp.models import CumulativeSummary
from quarterly_agent.approval import SUBMIT, ApprovalGate
from quarterly_agent.evaluate import fingerprint
from quarterly_agent.run import load_transactions
from quarterly_ui import runs as ui_runs
from quarterly_ui.server import Sandbox, SandboxBusiness, create_app, summary_view

ORIGIN = "http://127.0.0.1:8770"
BUSINESS = "XAIS12345678901"
VERIFIED = {"status": "verified", "taxYear": "2026-27"}


def truth() -> dict[str, dict[str, Any]]:
    with Path("bench/data/v1/labels.jsonl").open(encoding="utf-8") as f:
        return {row["id"]: row for row in map(json.loads, f)}


async def perfect_call(system: str, prompt: str, schema: dict[str, Any]) -> Any:
    ids = [t.id for t in load_transactions("plumber", 4)]
    labels = truth()
    return {"labels": [{k: v for k, v in labels[i].items() if k != "tags"} for i in ids]}


class FakeSandbox(Sandbox):
    def nino(self) -> str:
        return "AA123456A"

    async def businesses(self) -> list[SandboxBusiness]:
        return [SandboxBusiness(BUSINESS, "Test Plumbing")]

    async def held(self, business_id: str) -> CumulativeSummary | None:
        return None


class FakeAgent:
    """Asks the real gate, then reports whether an update would have been sent."""

    def __init__(self, error_after_answer: bool = False) -> None:
        self.sent: list[CumulativeSummary] = []
        self.open_period: bool | None = None
        self.error_after_answer = error_after_answer

    async def __call__(
        self, target: Any, summary: Any, review: Any, ask: Any, *, allow_open_period: bool
    ) -> Any:
        self.open_period = allow_open_period
        gate = ApprovalGate(target, summary, review, ask)
        hook_input: Any = {"hook_event_name": "PreToolUse", "tool_name": SUBMIT, "tool_input": {}}
        await gate(hook_input, "t", {"signal": None})
        if self.error_after_answer:
            raise RuntimeError("connection lost")
        if gate.approved:
            self.sent.append(summary)
        return gate, (VERIFIED if gate.approved else None), ""


def client(agent: FakeAgent, saved: Path = Path("no-such-folder")) -> TestClient:
    app = create_app(
        call=perfect_call,
        submit=agent,
        sandbox=FakeSandbox(),
        saved=saved,
        today=lambda: date(2026, 12, 16),  # quarters 1 and 2 have ended
    )
    return TestClient(app, base_url=ORIGIN, headers={"Origin": ORIGIN})


@pytest.fixture
def agent() -> FakeAgent:
    return FakeAgent()


@pytest.fixture
def page(agent: FakeAgent) -> Iterator[TestClient]:
    with client(agent) as c:
        yield c


def wait_for(page: TestClient, run_id: str, stage: str) -> dict[str, Any]:
    for _ in range(500):
        run: dict[str, Any] = page.get(f"/api/runs/{run_id}").json()
        if run["stage"] == stage:
            return run
        time.sleep(0.01)
    raise AssertionError(f"never reached {stage}; still {run['stage']}")


def labelled(page: TestClient, quarter: int = 1) -> dict[str, Any]:
    body = {"persona": "plumber", "quarter": quarter, "source": "claude"}
    started = page.post("/api/runs", json=body).json()
    return wait_for(page, started["id"], "review")


def asked(page: TestClient) -> str:
    """Take a quarter 1 run up to the approval question."""
    run_id: str = labelled(page)["id"]
    response = page.post(f"/api/runs/{run_id}/submit", json={"businessId": BUSINESS})
    assert response.status_code == 200
    wait_for(page, run_id, "approve")
    return run_id


# --- what is shown ---------------------------------------------------------------


def test_totals_shown_are_the_benchmark_totals(page: TestClient) -> None:
    run = labelled(page)
    bench = json.loads(Path("bench/data/v1/totals.json").read_text(encoding="utf-8"))["plumber"][0]
    expected = CumulativeSummary.model_validate(bench)
    expenses = sum(expected.period_expenses.model_dump().values())
    assert run["summary"]["totalIncome"] == f"{expected.period_income.turnover:.2f}"
    assert run["summary"]["totalExpenses"] == f"{expenses:.2f}"
    shown = sum(float(row["amount"]) for row in run["summary"]["expenses"])
    assert f"{shown:.2f}" == run["summary"]["totalExpenses"]


def test_every_category_has_a_plain_name(page: TestClient) -> None:
    for line in labelled(page, quarter=4)["lines"]:
        assert line["category"] or line["group"] in ("review", "excluded")


def test_tax_already_taken_off_is_not_counted_as_income() -> None:
    held = CumulativeSummary.model_validate(
        {
            "periodDates": {"periodStartDate": "2026-04-06", "periodEndDate": "2026-07-05"},
            "periodIncome": {"turnover": 1000, "other": 50, "taxTakenOffTradingIncome": 100},
        }
    )
    view = summary_view(held)
    assert view["totalIncome"] == "1050.00" and view["taxTakenOff"] == "100.00"
    assert [row["name"] for row in view["income"]] == ["Sales", "Other business income"]


# --- approval ----------------------------------------------------------------------


def test_the_code_approves_and_sends_what_was_shown(page: TestClient, agent: FakeAgent) -> None:
    run_id = asked(page)
    assert agent.sent == []
    page.post(f"/api/runs/{run_id}/answer", json={"typed": "8901"})
    run = wait_for(page, run_id, "done")
    assert run["outcome"]["kind"] == "verified"
    assert f"{agent.sent[0].period_income.turnover:.2f}" == run["summary"]["totalIncome"]


@pytest.mark.parametrize("typed", ["", "yes", "1234"])
def test_anything_else_sends_nothing(page: TestClient, agent: FakeAgent, typed: str) -> None:
    run_id = asked(page)
    page.post(f"/api/runs/{run_id}/answer", json={"typed": typed})
    assert wait_for(page, run_id, "done")["outcome"]["kind"] == "not_submitted"
    assert agent.sent == []


def test_an_answer_before_the_question_is_refused(page: TestClient) -> None:
    run_id = labelled(page)["id"]
    assert page.post(f"/api/runs/{run_id}/answer", json={"typed": "8901"}).status_code == 409


def test_no_answer_in_time_sends_nothing(
    page: TestClient, agent: FakeAgent, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(ui_runs, "APPROVAL_TIMEOUT_S", 0.05)
    run_id = labelled(page)["id"]
    page.post(f"/api/runs/{run_id}/submit", json={"businessId": BUSINESS})
    assert wait_for(page, run_id, "done")["outcome"]["kind"] == "not_submitted"
    assert agent.sent == []


def test_a_crash_after_the_answer_is_never_called_not_submitted() -> None:
    # The update may already be with HMRC, so the page must say to check.
    with client(FakeAgent(error_after_answer=True)) as page:
        run_id = asked(page)
        page.post(f"/api/runs/{run_id}/answer", json={"typed": "8901"})
        outcome = wait_for(page, run_id, "done")["outcome"]
    assert outcome["kind"] == "check" and "Check what HMRC holds" in outcome["message"]


def test_only_one_submission_at_a_time(page: TestClient) -> None:
    run_id = asked(page)
    other = labelled(page)["id"]
    response = page.post(f"/api/runs/{other}/submit", json={"businessId": BUSINESS})
    assert response.status_code == 409
    page.post(f"/api/runs/{run_id}/answer", json={"typed": ""})


# --- what can't be submitted ---------------------------------------------------------


def test_an_unfinished_quarter_needs_the_practice_tick(page: TestClient, agent: FakeAgent) -> None:
    run_id = labelled(page, quarter=3)["id"]
    body: dict[str, Any] = {"businessId": BUSINESS}
    assert page.post(f"/api/runs/{run_id}/submit", json=body).status_code == 400
    assert page.post(f"/api/runs/{run_id}/submit", json={**body, "practice": True}).is_success
    wait_for(page, run_id, "approve")
    assert agent.open_period is True
    page.post(f"/api/runs/{run_id}/answer", json={"typed": ""})


def test_a_business_hmrc_did_not_list_is_refused(page: TestClient) -> None:
    run_id = labelled(page)["id"]
    response = page.post(f"/api/runs/{run_id}/submit", json={"businessId": "XAIS99999999999"})
    assert response.status_code == 400
    assert page.get(f"/api/runs/{run_id}").json()["stage"] == "review"  # can try again


def save_example(folder: Path, marks: dict[str, str]) -> None:
    (folder / "eval").mkdir()
    ids = [t.id for t in load_transactions("plumber", 4)]
    labels = truth()
    content = {"fingerprint": marks, "labels": {i: labels[i] for i in ids}}
    for label in content["labels"].values():
        label.pop("id")  # type: ignore[attr-defined]
    (folder / "eval" / "plumber-1.json").write_text(json.dumps(content), encoding="utf-8")


def test_a_saved_example_opens_but_cannot_be_submitted(tmp_path: Path, agent: FakeAgent) -> None:
    save_example(tmp_path, fingerprint())
    with client(agent, saved=tmp_path) as page:
        body = {"persona": "plumber", "quarter": 1, "source": "saved"}
        run = page.post("/api/runs", json=body).json()
        assert run["stage"] == "review" and run["lines"]
        response = page.post(f"/api/runs/{run['id']}/submit", json={"businessId": BUSINESS})
        assert response.status_code == 409


def test_a_saved_example_from_older_rules_is_not_offered(tmp_path: Path, agent: FakeAgent) -> None:
    save_example(tmp_path, {**fingerprint(), "system_prompt": "old"})
    with client(agent, saved=tmp_path) as page:
        assert not any(b["saved"] for b in page.get("/api/setup").json()["businesses"])


# --- other websites ---------------------------------------------------------------------


@pytest.mark.parametrize("origin", ["https://evil.example", "null", ""])
def test_posts_from_other_sites_are_refused(page: TestClient, origin: str) -> None:
    run_id = asked(page)
    headers = {"Origin": origin}
    response = page.post(f"/api/runs/{run_id}/answer", json={"typed": "8901"}, headers=headers)
    assert response.status_code == 403
    assert page.get(f"/api/runs/{run_id}").json()["stage"] == "approve"
    page.post(f"/api/runs/{run_id}/answer", json={"typed": ""})


def test_requests_addressed_to_another_host_are_refused(page: TestClient) -> None:
    assert page.get("/api/setup", headers={"Host": "evil.example"}).status_code == 400


def test_the_page_loads_nothing_from_outside(page: TestClient) -> None:
    response = page.get("/")
    assert "default-src 'self'" in response.headers["content-security-policy"]
    for path in ("/", "/static/app.js", "/static/app.css"):
        assert "https://" not in page.get(path).text
    assert "innerHTML" not in page.get("/static/app.js").text
