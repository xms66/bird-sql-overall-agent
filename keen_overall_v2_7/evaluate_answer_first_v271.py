#!/usr/bin/env python3
"""Evaluate v2.7.1 answer-first outputs after predictions are frozen.

Separates:
1. whether the target answer itself equals gold;
2. whether a SQL candidate reproduces that target / equals gold;
3. whether failure came from problem solving or SQL realization.
"""

from __future__ import annotations

import argparse
import json
import sqlite3
import threading
import time
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Any

from keen_overall_v2_7.answer_first_v271 import same_rows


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
        return True, [list(r) for r in rows], ""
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
        db_path = args.db_root / q["db_id"] / f"{q['db_id']}.sqlite"
        g_ok, gold, g_err = cached(q["SQL"], db_path)
        p_ok, prior_rows, p_err = cached(row.get("prior_selected_sql") or "", db_path)
        s_ok, selected_rows, s_err = cached(row.get("selected_sql") or "", db_path)
        af = row.get("answer_first") or {}
        target = af.get("answer_target") or {}
        target_rows = target.get("rows")
        target_correct = bool(g_ok and target_rows is not None and same_rows(target_rows, gold))
        selected_matches_target = bool(s_ok and target_rows is not None and same_rows(selected_rows, target_rows))
        selected_correct = bool(g_ok and s_ok and same_rows(selected_rows, gold))
        cand_details = []
        oracle_ids = []
        source_query_correct = False
        realizer_any_correct = False
        for c in af.get("candidates") or []:
            ok, rows, err = cached(str(c.get("sql") or ""), db_path)
            matches_target = bool(ok and target_rows is not None and same_rows(rows, target_rows))
            correct = bool(g_ok and ok and same_rows(rows, gold))
            if correct:
                oracle_ids.append(str(c.get("candidate_id")))
            if c.get("source") == "answer_source_query" and correct:
                source_query_correct = True
            if str(c.get("source") or "").startswith("realizer") and correct:
                realizer_any_correct = True
            cand_details.append(
                {
                    "candidate_id": c.get("candidate_id"),
                    "source": c.get("source"),
                    "executable": ok,
                    "matches_target": matches_target,
                    "correct": correct,
                    "error": err[:180],
                }
            )
        prior_correct = bool(g_ok and p_ok and same_rows(prior_rows, gold))
        if not target_correct and not selected_correct:
            failure_stage = "answer_solving_failed"
        elif target_correct and not selected_correct:
            failure_stage = "sql_realization_failed"
        elif not target_correct and selected_correct:
            failure_stage = "answer_target_wrong_but_sql_correct"
        elif target_correct and selected_correct:
            failure_stage = "both_correct"
        else:
            failure_stage = "other"
        return {
            "index": index,
            "db_id": q["db_id"],
            "difficulty": q.get("difficulty"),
            "status": row.get("status"),
            "gold_ok": g_ok,
            "gold_error": g_err[:160],
            "prior_correct": prior_correct,
            "target_answer_correct": target_correct,
            "target_source": target.get("target_source"),
            "target_row_count": len(target_rows) if isinstance(target_rows, list) else None,
            "selected_sql": row.get("selected_sql"),
            "selected_candidate_id": row.get("selected_candidate_id"),
            "selected_matches_target": selected_matches_target,
            "selected_correct": selected_correct,
            "selected_error": s_err[:160],
            "candidate_pool_oracle": bool(oracle_ids),
            "oracle_candidate_ids": oracle_ids,
            "source_query_candidate_correct": source_query_correct,
            "realizer_candidate_correct": realizer_any_correct,
            "candidate_details": cand_details,
            "failure_stage": failure_stage,
            "secs": row.get("secs"),
            "api_calls": (row.get("telemetry") or {}).get("api_calls"),
            "warnings": af.get("warnings") or [],
        }

    with ThreadPoolExecutor(max_workers=args.workers) as pool:
        details = list(pool.map(check, sorted(results.items())))
    details.sort(key=lambda x: x["index"])
    args.out.mkdir(parents=True, exist_ok=True)
    (args.out / "per_question.jsonl").write_text(
        "".join(json.dumps(x, ensure_ascii=False) + "\n" for x in details), encoding="utf-8"
    )
    valid = [x for x in details if x["gold_ok"]]
    source_counts = Counter(x["target_source"] for x in valid)
    summary = {
        "total": len(details),
        "gold_valid": len(valid),
        "status_ok": sum(x["status"] == "ok" for x in details),
        "prior_correct": sum(x["prior_correct"] for x in details),
        "target_answer_correct": sum(x["target_answer_correct"] for x in details),
        "target_answer_accuracy": round(sum(x["target_answer_correct"] for x in details) / max(1, len(valid)), 4),
        "selected_correct": sum(x["selected_correct"] for x in details),
        "candidate_pool_oracle": sum(x["candidate_pool_oracle"] for x in details),
        "selected_matches_target": sum(x["selected_matches_target"] for x in details),
        "source_query_candidate_correct": sum(x["source_query_candidate_correct"] for x in details),
        "realizer_candidate_correct": sum(x["realizer_candidate_correct"] for x in details),
        "recovered_indexes": [x["index"] for x in valid if x["candidate_pool_oracle"] and not x["prior_correct"]],
        "selected_recovered_indexes": [x["index"] for x in valid if x["selected_correct"] and not x["prior_correct"]],
        "failure_stages": dict(Counter(x["failure_stage"] for x in details)),
        "target_source_counts": dict(source_counts),
        "target_correct_by_source": {
            s: {
                "total": sum(x["target_source"] == s for x in valid),
                "correct": sum(x["target_source"] == s and x["target_answer_correct"] for x in valid),
            }
            for s in sorted(source_counts)
        },
        "db_oracle": dict(sorted(Counter(x["db_id"] for x in valid if x["candidate_pool_oracle"]).items())),
        "difficulty_oracle": dict(sorted(Counter(x["difficulty"] for x in valid if x["candidate_pool_oracle"]).items())),
    }
    (args.out / "summary.json").write_text(
        json.dumps(summary, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
    )
    print(json.dumps(summary, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
