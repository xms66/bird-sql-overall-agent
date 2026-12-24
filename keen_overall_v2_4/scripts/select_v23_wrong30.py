#!/usr/bin/env python3
"""Fixed-seed sample from v2.2 final wrong answers for v2.3 reranker."""

from __future__ import annotations

import argparse
import json
import random
from collections import Counter
from pathlib import Path


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--v22-evaluation", type=Path, required=True)
    parser.add_argument("--out", type=Path, required=True)
    parser.add_argument("--seed", type=int, default=20261224)
    args = parser.parse_args()
    rows = [
        json.loads(line)
        for line in args.v22_evaluation.read_text(encoding="utf-8").splitlines()
        if line.strip()
    ]
    wrong = [row for row in rows if not row.get("v2_correct")]
    by_db: dict[str, list[int]] = {}
    for row in wrong:
        by_db.setdefault(row["db_id"], []).append(int(row["index"]))
    total = len(wrong)
    quotas = {db: len(items) * 30 // total for db, items in by_db.items()}
    remainders = {db: len(items) * 30 % total for db, items in by_db.items()}
    for db, _ in sorted(remainders.items(), key=lambda item: (-item[1], item[0]))[
        : 30 - sum(quotas.values())
    ]:
        quotas[db] += 1
    rng = random.Random(args.seed)
    selected: list[int] = []
    strata = []
    for db in sorted(by_db):
        pool = list(by_db[db])
        rng.shuffle(pool)
        chosen = sorted(pool[: quotas[db]])
        selected.extend(chosen)
        strata.append({"db_id": db, "wrong": len(pool), "selected": quotas[db], "indices": chosen})
    selected.sort()
    args.out.parent.mkdir(parents=True, exist_ok=True)
    args.out.write_text(json.dumps(selected, indent=2) + "\n", encoding="utf-8")
    (args.out.parent / "selection_manifest.json").write_text(
        json.dumps(
            {
                "seed": args.seed,
                "population_wrong": total,
                "category_counts": dict(
                    Counter(
                        (row.get("v2_taxonomy") or {}).get("category") for row in wrong
                    )
                ),
                "indices": selected,
                "strata": strata,
            },
            indent=2,
        )
        + "\n",
        encoding="utf-8",
    )
    print(json.dumps({"count": len(selected), "indices": selected}))


if __name__ == "__main__":
    main()
