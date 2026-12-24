#!/usr/bin/env python3
"""Replay the v2.6 selector over the frozen authentic v2.5 candidate pool."""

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
from keen_overall_v2_6 import selector_v26 as S  # noqa: E402


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--questions", type=Path, required=True)
    parser.add_argument("--v25-results", type=Path, required=True)
    parser.add_argument("--schema-dir", type=Path, required=True)
    parser.add_argument("--db-root", type=Path, required=True)
    parser.add_argument("--out", type=Path, required=True)
    parser.add_argument("--workers", type=int, default=12)
    parser.add_argument("--indices-file", type=Path)
    args = parser.parse_args()

    S.relax_readonly_values_validator()
    questions_list = json.loads(args.questions.read_text(encoding="utf-8"))
    questions = {int(q["question_id"]): q for q in questions_list}
    rows = {
        int(r["index"]): r
        for r in map(
            json.loads,
            args.v25_results.read_text(encoding="utf-8").splitlines(),
        )
        if r
    }
    wanted = (
        sorted(set(json.loads(args.indices_file.read_text(encoding="utf-8"))))
        if args.indices_file
        else sorted(rows)
    )
    cfg = A.AgentConfig(
        api_format="deepseek_anthropic",
        model="deepseek-flash",
        max_tokens=12288,
        v2_second_pass=False,
    )

    def rescore(index: int) -> dict[str, Any]:
        started = time.time()
        old = rows[index]
        q = questions[index]
        question = str(q["question"])
        evidence = str(q.get("evidence") or "")
        db_id = str(q["db_id"])
        db_file = args.db_root / db_id / f"{db_id}.sqlite"
        schema_text = (args.schema_dir / f"{db_id}.txt").read_text(encoding="utf-8")
        contract = S.build_contract_v26(question, evidence)
        base_sql = str(old.get("base_sql") or "")
        new_sql = str(old.get("new_sql") or "")
        context = {
            "question": question,
            "evidence": evidence,
            "schema_text": schema_text,
            "contract": contract,
            "plan": None,
        }
        base_score, new_score, pair_signals = S.score_pair_v26(
            base_sql,
            new_sql,
            question,
            evidence,
            contract,
            context,
            db_file,
            db_id,
            cfg,
        )
        replace, reason = S.choose_v26(
            base_sql, new_sql, base_score, new_score, question, contract
        )
        selected_sql = new_sql if replace else base_sql
        return {
            "index": index,
            "question_id": index,
            "db_id": db_id,
            "status": "ok",
            "selected": "v2.6_spec_agent" if replace else "v2.6_v2.4_base",
            "replace": replace,
            "reason": reason,
            "v2_5_selected": old.get("selected"),
            "v2_5_selected_sql": old.get("selected_sql"),
            "base_sql": base_sql,
            "new_sql": new_sql,
            "selected_sql": selected_sql,
            "sql": selected_sql,
            "contract_v26": contract,
            "base_score": base_score,
            "new_score": new_score,
            "v26_pair_signals": pair_signals,
            "telemetry": {"api_calls": 0},
            "secs": round(time.time() - started, 2),
        }

    args.out.mkdir(parents=True, exist_ok=True)
    output_path = args.out / "results.jsonl"
    temporary = args.out / "results.jsonl.tmp"
    with ThreadPoolExecutor(max_workers=args.workers) as pool, temporary.open(
        "w", encoding="utf-8"
    ) as handle:
        for row in pool.map(rescore, wanted):
            handle.write(json.dumps(row, ensure_ascii=False) + "\n")
            print(
                row["index"],
                row["selected"],
                row["base_score"]["score"],
                row["new_score"]["score"],
                row["v26_pair_signals"],
                flush=True,
            )
    temporary.replace(output_path)
    print(f"wrote {output_path} ({len(wanted)} rows)", flush=True)


if __name__ == "__main__":
    main()
