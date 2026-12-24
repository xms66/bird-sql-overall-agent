#!/usr/bin/env python3
"""Fixed-seed, taxonomy-stratified selection from DeepSeek+v2 wrong answers."""

from __future__ import annotations

import argparse
import json
import math
import random
from collections import Counter
from pathlib import Path


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument(
        "--v2-root",
        type=Path,
        default=Path(
            "/data/keenSQL/bird_overall/runs/mini_dev2026_full500_v2_deepseek"
        ),
    )
    parser.add_argument("--out", type=Path, required=True)
    parser.add_argument("--seed", type=int, default=20261223)
    args = parser.parse_args()

    raw = {
        int(row["index"]): row
        for row in (
            json.loads(line)
            for line in (args.v2_root / "run/results.jsonl")
            .read_text()
            .splitlines()
            if line.strip()
        )
    }
    evaluation = {
        int(row["index"]): row
        for row in (
            json.loads(line)
            for line in (args.v2_root / "evaluation/per_question.jsonl")
            .read_text()
            .splitlines()
            if line.strip()
        )
    }
    wrong = [i for i in sorted(evaluation) if not evaluation[i].get("v2_correct")]
    population = len(wrong)
    strata: dict[tuple[str, bool], list[int]] = {}
    for index in wrong:
        category = (evaluation[index].get("v2_taxonomy") or {}).get(
            "category", "unknown"
        )
        plan_available = bool((raw[index].get("v2") or {}).get("plan"))
        strata.setdefault((category, plan_available), []).append(index)

    category_counts = Counter(
        (evaluation[i].get("v2_taxonomy") or {}).get("category", "unknown")
        for i in wrong
    )
    quotas = {
        category: (count * 50) // population
        for category, count in category_counts.items()
    }
    remainders = {
        category: (count * 50) % population
        for category, count in category_counts.items()
    }
    for category, _ in sorted(remainders.items(), key=lambda item: (-item[1], item[0]))[
        : 50 - sum(quotas.values())
    ]:
        quotas[category] += 1

    rng = random.Random(args.seed)
    selected: list[int] = []
    manifest = []
    for category in sorted(quotas):
        with_plan = strata.get((category, True), [])
        without_plan = strata.get((category, False), [])
        quota = quotas[category]
        # Preserve the category's plan-failure prevalence using largest remainder.
        no_plan_quota = round(quota * len(without_plan) / max(1, len(with_plan) + len(without_plan)))
        yes_plan_quota = quota - no_plan_quota
        chosen = []
        for pool_plan, pool, take in (
            (True, with_plan, yes_plan_quota),
            (False, without_plan, no_plan_quota),
        ):
            shuffled = list(pool)
            rng.shuffle(shuffled)
            picked = shuffled[:take]
            chosen.extend(picked)
            manifest.append(
                {
                    "category": category,
                    "v2_plan_available": pool_plan,
                    "population": len(pool),
                    "selected": len(picked),
                    "indices": picked,
                }
            )
        selected.extend(chosen)

    selected = sorted(selected)
    if len(selected) != 50 or len(set(selected)) != 50:
        raise RuntimeError(f"bad selection: {len(selected)} rows, {len(set(selected))} unique")
    args.out.write_text(json.dumps(selected, indent=2) + "\n", encoding="utf-8")
    (args.out.parent / "selection_manifest.json").write_text(
        json.dumps(
            {
                "seed": args.seed,
                "population": population,
                "selected_count": len(selected),
                "category_quotas": quotas,
                "strata": manifest,
                "indices": selected,
            },
            indent=2,
        )
        + "\n",
        encoding="utf-8",
    )
    print(json.dumps({"count": len(selected), "quotas": quotas, "indices": selected}))


if __name__ == "__main__":
    main()
