#!/usr/bin/env python3
"""Fixed-seed stratified sample from v2.3 final wrong answers."""

from __future__ import annotations

import argparse
import json
import random
from collections import Counter
from pathlib import Path


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--error-audit", type=Path, required=True)
    parser.add_argument("--out", type=Path, required=True)
    parser.add_argument("--seed", type=int, default=20261224)
    args = parser.parse_args()
    rows = [json.loads(x) for x in args.error_audit.read_text().splitlines() if x.strip()]
    by_db: dict[str, list[int]] = {}
    for row in rows:
        by_db.setdefault(row["db_id"], []).append(int(row["index"]))
    total = len(rows)
    quotas = {db: len(items) * 30 // total for db, items in by_db.items()}
    rem = {db: len(items) * 30 % total for db, items in by_db.items()}
    for db, _ in sorted(rem.items(), key=lambda item: (-item[1], item[0]))[:30 - sum(quotas.values())]:
        quotas[db] += 1
    rng = random.Random(args.seed)
    selected, strata = [], []
    for db in sorted(by_db):
        pool = list(by_db[db])
        rng.shuffle(pool)
        chosen = sorted(pool[:quotas[db]])
        selected.extend(chosen)
        strata.append({"db_id": db, "wrong": len(pool), "selected": quotas[db], "indices": chosen})
    selected.sort()
    args.out.parent.mkdir(parents=True, exist_ok=True)
    args.out.write_text(json.dumps(selected, indent=2) + "\n")
    (args.out.parent / "selection_manifest.json").write_text(
        json.dumps({"seed": args.seed, "population": total, "indices": selected, "strata": strata}, indent=2) + "\n"
    )
    print(json.dumps({"count": len(selected), "indices": selected}))


if __name__ == "__main__":
    main()
