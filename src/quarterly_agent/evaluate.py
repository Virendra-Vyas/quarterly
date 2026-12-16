"""``quarterly-eval``: run the categoriser several times and grade it against SoleTraderBench.

    uv run quarterly-eval run --runs 5 --out runs/my-eval
    uv run quarterly-eval report --out runs/my-eval

One run labels one persona's full year, using the same model call as ``quarterly run``.
The submit step is never called, so nothing reaches HMRC. Repeats matter because the
model can answer differently each time: one good run doesn't show it is reliable.
"""

from __future__ import annotations

import argparse
import asyncio
import hashlib
import json
from collections import Counter, defaultdict
from collections.abc import Sequence
from pathlib import Path
from typing import Any

from quarterly_agent.categoriser import StructuredCall, categorise, system_prompt
from quarterly_agent.run import MODEL, PERSONA_IDS, PROFILES, claude_structured, load_transactions
from soletraderbench.generate import QUARTER_ENDS, totals
from soletraderbench.schema import Kind, Label, LabelledTransaction, Transaction

BENCH = Path("bench/data/v1")
FULL_YEAR = 4  # quarter 4's lines are the whole year, so they include quarters 1-3


def fingerprint() -> dict[str, str]:
    """Everything the score depends on. Runs with different fingerprints can't be mixed."""

    def sha(data: bytes) -> str:
        return hashlib.sha256(data).hexdigest()

    return {
        "model": MODEL,
        "transactions": sha((BENCH / "transactions.jsonl").read_bytes()),
        "labels": sha((BENCH / "labels.jsonl").read_bytes()),
        "system_prompt": sha(system_prompt().encode()),
        "profiles": sha(json.dumps(PROFILES, sort_keys=True).encode()),
    }


# --- running ----------------------------------------------------------------


async def run_once(persona: str, number: int, out: Path, call: StructuredCall) -> None:
    """Label one persona's year and save the answer. A failure is saved too, not retried."""
    path = out / f"{persona}-{number}.json"
    if path.exists():  # lets an interrupted evaluation carry on where it stopped
        return
    result: dict[str, Any] = {"persona": persona, "run": number, "fingerprint": fingerprint()}
    try:
        records = await categorise(
            load_transactions(persona, FULL_YEAR), call, profile=PROFILES[persona]
        )
        result["labels"] = {r.transaction.id: r.label.model_dump(mode="json") for r in records}
    except Exception as e:
        result["error"] = f"{type(e).__name__}: {e}"
    path.write_text(json.dumps(result, indent=1), encoding="utf-8")
    print(f"{persona} run {number}: {result.get('error', 'ok')}", flush=True)


async def run_all(
    personas: Sequence[str],
    runs: int,
    out: Path,
    parallel: int = 4,
    call: StructuredCall = claude_structured,
) -> None:
    slots = asyncio.Semaphore(parallel)

    async def limited(persona: str, number: int) -> None:
        async with slots:
            await run_once(persona, number, out, call)

    await asyncio.gather(*(limited(p, n) for n in range(1, runs + 1) for p in personas))


# --- grading (code, no model) -----------------------------------------------


def outcome(label: Label) -> str:
    """What a label does to the return. The rule ID and wording are not graded.

    Every review line has the same outcome: held for a human and left out of the totals.
    """
    if label.needs_review:
        return "review"
    if label.kind is Kind.EXCLUDED or label.category is None:
        return "excluded"
    return label.category.value + (" (disallowable)" if label.allowable is False else "")


def grade(got: str, want: str) -> str:
    if got == want:
        return "match"
    if got == "review":
        return "needless review"
    return "missed review" if want == "review" else "wrong label"


def load_truth() -> dict[str, Label]:
    truth = {}
    with (BENCH / "labels.jsonl").open(encoding="utf-8") as f:
        for row in map(json.loads, f):
            truth[row.pop("id")] = Label.model_validate(row)
    return truth


def report(results: Sequence[dict[str, Any]]) -> str:
    """A Markdown report. Refuses runs made with a different dataset, prompt or model."""
    if not results:
        raise ValueError("no runs to report")
    if any(r["fingerprint"] != fingerprint() for r in results):
        raise ValueError("these runs used a different dataset, prompt or model; run them again")

    truth = load_truth()
    grades: dict[str, Counter[str]] = defaultdict(Counter)
    runs: Counter[str] = Counter()
    failed: Counter[str] = Counter()
    years_matched: Counter[str] = Counter()
    outcomes: dict[str, Counter[str]] = defaultdict(Counter)
    lines: dict[str, Transaction] = {}

    for result in results:
        persona = result["persona"]
        runs[persona] += 1
        if "error" in result:
            failed[persona] += 1
            continue
        got, want = [], []
        for txn in load_transactions(persona, FULL_YEAR):
            label = Label.model_validate(result["labels"][txn.id])
            lines[txn.id] = txn
            outcomes[txn.id][outcome(label)] += 1
            grades[persona][grade(outcome(label), outcome(truth[txn.id]))] += 1
            got.append(LabelledTransaction(transaction=txn, label=label))
            want.append(LabelledTransaction(transaction=txn, label=truth[txn.id]))
        year_end = QUARTER_ENDS[FULL_YEAR - 1]
        years_matched[persona] += totals(got, year_end) == totals(want, year_end)

    def row(name: str, c: Counter[str], years: int, n: int, bad: int) -> str:
        total = c.total()
        share = f"{c['match']}/{total} ({c['match'] / total:.1%})" if total else "none"
        return (
            f"| {name} | {share} | {c['needless review']} | {c['missed review']} "
            f"| {c['wrong label']} | {years}/{n} | {bad} |"
        )

    out = [
        "| Persona | Labels matched | Needless review | Missed review | Wrong label "
        "| Full-year totals matched | Failed runs |",
        "|---|---|---|---|---|---|---|",
        *(row(p, grades[p], years_matched[p], runs[p], failed[p]) for p in PERSONA_IDS if runs[p]),
        row(
            "**All**",
            sum(grades.values(), Counter()),
            years_matched.total(),
            runs.total(),
            failed.total(),
        ),
        "",
        "Lines that differed from the benchmark in at least one run:",
        "",
        "| Line | Description | Amount | Benchmark | Agent (times) |",
        "|---|---|---|---|---|",
    ]
    for line_id, seen in outcomes.items():
        want_outcome = outcome(truth[line_id])
        if set(seen) != {want_outcome}:
            answers = ", ".join(f"{name} ({n})" for name, n in seen.most_common())
            txn = lines[line_id]
            out.append(
                f"| {line_id} | {txn.description} | {txn.amount:.2f} | {want_outcome} | {answers} |"
            )
    out += ["", "Fingerprint:", "", *(f"- {k}: `{v}`" for k, v in fingerprint().items())]
    return "\n".join(out)


def main(argv: Sequence[str] | None = None) -> None:
    parser = argparse.ArgumentParser(prog="quarterly-eval", description=__doc__.splitlines()[0])
    sub = parser.add_subparsers(dest="command", required=True)
    r = sub.add_parser("run", help="label each persona's year several times (uses the model)")
    r.add_argument("--runs", type=int, default=5)
    r.add_argument("--parallel", type=int, default=4)
    r.add_argument("--persona", choices=PERSONA_IDS, nargs="+", default=PERSONA_IDS)
    s = sub.add_parser("report", help="grade saved runs and print a Markdown report (no model)")
    for p in (r, s):
        p.add_argument("--out", type=Path, required=True, help="folder for the saved answers")
    args = parser.parse_args(argv)
    if args.command == "run":
        args.out.mkdir(parents=True, exist_ok=True)
        asyncio.run(run_all(args.persona, args.runs, args.out, args.parallel))
    else:
        saved = sorted(args.out.glob("*.json"))
        print(report([json.loads(path.read_text(encoding="utf-8")) for path in saved]))


if __name__ == "__main__":
    main()
