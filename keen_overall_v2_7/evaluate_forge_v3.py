#!/usr/bin/env python3
"""Evaluate forge_v3 candidate pools with strict EX, after predictions are frozen.

This evaluator intentionally reports both:
- selected_correct: correctness of the validator/priority-selected SQL;
- candidate_pool_oracle: whether at least one executable candidate in the pool
  matches gold (the quantity candidate-generation work is trying to improve).

Gold is read only here, never by candidate_forge_v3.py.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import sqlite3
import threading
import time
from collections import Counter, defaultdict
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Any


_EXEC_CACHE: dict[tuple[str, str], tuple[bool, Any, str]] = {}
_EXEC_CACHE_LOCK = threading.Lock()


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


def execute_cached(sql: str, db_path: Path) -> tuple[bool, Any, str]:
    key = (str(db_path), sql or "")
    with _EXEC_CACHE_LOCK:
        if key in _EXEC_CACHE:
            return _EXEC_CACHE[key]
    result = execute(sql, db_path)
    with _EXEC_CACHE_LOCK:
        _EXEC_CACHE[key] = result
    return result


def signature(rows: Any) -> str:
    if rows is None:
        return "error"
    values = sorted(
        (json.dumps(list(row), ensure_ascii=False, sort_keys=True) for row in rows)
    )
    return hashlib.sha256("\n".join(values).encode("utf-8")).hexdigest()[:16]


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--questions", type=Path, required=True)
    parser.add_argument("--results", type=Path, required=True)
    parser.add_argument("--db-root", type=Path, required=True)
    parser.add_argument("--out", type=Path, required=True)
    parser.add_argument("--workers", type=int, default=8)
    args = parser.parse_args()
    questions = {
        int(q["question_id"]): q
        for q in json.loads(args.questions.read_text(encoding="utf-8"))
    }
    results = {
        int(r["index"]): r
        for r in map(json.loads, args.results.read_text(encoding="utf-8").splitlines())
        if r
    }

    def check(pair: tuple[int, dict[str, Any]]) -> dict[str, Any]:
        index, row = pair
        q = questions[index]
        db_path = args.db_root / q["db_id"] / f"{q['db_id']}.sqlite"
        g_ok, gold, g_err = execute_cached(q["SQL"], db_path)
        p_ok, prior_rows, p_err = execute_cached(row.get("prior_selected_sql") or "", db_path)
        sol_ok, selected_rows, sel_err = execute_cached(row.get("selected_sql") or "", db_path)
        candidate_details = []
        candidate_signatures = set()
        solver_correct = 0
        executable = 0
        correct_ids = []
        solver_pool = (row.get("forge") or {}).get("solver_candidates") or []
        solver_by_branch = {
            str(x.get("branch_id")): str(x.get("solver_sql") or x.get("sql") or "")
            for x in solver_pool
        }
        for candidate in (row.get("forge") or {}).get("candidates") or []:
            sql = str(candidate.get("sql") or "")
            ok, rows, err = execute_cached(sql, db_path)
            is_correct = bool(g_ok and ok and rows == gold)
            if ok:
                executable += 1
                candidate_signatures.add(signature(rows))
            original = solver_by_branch.get(str(candidate.get("branch_id")), "")
            s_ok, s_rows, s_err = (
                execute_cached(original, db_path) if original else (False, None, "missing")
            )
            if g_ok and s_ok and s_rows == gold:
                solver_correct += 1
            if is_correct:
                correct_ids.append(str(candidate.get("branch_id")))
            candidate_details.append(
                {
                    "branch_id": candidate.get("branch_id"),
                    "executable": ok,
                    "correct": is_correct,
                    "solver_original_executable": s_ok,
                    "solver_original_correct": bool(g_ok and s_ok and s_rows == gold),
                    "changed_by_validation": bool(candidate.get("changed_by_validation")),
                    "verdict": (candidate.get("validation") or {}).get("verdict"),
                    "confidence": (candidate.get("validation") or {}).get("confidence"),
                    "result_signature": signature(rows) if ok else "",
                    "error": err[:200],
                    "solver_error": s_err[:200],
                }
            )
        prior_sig = signature(prior_rows) if p_ok else "prior_error"
        return {
            "index": index,
            "db_id": q["db_id"],
            "difficulty": q.get("difficulty"),
            "status": row.get("status"),
            "gold_ok": g_ok,
            "gold_exec_error": g_err[:200],
            "prior_correct": bool(g_ok and p_ok and prior_rows == gold),
            "prior_executable": p_ok,
            "prior_signature": prior_sig,
            "selected_branch_id": row.get("selected_branch_id"),
            "selected_correct": bool(g_ok and sol_ok and selected_rows == gold),
            "selected_exec_error": sel_err[:200],
            "selected_signature": signature(selected_rows) if sol_ok else "selected_error",
            "candidate_pool_oracle": bool(correct_ids),
            "correct_branch_ids": correct_ids,
            "candidate_total": len(candidate_details),
            "executable_candidates": executable,
            "solver_original_correct_candidates": solver_correct,
            "distinct_candidate_result_signatures": len(candidate_signatures),
            "contains_result_distinct_from_prior": any(
                d["result_signature"] and d["result_signature"] != prior_sig
                for d in candidate_details
            ),
            "candidate_details": candidate_details,
            "secs": row.get("secs"),
            "api_calls": (row.get("telemetry") or {}).get("api_calls"),
        }

    with ThreadPoolExecutor(max_workers=args.workers) as pool:
        details = list(pool.map(check, sorted(results.items())))
    details.sort(key=lambda x: x["index"])
    args.out.mkdir(parents=True, exist_ok=True)
    (args.out / "per_question.jsonl").write_text(
        "".join(json.dumps(x, ensure_ascii=False) + "\n" for x in details),
        encoding="utf-8",
    )
    valid = [x for x in details if x["gold_ok"]]
    total_candidates = sum(x["candidate_total"] for x in details)
    executable_candidates = sum(x["executable_candidates"] for x in details)
    summary = {
        "total": len(details),
        "gold_valid": len(valid),
        "status_ok": sum(x["status"] == "ok" for x in details),
        "prior_correct": sum(x["prior_correct"] for x in details),
        "selected_correct": sum(x["selected_correct"] for x in details),
        "candidate_pool_oracle": sum(x["candidate_pool_oracle"] for x in details),
        "oracle_net_vs_prior": sum(x["candidate_pool_oracle"] for x in details)
        - sum(x["prior_correct"] for x in details),
        "recovered_indexes": [
            x["index"] for x in details if x["candidate_pool_oracle"] and not x["prior_correct"]
        ],
        "solver_original_oracle": sum(x["solver_original_correct_candidates"] > 0 for x in details),
        "selected_recovered_indexes": [
            x["index"] for x in details if x["selected_correct"] and not x["prior_correct"]
        ],
        "questions_with_multiple_correct_candidates": sum(
            len(x["correct_branch_ids"]) > 1 for x in details
        ),
        "candidate_total": total_candidates,
        "candidate_executable": executable_candidates,
        "candidate_exec_rate": round(executable_candidates / total_candidates, 4)
        if total_candidates
        else 0.0,
        "branch_count_distribution": dict(
            sorted(Counter(str(x["candidate_total"]) for x in details).items())
        ),
        "mean_candidates_per_question": round(total_candidates / len(details), 2)
        if details
        else 0.0,
        "questions_with_result_distinct_from_prior": sum(
            x["contains_result_distinct_from_prior"] for x in details
        ),
        "mean_distinct_candidate_signatures": round(
            sum(x["distinct_candidate_result_signatures"] for x in details) / len(details), 2
        )
        if details
        else 0.0,
        "db_oracle": dict(
            sorted(
                Counter(x["db_id"] for x in details if x["candidate_pool_oracle"]).items()
            )
        ),
        "difficulty_oracle": dict(
            sorted(
                Counter(x["difficulty"] for x in details if x["candidate_pool_oracle"]).items()
            )
        ),
    }
    (args.out / "summary.json").write_text(
        json.dumps(summary, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
    )
    print(json.dumps(summary, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
