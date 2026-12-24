#!/usr/bin/env python3
"""Evaluate a replay output with strict SQLite execution accuracy.

Gold is used only here, after all candidate-selection decisions are fixed.
"""

from __future__ import annotations

import argparse
import json
import sqlite3
import time
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Any


def execute(sql: str, db_path: Path, timeout_s: float = 30.0) -> tuple[bool, set[tuple[Any, ...]], str]:
    if not sql or not sql.strip():
        return False, set(), "empty_sql"
    deadline = time.time() + timeout_s
    try:
        con = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True)
        con.text_factory = lambda b: b.decode("utf-8", errors="replace")
        con.set_progress_handler(lambda: 1 if time.time() > deadline else 0, 10000)
        try:
            rows = con.execute(sql).fetchall()
        finally:
            con.close()
        return True, {tuple(row) for row in rows}, ""
    except Exception as exc:  # noqa: BLE001
        return False, set(), f"{type(exc).__name__}: {str(exc)[:240]}"


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--questions", type=Path, required=True)
    parser.add_argument("--results", type=Path, required=True)
    parser.add_argument("--db-root", type=Path, required=True)
    parser.add_argument("--out", type=Path, required=True)
    parser.add_argument("--workers", type=int, default=12)
    args = parser.parse_args()
    questions = {
        int(q["question_id"]): q
        for q in json.loads(args.questions.read_text(encoding="utf-8"))
    }
    results = {
        int(r["index"]): r
        for r in map(
            json.loads,
            args.results.read_text(encoding="utf-8").splitlines(),
        )
        if r
    }

    def check(pair: tuple[int, dict[str, Any]]) -> dict[str, Any]:
        index, row = pair
        q = questions[index]
        db_path = args.db_root / q["db_id"] / f"{q['db_id']}.sqlite"
        g_ok, gold, g_err = execute(q["SQL"], db_path)
        b_ok, base, b_err = execute(str(row["base_sql"]), db_path)
        n_ok, new, n_err = execute(str(row["new_sql"]), db_path)
        s_ok, selected, s_err = execute(str(row["selected_sql"]), db_path)
        return {
            "index": index,
            "db_id": q["db_id"],
            "gold_ok": g_ok,
            "base_correct": bool(g_ok and b_ok and base == gold),
            "new_correct": bool(g_ok and n_ok and new == gold),
            "selected_correct": bool(g_ok and s_ok and selected == gold),
            "selected": row["selected"],
            "base_exec_error": b_err,
            "new_exec_error": n_err,
            "selected_exec_error": s_err,
            "v26_pair_signals": row.get("v26_pair_signals") or [],
        }

    with ThreadPoolExecutor(max_workers=args.workers) as pool:
        details = list(pool.map(check, sorted(results.items())))
    details.sort(key=lambda row: row["index"])
    args.out.mkdir(parents=True, exist_ok=True)
    (args.out / "per_question.jsonl").write_text(
        "".join(json.dumps(row, ensure_ascii=False) + "\n" for row in details),
        encoding="utf-8",
    )
    base_correct = sum(row["base_correct"] for row in details)
    new_correct = sum(row["new_correct"] for row in details)
    selected_correct = sum(row["selected_correct"] for row in details)
    wrong = [row for row in details if not row["selected_correct"]]
    summary = {
        "total": len(details),
        "base_correct": base_correct,
        "new_correct": new_correct,
        "oracle_union_correct": sum(
            row["base_correct"] or row["new_correct"] for row in details
        ),
        "selected_correct": selected_correct,
        "accuracy_pct": round(100.0 * selected_correct / len(details), 2),
        "net_vs_v24": selected_correct - base_correct,
        "correct_qids": [row["index"] for row in details if row["selected_correct"]],
        "wrong_qids": [row["index"] for row in wrong],
        "selected_wrong_sources": dict(Counter(row["selected"] for row in wrong)),
        "recovered_from_v24": [
            row["index"]
            for row in details
            if row["selected_correct"] and not row["base_correct"]
        ],
        "regressed_vs_v24": [
            row["index"]
            for row in details
            if row["base_correct"] and not row["selected_correct"]
        ],
        "v26_replacements": sum(
            row["selected"] == "v2.6_spec_agent" for row in details
        ),
        "v26_replacement_qids": [
            row["index"]
            for row in details
            if row["selected"] == "v2.6_spec_agent"
        ],
    }
    (args.out / "summary.json").write_text(
        json.dumps(summary, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
    )
    print(json.dumps(summary, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
