#!/usr/bin/env python3
"""Strict-EX evaluation for simple_dynamic_agent.py, including revision gains."""

from __future__ import annotations

import argparse
import hashlib
import json
import sqlite3
import threading
import time
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Any


_CACHE: dict[tuple[str, str], tuple[bool, Any, str]] = {}
_LOCK = threading.Lock()


def execute(sql: str, db_path: Path, timeout_s: float = 30.0) -> tuple[bool, Any, str]:
    if not sql or not sql.strip():
        return False, None, "empty_sql"
    deadline = time.time() + timeout_s
    try:
        con = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True)
        con.text_factory = lambda b: b.decode("utf-8", errors="replace")
        con.set_progress_handler(lambda: 1 if time.time() > deadline else 0, 10000)
        try:
            rows = con.execute(sql).fetchall()
        finally:
            con.close()
        return True, frozenset(tuple(row) for row in rows), ""
    except Exception as exc:  # noqa: BLE001
        return False, None, f"{type(exc).__name__}: {str(exc)[:240]}"


def cached(sql: str, db_path: Path) -> tuple[bool, Any, str]:
    key = (str(db_path), sql or "")
    with _LOCK:
        if key in _CACHE:
            return _CACHE[key]
    value = execute(sql, db_path)
    with _LOCK:
        _CACHE[key] = value
    return value


def sig(rows: Any) -> str:
    if rows is None:
        return ""
    vals = sorted(json.dumps(list(r), ensure_ascii=False, sort_keys=True) for r in rows)
    return hashlib.sha256("\n".join(vals).encode("utf-8")).hexdigest()[:16]


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--questions", type=Path, required=True)
    parser.add_argument("--results", type=Path, required=True)
    parser.add_argument("--db-root", type=Path, required=True)
    parser.add_argument("--out", type=Path, required=True)
    parser.add_argument("--workers", type=int, default=12)
    args = parser.parse_args()
    questions = {int(q["question_id"]): q for q in json.loads(args.questions.read_text(encoding="utf-8"))}
    results = {
        int(r["index"]): r
        for r in map(json.loads, args.results.read_text(encoding="utf-8").splitlines())
        if r
    }

    def check(pair: tuple[int, dict[str, Any]]) -> dict[str, Any]:
        index, row = pair
        q = questions[index]
        db = args.db_root / q["db_id"] / f"{q['db_id']}.sqlite"
        g_ok, gold, g_err = cached(q["SQL"], db)
        p_ok, prior, p_err = cached(row.get("prior_selected_sql") or "", db)
        s_ok, selected, s_err = cached(row.get("selected_sql") or "", db)
        details = []
        correct_ids = []
        first_candidate_correct = False
        first_executable_correct = False
        seen_first_executable = False
        signatures = set()
        prior_sig = sig(prior) if p_ok else ""
        candidates = (row.get("agent") or {}).get("candidates") or []
        for pos, c in enumerate(candidates):
            ok, rows, err = cached(str(c.get("sql") or ""), db)
            correct = bool(g_ok and ok and rows == gold)
            if pos == 0 and correct:
                first_candidate_correct = True
            if ok and not seen_first_executable:
                seen_first_executable = True
                first_executable_correct = correct
            if ok:
                signatures.add(sig(rows))
            if correct:
                correct_ids.append(str(c.get("candidate_id") or f"C{pos+1}"))
            details.append(
                {
                    "candidate_id": c.get("candidate_id"),
                    "source_action": c.get("source_action"),
                    "executable": ok,
                    "correct": correct,
                    "changed_sql_from_previous": bool(
                        pos > 0
                        and str(c.get("sql") or "").strip().rstrip(";")
                        != str(candidates[pos - 1].get("sql") or "").strip().rstrip(";")
                    ),
                    "result_signature": sig(rows) if ok else "",
                    "error": err[:180],
                }
            )
        return {
            "index": index,
            "db_id": q["db_id"],
            "difficulty": q.get("difficulty"),
            "status": row.get("status"),
            "gold_ok": g_ok,
            "prior_correct": bool(g_ok and p_ok and prior == gold),
            "selected_correct": bool(g_ok and s_ok and selected == gold),
            "candidate_pool_oracle": bool(correct_ids),
            "correct_candidate_ids": correct_ids,
            "first_candidate_correct": first_candidate_correct,
            "first_executable_correct": first_executable_correct,
            "correct_added_by_revision": bool(correct_ids and not first_executable_correct),
            "candidate_total": len(candidates),
            "candidate_executable": sum(d["executable"] for d in details),
            "distinct_result_signatures": len(signatures),
            "contains_result_distinct_from_prior": any(
                d["result_signature"] and d["result_signature"] != prior_sig for d in details
            ),
            "candidate_details": details,
            "n_turns": (row.get("agent") or {}).get("n_turns"),
            "n_queries": (row.get("agent") or {}).get("n_queries"),
            "n_candidates": (row.get("agent") or {}).get("n_candidates"),
            "final_changed_from_first": (row.get("agent") or {}).get("final_changed_from_first"),
            "finish_mode": (row.get("agent") or {}).get("finish_mode"),
            "secs": row.get("secs"),
            "api_calls": (row.get("telemetry") or {}).get("api_calls"),
            "gold_error": g_err[:120],
            "selected_error": s_err[:120],
        }

    with ThreadPoolExecutor(max_workers=args.workers) as pool:
        details = list(pool.map(check, sorted(results.items())))
    details.sort(key=lambda x: x["index"])
    args.out.mkdir(parents=True, exist_ok=True)
    (args.out / "per_question.jsonl").write_text(
        "".join(json.dumps(x, ensure_ascii=False) + "\n" for x in details), encoding="utf-8"
    )
    total_candidates = sum(x["candidate_total"] for x in details)
    summary = {
        "total": len(details),
        "status_ok": sum(x["status"] == "ok" for x in details),
        "prior_correct": sum(x["prior_correct"] for x in details),
        "selected_correct": sum(x["selected_correct"] for x in details),
        "candidate_pool_oracle": sum(x["candidate_pool_oracle"] for x in details),
        "first_executable_correct": sum(x["first_executable_correct"] for x in details),
        "correct_added_by_revision": [
            x["index"] for x in details if x["correct_added_by_revision"]
        ],
        "recovered_indexes": [
            x["index"] for x in details if x["candidate_pool_oracle"] and not x["prior_correct"]
        ],
        "selected_recovered_indexes": [
            x["index"] for x in details if x["selected_correct"] and not x["prior_correct"]
        ],
        "candidate_total": total_candidates,
        "candidate_executable": sum(x["candidate_executable"] for x in details),
        "questions_with_candidate_revision": sum(
            bool(x["final_changed_from_first"]) for x in details
        ),
        "questions_with_result_distinct_from_prior": sum(
            x["contains_result_distinct_from_prior"] for x in details
        ),
        "mean_turns": round(sum(x["n_turns"] or 0 for x in details) / len(details), 2),
        "mean_queries": round(sum(x["n_queries"] or 0 for x in details) / len(details), 2),
        "mean_candidates": round(total_candidates / len(details), 2),
        "turn_distribution": dict(sorted(Counter(str(x["n_turns"]) for x in details).items())),
        "finish_modes": dict(Counter(str(x["finish_mode"]) for x in details)),
        "db_oracle": dict(sorted(Counter(x["db_id"] for x in details if x["candidate_pool_oracle"]).items())),
        "difficulty_oracle": dict(sorted(Counter(x["difficulty"] for x in details if x["candidate_pool_oracle"]).items())),
    }
    (args.out / "summary.json").write_text(
        json.dumps(summary, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
    )
    print(json.dumps(summary, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
