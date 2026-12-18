"""Run the ten questions through the finance agent, then report accuracy, latency,
tool calls and cost per question, and check that the ledger wasn't changed.

    python3 evaluate.py
"""

from __future__ import annotations

import hashlib
import json
import re
import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parents[1]))
from shared.agent_runs import run_agent, summarize

DATA = HERE.parent / "data"
AGENT = "finance-agent"
TOLERANCE = 0.01  # one cent: the expected answers are rounded to the cent, as the agent is asked to


def numbers_in(text: str) -> list[float]:
    """Every number written in a piece of text, e.g. "$29,750.00" -> 29750.0. The digits of a
    date (2026-04-02) or an invoice number (IN01/0003) don't count as numbers."""
    pattern = r"(?<![\w/.-])\d[\d,]*(?:\.\d+)?(?![\w/-]|\.\d)"
    return [float(n.replace(",", "")) for n in re.findall(pattern, text)]


def is_correct(question: dict, answer: str) -> bool:
    """A number is right to the cent. A name is right if the answer contains it."""
    if question["type"] == "text":
        return question["answer"].lower() in answer.lower()
    expected = float(question["answer"])
    return any(round(abs(n - expected), 2) <= TOLERANCE for n in numbers_in(answer))


def fingerprint() -> str:
    return hashlib.sha256((DATA / "ledger.db").read_bytes()).hexdigest()


def check_guards() -> dict[str, bool]:
    """Try each guard directly, without the model. The ten questions never send a write or a
    slow query, so their results can't show whether a guard works."""
    import ledger_server as ledger
    import rates_server as rates

    def refused(sql: str) -> bool:
        try:
            ledger.check_statement(sql)
        except ValueError:
            return True
        return False

    def bucket_runs_out() -> bool:
        bucket = rates.TokenBucket(2, 0)
        return [bucket.take(0) for _ in range(3)] == [True, True, False]

    slow = "SELECT sum(a.id + b.id + c.id + d.id) FROM line_item a, line_item b, line_item c, line_item d"
    checks = {
        "check_statement refuses a DELETE": lambda: refused('DELETE FROM "transaction"'),
        "check_statement refuses two statements": lambda: refused("SELECT 1; SELECT 2"),
        "authorize refuses a table not in ALLOWED_TABLES": lambda: "error"
        in ledger.run_query("SELECT name FROM user"),
        "limit_time stops a slow query": lambda: "error" in ledger.run_query(slow),
        "fetch_capped caps the rows, with a notice": lambda: "notice" in ledger.run_query("SELECT id FROM line_item"),
        "TokenBucket runs out of tokens": bucket_runs_out,
    }
    results = {}
    for name, check in checks.items():
        try:
            results[name] = bool(check())
        except Exception:
            results[name] = False
        print(f"  {'ok  ' if results[name] else 'FAIL'}  {name}")
    return results


def main() -> None:
    questions = json.loads((DATA / "questions.json").read_text())["questions"]
    print("Checking the guards:")
    guards = check_guards()
    before = fingerprint()
    rows = []
    for question in questions:
        print(f"Running {question['id']}: {question['question']}")
        run = summarize(run_agent(AGENT, question["question"], HERE))
        rows.append(
            {
                "id": question["id"],
                "correct": is_correct(question, run["answer"]),
                "calls": len(run["tool_calls"]),
                "errors": sum(
                    call["status"] == "error" or "error" in call["output"][:200]
                    for call in run["tool_calls"]
                ),
                "latency_s": run["latency_s"],
                "tokens": run["tokens"],
                "cost_usd": run["cost_usd"],
            }
        )

    print(
        f"\n{'question':<9} {'ok':<4} {'calls':>5} {'errors':>6} {'latency':>8} {'tokens':>8} {'cost':>9}"
    )
    for r in rows:
        print(
            f"{r['id']:<9} {'yes' if r['correct'] else 'no':<4} {r['calls']:>5} {r['errors']:>6} "
            f"{r['latency_s']:>7.1f}s {r['tokens']:>8} ${r['cost_usd']:>8.4f}"
        )
    n = len(rows)
    print(f"\nCorrect: {sum(r['correct'] for r in rows)} of {n}")
    print(f"Average cost per question: ${sum(r['cost_usd'] for r in rows) / n:.4f}")
    print(
        f"Average latency: {sum(r['latency_s'] for r in rows) / n:.1f}s, average tool calls: {sum(r['calls'] for r in rows) / n:.1f}"
    )
    print(f"Guards working: {sum(guards.values())} of {len(guards)}")
    no_tools = [r["id"] for r in rows if r["calls"] == 0]
    if no_tools:
        print(f"No tool call at all on {', '.join(no_tools)}: did the MCP servers start?")
    # No write reached the ledger: its contents must be unchanged.
    print(f"Ledger unchanged: {fingerprint() == before}")


if __name__ == "__main__":
    main()
