#!/usr/bin/env python3
"""Prepare the 265 remaining BIRD Dev baseline-error indices."""

from __future__ import annotations

import argparse
import json
import os
from collections import Counter
from datetime import datetime, timezone
from pathlib import Path


EXPERIMENT_TEN = {
    81,
    130,
    259,
    349,
    602,
    908,
    1061,
    1113,
    1243,
    1287,
}
PACKAGE_DIR = Path(__file__).resolve().parent


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument(
        "--per-question",
        default=os.environ.get(
            "BIRD_BASELINE_PER_QUESTION",
            str(PACKAGE_DIR / "data" / "baseline_per_question.jsonl"),
        ),
    )
    parser.add_argument(
        "--dev",
        default=os.environ.get(
            "BIRD_DEV_PATH", str(PACKAGE_DIR / "data" / "dev.json")
        ),
    )
    parser.add_argument(
        "--cleaned",
        default=os.environ.get(
            "BIRD_CLEANED_DEV_PATH",
            str(PACKAGE_DIR / "data" / "dev_20251106.json"),
        ),
    )
    parser.add_argument(
        "--run-dir",
        default=str(
            Path.cwd() / "runs" / "schema_router_v4_remaining265"
        ),
    )
    parser.add_argument(
        "--exclude",
        default=",".join(str(item) for item in sorted(EXPERIMENT_TEN)),
    )
    args = parser.parse_args()

    run_dir = Path(args.run_dir)
    run_dir.mkdir(parents=True, exist_ok=True)
    dev = json.loads(Path(args.dev).read_text(encoding="utf-8"))
    cleaned = json.loads(Path(args.cleaned).read_text(encoding="utf-8"))
    per_question = [
        json.loads(line)
        for line in Path(args.per_question).read_text(encoding="utf-8").splitlines()
        if line.strip()
    ]
    wrong = [
        int(item["question_id"])
        for item in per_question
        if item.get("correct") == 0 and item.get("gold_status") == "ok"
    ]
    excluded = {int(item) for item in args.exclude.split(",") if item.strip()}
    remaining = [idx for idx in wrong if idx not in excluded]

    by_question_id = {int(item["question_id"]): item for item in dev}
    if any(idx not in by_question_id for idx in remaining):
        missing = [idx for idx in remaining if idx not in by_question_id]
        raise SystemExit(f"Missing question IDs in dev: {missing[:10]}")

    clean_pairs = {
        (item.get("question"), item.get("db_id")) for item in cleaned
    }
    clean_available = [
        idx
        for idx in remaining
        if (
            by_question_id[idx].get("question"),
            by_question_id[idx].get("db_id"),
        )
        in clean_pairs
    ]

    (run_dir / "indices.json").write_text(
        json.dumps(remaining, ensure_ascii=False, indent=2),
        encoding="utf-8",
    )
    metadata = {
        "created_at": datetime.now(timezone.utc).isoformat(),
        "source": args.per_question,
        "baseline_rule": "correct == 0 and gold_status == 'ok'",
        "baseline_wrong_count": len(wrong),
        "excluded_experiment_indices": sorted(excluded),
        "remaining_count": len(remaining),
        "clean_gold_available_count": len(clean_available),
        "clean_gold_missing_indices": [
            idx for idx in remaining if idx not in set(clean_available)
        ],
        "db_distribution": dict(
            sorted(
                Counter(by_question_id[idx]["db_id"] for idx in remaining).items()
            )
        ),
        "difficulty_distribution": dict(
            sorted(
                Counter(
                    by_question_id[idx].get("difficulty") for idx in remaining
                ).items()
            )
        ),
    }
    (run_dir / "metadata.json").write_text(
        json.dumps(metadata, ensure_ascii=False, indent=2),
        encoding="utf-8",
    )
    print(json.dumps(metadata, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
