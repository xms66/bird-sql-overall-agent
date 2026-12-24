#!/usr/bin/env python3
"""Paired v2.1 vs v2.2 comparison for the DeepSeek Mini-Dev 500 run."""

from __future__ import annotations

import argparse
import json
from collections import Counter
from datetime import datetime, timezone
from pathlib import Path


def rows_by_index(path: Path) -> dict[int, dict]:
    return {
        int(row["index"]): row
        for row in (
            json.loads(line)
            for line in path.read_text(encoding="utf-8").splitlines()
            if line.strip()
        )
    }


def estimate_cost(tokens: dict[str, int], peak: bool) -> float:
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
        "--old-root",
        type=Path,
        default=Path(
            "/data/keenSQL/bird_overall/runs/mini_dev2026_full500_v2_1_deepseek"
        ),
    )
    parser.add_argument(
        "--new-root",
        type=Path,
        default=Path(
            "/data/keenSQL/bird_overall/runs/mini_dev2026_full500_v2_2_final_deepseek"
        ),
    )
    parser.add_argument("--out", type=Path, required=True)
    args = parser.parse_args()

    old_eval = rows_by_index(args.old_root / "evaluation/per_question.jsonl")
    new_eval = rows_by_index(args.new_root / "evaluation/per_question.jsonl")
    old_raw = rows_by_index(args.old_root / "results.jsonl")
    new_raw = rows_by_index(args.new_root / "results.jsonl")
    indices = sorted(set(old_eval) & set(new_eval))
    old_ok = {i for i in indices if old_eval[i].get("v2_correct")}
    new_ok = {i for i in indices if new_eval[i].get("v2_correct")}
    recovered = sorted(new_ok - old_ok)
    regressed = sorted(old_ok - new_ok)

    def token_stats(raw: dict[int, dict]) -> dict:
        tokens = {
            "api_calls": sum(
                int((raw[i].get("telemetry") or {}).get("api_calls") or 0)
                for i in indices
            ),
            "cache_miss_input": sum(
                int((raw[i].get("telemetry") or {}).get("prompt_tokens") or 0)
                for i in indices
            ),
            "cache_hit_input": sum(
                int(
                    (raw[i].get("telemetry") or {}).get("cache_read_tokens")
                    or 0
                )
                for i in indices
            ),
            "cache_write_input": sum(
                int(
                    (raw[i].get("telemetry") or {}).get("cache_write_tokens")
                    or 0
                )
                for i in indices
            ),
            "output": sum(
                int((raw[i].get("telemetry") or {}).get("completion_tokens") or 0)
                for i in indices
            ),
        }
        offpeak = estimate_cost(tokens, peak=False)
        peak = estimate_cost(tokens, peak=True)
        return {
            **tokens,
            "estimated_cny_offpeak": round(offpeak, 4),
            "estimated_cny_peak": round(peak, 4),
            "estimated_cny_range": [round(offpeak, 4), round(peak, 4)],
        }

    inloop = {
        i: ((new_raw[i].get("v2") or {}).get("inloop_verification") or {})
        for i in indices
    }
    summary = {
        "generated_at": datetime.now(timezone.utc).isoformat(),
        "question_count": len(indices),
        "v2_1_correct": len(old_ok),
        "v2_2_correct": len(new_ok),
        "net_gain": len(new_ok) - len(old_ok),
        "both_correct": len(old_ok & new_ok),
        "only_new_correct_indices": recovered,
        "only_new_correct_count": len(recovered),
        "only_old_correct_indices": regressed,
        "only_old_correct_count": len(regressed),
        "both_wrong_count": len(indices) - len(old_ok | new_ok),
        "accuracy_old_pct": round(100 * len(old_ok) / len(indices), 2),
        "accuracy_new_pct": round(100 * len(new_ok) / len(indices), 2),
        "recovered_by_old_failure_category": dict(
            Counter(
                (old_eval[i].get("v2_taxonomy") or {}).get("category")
                for i in recovered
            )
        ),
        "regressed_by_new_failure_category": dict(
            Counter(
                (new_eval[i].get("v2_taxonomy") or {}).get("category")
                for i in regressed
            )
        ),
        "plan_available": {
            "old": sum(bool((old_raw[i].get("v2") or {}).get("plan")) for i in indices),
            "new": sum(bool((new_raw[i].get("v2") or {}).get("plan")) for i in indices),
        },
        "plan_retry_attempts": sum(
            int((new_raw[i].get("telemetry") or {}).get("v2_plan_retries") or 0)
            for i in indices
        ),
        "plan_retry_successes": sum(
            int(
                (new_raw[i].get("telemetry") or {}).get(
                    "v2_plan_retry_successes"
                )
                or 0
            )
            for i in indices
        ),
        "inloop": {
            "triggered_rows": sum(
                int(inloop[i].get("attempts") or 0) > 0 for i in indices
            ),
            "attempts": sum(int(inloop[i].get("attempts") or 0) for i in indices),
            "issue_codes": dict(
                Counter(
                    issue.get("code")
                    for i in indices
                    for check in (inloop[i].get("checks") or [])
                    for issue in (check.get("issues") or [])
                )
            ),
            "triggered_rows_that_recovered": sorted(
                i for i in recovered if int(inloop[i].get("attempts") or 0) > 0
            ),
            "triggered_rows_that_regressed": sorted(
                i for i in regressed if int(inloop[i].get("attempts") or 0) > 0
            ),
        },
        "statuses": {
            "old": dict(Counter(old_raw[i].get("status") for i in indices)),
            "new": dict(Counter(new_raw[i].get("status") for i in indices)),
        },
        "tokens_and_cost": {
            "old": token_stats(old_raw),
            "new": token_stats(new_raw),
        },
    }
    args.out.write_text(
        json.dumps(summary, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
    )
    print(json.dumps(summary, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
