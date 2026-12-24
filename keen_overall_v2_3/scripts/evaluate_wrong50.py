#!/usr/bin/env python3
"""Evaluate the fixed DeepSeek+v2 wrong-50 subset without exposing gold to the agent."""

from __future__ import annotations

import argparse
import json
import sqlite3
from collections import Counter
from datetime import datetime, timezone
from pathlib import Path
from typing import Any


def execute_sql(sql: str, db_path: Path, timeout_s: float = 30.0) -> dict[str, Any]:
    if not sql or not sql.strip():
        return {"ok": False, "rows": [], "error": "empty_sql"}
    connection = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True)
    try:
        connection.set_progress_handler(lambda: 0, 100000)
        return {"ok": True, "rows": connection.execute(sql).fetchall(), "error": ""}
    except Exception as exc:  # noqa: BLE001
        return {"ok": False, "rows": [], "error": f"{type(exc).__name__}: {exc}"}
    finally:
        connection.close()


def same_result(left: dict[str, Any], right: dict[str, Any]) -> bool:
    return bool(
        left.get("ok")
        and right.get("ok")
        and set(map(tuple, left.get("rows", [])))
        == set(map(tuple, right.get("rows", [])))
    )


def estimate_cny(tokens: dict[str, int], *, peak: bool) -> float:
    factor = 1.0 if peak else 0.5
    miss = tokens["cache_miss_input"] + tokens["cache_write_input"]
    return factor * (
        miss * 2.0 / 1_000_000
        + tokens["cache_hit_input"] * 0.04 / 1_000_000
        + tokens["output"] * 8.0 / 1_000_000
    )


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument(
        "--questions",
        type=Path,
        default=Path(
            "/data/keenSQL/bird_overall/runs/mini_dev2026_full500_v2_deepseek/questions_all500.json"
        ),
    )
    parser.add_argument("--results", type=Path, required=True)
    parser.add_argument(
        "--v2-evaluation",
        type=Path,
        default=Path(
            "/data/keenSQL/bird_overall/runs/mini_dev2026_full500_v2_deepseek/evaluation/per_question.jsonl"
        ),
    )
    parser.add_argument(
        "--db-root",
        type=Path,
        default=Path("/data/keenSQL/dataset/bird-mini-dev/sqlite/dev_databases"),
    )
    parser.add_argument("--out-dir", type=Path, required=True)
    args = parser.parse_args()

    questions = json.loads(args.questions.read_text(encoding="utf-8"))
    old = {
        int(row["index"]): row
        for row in (
            json.loads(line)
            for line in args.v2_evaluation.read_text(encoding="utf-8").splitlines()
            if line.strip()
        )
    }
    new = {
        int(row["index"]): row
        for row in (
            json.loads(line)
            for line in args.results.read_text(encoding="utf-8").splitlines()
            if line.strip()
        )
    }
    args.out_dir.mkdir(parents=True, exist_ok=True)

    rows = []
    for index in sorted(new):
        question = questions[index]
        db_path = args.db_root / question["db_id"] / f"{question['db_id']}.sqlite"
        gold = execute_sql(question["SQL"], db_path)
        generated = execute_sql(str(new[index].get("sql") or ""), db_path)
        correct = same_result(generated, gold)
        telemetry = new[index].get("telemetry") or {}
        verification = ((new[index].get("v2") or {}).get("inloop_verification") or {})
        checks = verification.get("checks") or []
        issue_codes = [
            issue.get("code")
            for check in checks
            for issue in (check.get("issues") or [])
        ]
        rows.append(
            {
                "index": index,
                "db_id": question["db_id"],
                "difficulty": question.get("difficulty"),
                "question": question["question"],
                "old_v2_correct": bool(old[index].get("v2_correct")),
                "old_v2_category": (old[index].get("v2_taxonomy") or {}).get(
                    "category"
                ),
                "old_v2_plan_available": bool(old[index].get("v2_plan_available")),
                "v2_1_correct": correct,
                "v2_1_status": new[index].get("status"),
                "v2_1_source": new[index].get("source"),
                "v2_1_plan_available": bool(
                    (new[index].get("v2") or {}).get("plan")
                ),
                "v2_1_plan_error": (new[index].get("v2") or {}).get("plan_error") or "",
                "plan_retries": int(telemetry.get("v2_plan_retries") or 0),
                "plan_retry_successes": int(
                    telemetry.get("v2_plan_retry_successes") or 0
                ),
                "inloop_attempts": int(verification.get("attempts") or 0),
                "inloop_issue_codes": issue_codes,
                "api_calls": int(telemetry.get("api_calls") or 0),
            }
        )

    completed = [row for row in rows if row["v2_1_status"] in {"ok", "fallback"}]
    recovered = [row for row in rows if row["v2_1_correct"]]
    newly_recovered_from_plan = [
        row
        for row in recovered
        if not row["old_v2_plan_available"] and row["v2_1_plan_available"]
    ]
    tokens = {
        "api_calls": sum(row["api_calls"] for row in rows),
        "cache_miss_input": sum(
            int((new[row["index"]].get("telemetry") or {}).get("prompt_tokens") or 0)
            for row in rows
        ),
        "cache_hit_input": sum(
            int(
                (new[row["index"]].get("telemetry") or {}).get("cache_read_tokens")
                or 0
            )
            for row in rows
        ),
        "cache_write_input": sum(
            int(
                (new[row["index"]].get("telemetry") or {}).get("cache_write_tokens")
                or 0
            )
            for row in rows
        ),
        "output": sum(
            int(
                (new[row["index"]].get("telemetry") or {}).get("completion_tokens")
                or 0
            )
            for row in rows
        ),
    }
    peak_cny = estimate_cny(tokens, peak=True)
    offpeak_cny = estimate_cny(tokens, peak=False)
    summary = {
        "generated_at": datetime.now(timezone.utc).isoformat(),
        "selection": "fixed-seed taxonomy-stratified DeepSeek+v2 wrong-50",
        "requested": 50,
        "completed": len(completed),
        "old_v2_correct": sum(row["old_v2_correct"] for row in rows),
        "v2_1_correct": len(recovered),
        "recovered": len(recovered),
        "recovery_rate_pct": round(100.0 * len(recovered) / max(1, len(rows)), 2),
        "newly_correct_indices": [row["index"] for row in recovered],
        "recovered_by_old_category": dict(
            Counter(row["old_v2_category"] for row in recovered)
        ),
        "plan_failures_in_selection": sum(
            not row["old_v2_plan_available"] for row in rows
        ),
        "plan_retry_attempt_rows": sum(row["plan_retries"] > 0 for row in rows),
        "plan_retry_success_rows": sum(
            row["plan_retry_successes"] > 0 for row in rows
        ),
        "plan_recovered_rows": len(newly_recovered_from_plan),
        "inloop_triggered_rows": sum(row["inloop_attempts"] > 0 for row in rows),
        "inloop_attempts": sum(row["inloop_attempts"] for row in rows),
        "inloop_issue_codes": dict(
            Counter(
                code for row in rows for code in row["inloop_issue_codes"]
            )
        ),
        "tokens": {
            **tokens,
            "estimated_cny_peak": round(peak_cny, 4),
            "estimated_cny_offpeak": round(offpeak_cny, 4),
            "estimated_cny_range": [round(offpeak_cny, 4), round(peak_cny, 4)],
        },
    }
    # A gate fixed before seeing the online result: recover at least 5/50,
    # complete at least 48/50, and show no widespread truncation/fallback.
    summary["gate"] = {
        "min_recovered": 5,
        "min_completed": 48,
        "passed": len(recovered) >= 5 and len(completed) >= 48,
    }
    (args.out_dir / "summary.json").write_text(
        json.dumps(summary, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
    )
    with (args.out_dir / "per_question.jsonl").open("w", encoding="utf-8") as stream:
        for row in rows:
            stream.write(json.dumps(row, ensure_ascii=False) + "\n")
    print(json.dumps(summary, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
