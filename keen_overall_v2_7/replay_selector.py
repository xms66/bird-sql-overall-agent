#!/usr/bin/env python3
"""Deterministic v2.7 selector replay on the authentic fresh v2.6 candidate pool."""

from __future__ import annotations

import argparse
import json
import sys
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Any

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from keen_overall_v2_4 import agent as A  # noqa: E402
from keen_overall_v2_6 import selector_v26 as S26  # noqa: E402
from keen_overall_v2_7 import selector_v27 as S27  # noqa: E402


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--questions", type=Path, required=True)
    parser.add_argument("--prior-results", type=Path, required=True)
    parser.add_argument("--schema-dir", type=Path, required=True)
    parser.add_argument("--db-root", type=Path, required=True)
    parser.add_argument("--out", type=Path, required=True)
    parser.add_argument("--workers", type=int, default=10)
    args = parser.parse_args()

    S26.relax_readonly_values_validator()
    questions = {
        int(q["question_id"]): q
        for q in json.loads(args.questions.read_text(encoding="utf-8"))
    }
    prior_rows = {
        int(r["index"]): r
        for r in map(
            json.loads,
            args.prior_results.read_text(encoding="utf-8").splitlines(),
        )
        if r
    }
    cfg = A.AgentConfig(
        api_format="deepseek_anthropic",
        model="deepseek-flash",
        max_tokens=12288,
        v2_second_pass=False,
    )

    def rescore(index: int) -> dict[str, Any]:
        started = time.time()
        prior = prior_rows[index]
        q = questions[index]
        db_id = str(q["db_id"])
        db_file = args.db_root / db_id / f"{db_id}.sqlite"
        schema_text = (args.schema_dir / f"{db_id}.txt").read_text(encoding="utf-8")
        question = str(q["question"])
        evidence = str(q.get("evidence") or "")
        base_sql = str(prior.get("base_sql") or "")
        new_sql = str(prior.get("new_sql") or "")
        contract, base_score, new_score, signals = S27.score_pair_v27(
            base_sql,
            new_sql,
            question,
            evidence,
            schema_text,
            prior.get("spec"),
            {
                "question": question,
                "evidence": evidence,
                "schema_text": schema_text,
                "contract": None,
                "plan": None,
            },
            db_file,
            db_id,
            cfg,
        )
        replace, _ = S26.choose_v26(
            base_sql, new_sql, base_score, new_score, question, contract
        )
        selected_sql = new_sql if replace else base_sql
        return {
            "index": index,
            "status": "ok",
            "prior_selected_sql": str(prior.get("selected_sql") or ""),
            "prior_selected": prior.get("selected"),
            "selected_sql": selected_sql,
            "sql": selected_sql,
            "selected": "v2.7_selector_spec" if replace else "v2.7_selector_base",
            "replace": replace,
            "contract_v27": contract,
            "base_score": base_score,
            "new_score": new_score,
            "v27_signals": signals,
            "secs": round(time.time() - started, 2),
        }

    args.out.mkdir(parents=True, exist_ok=True)
    with ThreadPoolExecutor(max_workers=args.workers) as pool:
        results = list(pool.map(rescore, sorted(prior_rows)))
    with (args.out / "results.jsonl").open("w", encoding="utf-8") as handle:
        for result in results:
            handle.write(json.dumps(result, ensure_ascii=False) + "\n")
    print(f"wrote {len(results)} rows to {args.out / 'results.jsonl'}")


if __name__ == "__main__":
    main()
