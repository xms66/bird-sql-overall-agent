#!/usr/bin/env python3
"""Evaluate v2.7 consensus pilot/full outputs against gold (evaluation only)."""

from __future__ import annotations

import argparse
import json
import sqlite3
import time
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Any


def execute(sql: str, db_path: Path, timeout_s: float = 30.0):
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

    def check(pair):
        index, row = pair
        q = questions[index]
        db_path = args.db_root / q["db_id"] / f"{q['db_id']}.sqlite"
        g_ok, gold, g_err = execute(q["SQL"], db_path)
        p_ok, prior, p_err = execute(row["prior_selected_sql"], db_path)
        s_ok, selected, s_err = execute(row["selected_sql"], db_path)
        candidate_correct = 0
        candidate_total = 0
        candidate_results = []
        for candidate in row.get("candidate_summaries") or []:
            candidate_total += 1
            is_correct = False
            if candidate.get("ok") and g_ok:
                c_ok, rows, _ = execute(candidate["sql"], db_path)
                if c_ok and rows == gold:
                    candidate_correct += 1
                    is_correct = True
            candidate_results.append(
                {
                    "mode": candidate.get("mode"),
                    "ok": bool(candidate.get("ok")),
                    "correct": is_correct,
                    "signature": candidate.get("signature"),
                }
            )
        return {
            "index": index,
            "db_id": q["db_id"],
            "prior_correct": bool(g_ok and p_ok and prior == gold),
            "selected_correct": bool(g_ok and s_ok and selected == gold),
            "selected": row["selected"],
            "consensus_size": (row.get("consensus") or {}).get("max_cluster_size"),
            "executable_unique": (row.get("consensus") or {}).get("n_executable_unique"),
            "candidate_total": candidate_total,
            "candidate_correct": candidate_correct,
            "candidate_results": candidate_results,
            "prior_exec_error": p_err,
            "selected_exec_error": s_err,
        }

    with ThreadPoolExecutor(max_workers=args.workers) as pool:
        details = list(pool.map(check, sorted(results.items())))
    details.sort(key=lambda row: row["index"])
    args.out.mkdir(parents=True, exist_ok=True)
    (args.out / "per_question.jsonl").write_text(
        "".join(json.dumps(row, ensure_ascii=False) + "\n" for row in details),
        encoding="utf-8",
    )
    prior = sum(row["prior_correct"] for row in details)
    selected = sum(row["selected_correct"] for row in details)
    summary = {
        "total": len(details),
        "prior_correct": prior,
        "selected_correct": selected,
        "net_vs_prior": selected - prior,
        "recovered": [r["index"] for r in details if r["selected_correct"] and not r["prior_correct"]],
        "regressed": [r["index"] for r in details if r["prior_correct"] and not r["selected_correct"]],
        "consensus_confirmed_or_overridden": sum(
            r["selected"].startswith("v2.7") or r["selected"] == "v2.6_confirmed_by_consensus"
            for r in details
        ),
        "override_count": sum(r["selected"] == "v2.7_consensus_override" for r in details),
        "fallback_count": sum(r["selected"] == "v2.6_fallback" for r in details),
        "selected_sources": dict(Counter(r["selected"] for r in details)),
        "candidate_pool_oracle": sum(r["candidate_correct"] > 0 for r in details),
        "average_correct_candidates_among_recovered": round(
            sum(r["candidate_correct"] for r in details if r["selected_correct"] and not r["prior_correct"])
            / max(1, len([r for r in details if r["selected_correct"] and not r["prior_correct"]])),
            2,
        ),
    }
    (args.out / "summary.json").write_text(
        json.dumps(summary, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
    )
    print(json.dumps(summary, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
