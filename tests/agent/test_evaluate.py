"""The repeat-run evaluation, with a fake model and no network."""

import json
from pathlib import Path
from typing import Any

import pytest

from quarterly_agent.evaluate import grade, load_truth, report, run_all

pytestmark = pytest.mark.anyio


@pytest.fixture
def anyio_backend() -> str:
    return "asyncio"


async def perfect(system: str, prompt: str, schema: dict[str, Any]) -> Any:
    lines = json.loads(prompt.split("Label these bank lines:\n", 1)[1])
    truth = load_truth()
    return {
        "labels": [
            {"id": x["id"], **truth[x["id"]].model_dump(mode="json", exclude={"tags"})}
            for x in lines
        ]
    }


def saved(out: Path) -> list[dict[str, Any]]:
    return [json.loads(p.read_text(encoding="utf-8")) for p in sorted(out.glob("*.json"))]


async def test_perfect_model_matches_everything(tmp_path: Path) -> None:
    await run_all(["courier"], 2, tmp_path, call=perfect)
    assert "| courier | 132/132 (100.0%) | 0 | 0 | 0 | 2/2 | 0 |" in report(saved(tmp_path))


async def test_a_changed_label_is_counted_and_listed(tmp_path: Path) -> None:
    await run_all(["courier"], 2, tmp_path, call=perfect)
    results = saved(tmp_path)
    results[0]["labels"]["courier-003"]["needs_review"] = True
    text = report(results)
    assert "| courier | 131/132 (99.2%) | 1 | 0 | 0 | 1/2 | 0 |" in text
    assert "carVanTravelExpenses | carVanTravelExpenses (1), review (1) |" in text.replace(
        "review (1), carVanTravelExpenses (1)", "carVanTravelExpenses (1), review (1)"
    )


async def test_a_failed_run_is_saved_and_never_counts_as_a_match(tmp_path: Path) -> None:
    async def broken(system: str, prompt: str, schema: dict[str, Any]) -> Any:
        raise RuntimeError("no result")

    await run_all(["courier"], 1, tmp_path, call=broken)
    assert "| courier | none | 0 | 0 | 0 | 0/1 | 1 |" in report(saved(tmp_path))


async def test_runs_from_another_version_are_refused(tmp_path: Path) -> None:
    await run_all(["courier"], 1, tmp_path, call=perfect)
    results = saved(tmp_path)
    results[0]["fingerprint"]["labels"] = "changed"
    with pytest.raises(ValueError, match="different dataset"):
        report(results)


def test_grade() -> None:
    assert grade("adminCosts", "adminCosts") == "match"
    assert grade("review", "adminCosts") == "needless review"
    assert grade("adminCosts", "review") == "missed review"
    assert grade("costOfGoods", "adminCosts") == "wrong label"
