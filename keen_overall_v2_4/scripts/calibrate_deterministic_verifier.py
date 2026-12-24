#!/usr/bin/env python3
"""Offline precision check for the v2.1 deterministic pre-final verifier."""

from __future__ import annotations

import argparse
import json
import sys
from collections import Counter
from concurrent.futures import ThreadPoolExecutor, as_completed
from pathlib import Path


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument(
        "--run-root",
        type=Path,
        default=Path(
            "/data/keenSQL/bird_overall/runs/mini_dev2026_full500_v2_deepseek"
        ),
    )
    parser.add_argument(
        "--code-root",
        type=Path,
        default=Path("/data/keenSQL/bird_overall"),
    )
    parser.add_argument("--workers", type=int, default=8)
    parser.add_argument("--examples", type=int, default=0)
    args = parser.parse_args()

    sys.path.insert(0, str(args.code_root))
    from keen_overall_v2_4 import agent as A

    root = args.run_root
    questions = json.loads((root / "questions_all500.json").read_text())
    raw = {
        int(row["index"]): row
        for row in (
            json.loads(line)
            for line in (root / "run/results.jsonl").read_text().splitlines()
            if line.strip()
        )
    }
    evaluation = {
        int(row["index"]): row
        for row in (
            json.loads(line)
            for line in (root / "evaluation/per_question.jsonl")
            .read_text()
            .splitlines()
            if line.strip()
        )
    }
    schema_root = Path(
        "/data/keenSQL/bird_overall/runs/mini_dev2026_baseline/mschema"
    )
    db_root = Path("/data/keenSQL/dataset/bird-mini-dev/sqlite/dev_databases")
    cfg = A.AgentConfig(
        api_format="deepseek_anthropic",
        model="deepseek-flash",
        v2_inloop_verify=True,
        v2_audit=False,
        v2_inloop_max_repair=2,
    )

    def check(index: int):
        question = questions[index]
        row = raw[index]
        db_id = question["db_id"]
        schema = (schema_root / f"{db_id}.txt").read_text()
        contract = A.v2_answer_contract(question["question"], question.get("evidence") or "")
        plan = (row.get("v2") or {}).get("plan")
        context = {
            "question": question["question"],
            "evidence": question.get("evidence") or "",
            "schema_text": schema,
            "contract": contract,
            "plan": plan,
        }
        try:
            output = A.v2_verify_final_sql(
                context,
                str(row.get("sql") or ""),
                db_root / db_id / f"{db_id}.sqlite",
                db_id,
                cfg,
                A.new_telemetry(),
            )
        except Exception as exc:  # noqa: BLE001
            output = {"error": f"{type(exc).__name__}: {str(exc)[:300]}"}
        return index, bool(evaluation[index].get("v2_correct")), output

    results = []
    with ThreadPoolExecutor(max_workers=args.workers) as pool:
        futures = [pool.submit(check, index) for index in range(len(questions))]
        for future in as_completed(futures):
            results.append(future.result())
    results.sort()

    report = {}
    for label, correct in (("v2_wrong", False), ("v2_correct", True)):
        rows = [item for item in results if item[1] is correct]
        flagged = [item for item in rows if item[2].get("issues")]
        failures_to_run = [item for item in rows if item[2].get("error")]
        report[label] = {
            "n": len(rows),
            "flagged": len(flagged),
            "errors": len(failures_to_run),
            "issue_codes": dict(
                Counter(
                    issue.get("code")
                    for _, _, output in rows
                    for issue in (output.get("issues") or [])
                )
            ),
            "examples": [
                {
                    "index": index,
                    "db_id": evaluation[index].get("db_id"),
                    "category": (evaluation[index].get("v2_taxonomy") or {}).get(
                        "category"
                    ),
                    "issues": [
                        {"code": issue.get("code"), "message": issue.get("message")}
                        for issue in output.get("issues") or []
                    ],
                }
                for index, _, output in rows
                if output.get("issues")
            ],
        }
        if args.examples:
            report[label]["examples"] = report[label]["examples"][: args.examples]
    print(json.dumps(report, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
