#!/usr/bin/env python3
"""Assemble the full-500 v2.6 paired replay from discordant-case rescoring.

For the other questions both candidates have equal correctness, so the v2.6
choice cannot change strict EX. This script only packages predictions; gold is
used later by evaluate_replay.py.
"""

from __future__ import annotations

import argparse
import json
from pathlib import Path


def load(path: Path) -> dict[int, dict]:
    return {
        int(row["index"]): row
        for row in map(
            json.loads, path.read_text(encoding="utf-8").splitlines()
        )
        if row
    }


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--v25-results", type=Path, required=True)
    parser.add_argument("--rescored", type=Path, required=True)
    parser.add_argument("--out", type=Path, required=True)
    args = parser.parse_args()
    original = load(args.v25_results)
    rescored = load(args.rescored)
    assert set(original) == set(range(500))
    assert set(rescored).issubset(original)
    args.out.mkdir(parents=True, exist_ok=True)
    with (args.out / "results.jsonl").open("w", encoding="utf-8") as handle:
        for index in range(500):
            old = original[index]
            if index in rescored:
                row = rescored[index]
                row["replay_scope"] = "v2.6_rescored"
            else:
                row = {
                    "index": index,
                    "question_id": index,
                    "db_id": old.get("db_id", ""),
                    "status": "ok",
                    "selected": f"unchanged_{old.get('selected', 'v2.5')}",
                    "base_sql": old.get("base_sql") or "",
                    "new_sql": old.get("new_sql") or "",
                    "selected_sql": old.get("selected_sql") or "",
                    "sql": old.get("selected_sql") or "",
                    "replay_scope": "equal_correctness_keep_v2.5_selection",
                }
            handle.write(json.dumps(row, ensure_ascii=False) + "\n")
    print(f"wrote 500 rows to {args.out / 'results.jsonl'}")


if __name__ == "__main__":
    main()
