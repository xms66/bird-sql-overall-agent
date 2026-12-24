#!/usr/bin/env python3
"""Fixed-seed v2.2 development sample from v2.1 wrong answers."""

from __future__ import annotations

import argparse
import json
import random
from pathlib import Path


QUOTAS = {
    "superhero": 7,
    "financial": 4,
    "student_club": 4,
    "card_games": 3,
    "thrombosis_prediction": 3,
    "california_schools": 2,
    "formula_1": 2,
    "european_football_2": 2,
    "codebase_community": 1,
    "debit_card_specializing": 1,
    "toxicology": 1,
}


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument(
        "--v2-evaluation",
        type=Path,
        default=Path(
            "/data/keenSQL/bird_overall/runs/mini_dev2026_full500_v2_1_deepseek/evaluation/per_question.jsonl"
        ),
    )
    parser.add_argument("--out", type=Path, required=True)
    parser.add_argument("--seed", type=int, default=20261223)
    args = parser.parse_args()
    rows = [
        json.loads(line)
        for line in args.v2_evaluation.read_text(encoding="utf-8").splitlines()
        if line.strip()
    ]
    wrong = {}
    for row in rows:
        if not row.get("v2_correct"):
            wrong.setdefault(row["db_id"], []).append(int(row["index"]))
    rng = random.Random(args.seed)
    selected = []
    manifest = []
    for db, quota in QUOTAS.items():
        pool = sorted(wrong.get(db, []))
        rng.shuffle(pool)
        chosen = sorted(pool[:quota])
        selected.extend(chosen)
        manifest.append({"db_id": db, "wrong": len(pool), "selected": len(chosen), "indices": chosen})
    selected = sorted(selected)
    if len(selected) != 30 or len(set(selected)) != 30:
        raise RuntimeError(f"bad selection: {selected}")
    args.out.parent.mkdir(parents=True, exist_ok=True)
    args.out.write_text(json.dumps(selected, indent=2) + "\n", encoding="utf-8")
    (args.out.parent / "selection_manifest.json").write_text(
        json.dumps({"seed": args.seed, "indices": selected, "strata": manifest}, indent=2) + "\n",
        encoding="utf-8",
    )
    print(json.dumps({"count": len(selected), "indices": selected}))


if __name__ == "__main__":
    main()
