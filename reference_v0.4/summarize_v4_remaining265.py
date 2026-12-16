#!/usr/bin/env python3
"""Summarize Schema Router v4 results for the remaining 265 Dev questions."""

from __future__ import annotations

import argparse
import json
import os
from collections import defaultdict
from datetime import datetime, timezone
from pathlib import Path
from typing import Any


PACKAGE_DIR = Path(__file__).resolve().parent


def usage_cost(usage: dict[str, Any]) -> float:
    try:
        return float(usage.get("cost") or 0.0)
    except Exception:
        return 0.0


def record_cost(record: dict[str, Any]) -> float:
    total = 0.0
    for usage in record.get("router_usage", []) or []:
        total += usage_cost(usage)
    for candidate in record.get("candidates", []) or []:
        total += usage_cost(candidate.get("usage", {}))
    total += usage_cost(record.get("judge_usage", {}))
    return total


def pct(numerator: int, denominator: int) -> float:
    return round(100.0 * numerator / denominator, 2) if denominator else 0.0


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument(
        "--run-dir",
        default=str(
            Path.cwd() / "runs" / "schema_router_v4_remaining265"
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
    args = parser.parse_args()

    run_dir = Path(args.run_dir)
    indices = [
        int(item)
        for item in json.loads(
            (run_dir / "indices.json").read_text(encoding="utf-8")
        )
    ]
    dev = json.loads(Path(args.dev).read_text(encoding="utf-8"))
    cleaned = json.loads(Path(args.cleaned).read_text(encoding="utf-8"))
    clean_pairs = {
        (item.get("question"), item.get("db_id")) for item in cleaned
    }
    by_id = {int(item["question_id"]): item for item in dev}

    records: dict[int, dict[str, Any]] = {}
    for index in indices:
        path = run_dir / "items" / f"{index}.jsonl"
        if not path.exists():
            continue
        for line in path.read_text(encoding="utf-8").splitlines():
            if not line.strip():
                continue
            record = json.loads(line)
            if record.get("index") == index and "error" not in record:
                records[index] = record
                break

    clean_available = {
        index
        for index in indices
        if (
            by_id[index].get("question"),
            by_id[index].get("db_id"),
        )
        in clean_pairs
    }
    completed = [records[index] for index in indices if index in records]
    clean_completed = [
        records[index] for index in indices
        if index in records and index in clean_available
    ]

    candidates = [
        candidate
        for record in completed
        for candidate in record.get("candidates", [])
    ]
    executed_ok = sum(
        bool(candidate.get("execution", {}).get("ok"))
        for candidate in candidates
    )
    total_cost = sum(record_cost(record) for record in completed)

    def bucket_summary(bucket_records: list[dict[str, Any]]) -> dict[str, Any]:
        return {
            "completed": len(bucket_records),
            "old_any_correct": sum(
                bool(record.get("old_any_correct")) for record in bucket_records
            ),
            "old_judge_correct": sum(
                bool(record.get("old_judge_correct")) for record in bucket_records
            ),
            "cleaned_any_correct": sum(
                bool(record.get("cleaned_any_correct")) for record in bucket_records
            ),
            "cleaned_judge_correct": sum(
                bool(record.get("cleaned_judge_correct"))
                for record in bucket_records
            ),
        }

    by_db: dict[str, list[dict[str, Any]]] = defaultdict(list)
    by_difficulty: dict[str, list[dict[str, Any]]] = defaultdict(list)
    for record in completed:
        by_db[record["db_id"]].append(record)
        by_difficulty[str(record.get("difficulty"))].append(record)

    old_any = sum(bool(r.get("old_any_correct")) for r in completed)
    old_judge = sum(bool(r.get("old_judge_correct")) for r in completed)
    clean_any = sum(
        bool(r.get("cleaned_any_correct")) for r in clean_completed
    )
    clean_judge = sum(
        bool(r.get("cleaned_judge_correct")) for r in clean_completed
    )

    summary = {
        "generated_at": datetime.now(timezone.utc).isoformat(),
        "total_planned": len(indices),
        "completed": len(completed),
        "missing": len(indices) - len(completed),
        "completion_rate_pct": pct(len(completed), len(indices)),
        "original_dev": {
            "denominator": len(completed),
            "any_correct": old_any,
            "any_correct_pct": pct(old_any, len(completed)),
            "judge_correct": old_judge,
            "judge_correct_pct": pct(old_judge, len(completed)),
        },
        "cleaned_dev1106": {
            "available_in_planned": len(clean_available),
            "completed_available": len(clean_completed),
            "any_correct": clean_any,
            "any_correct_pct": pct(clean_any, len(clean_completed)),
            "judge_correct": clean_judge,
            "judge_correct_pct": pct(clean_judge, len(clean_completed)),
        },
        "candidate_stats": {
            "total_candidates": len(candidates),
            "executed_ok": executed_ok,
            "execution_ok_pct": pct(executed_ok, len(candidates)),
            "judge_parse_ok": sum(
                bool(record.get("judge_parse_ok")) for record in completed
            ),
        },
        "cost": {
            "total_usd": round(total_cost, 4),
            "per_completed_question_usd": round(
                total_cost / len(completed), 4
            )
            if completed else 0.0,
        },
        "by_db": {
            db: bucket_summary(items) for db, items in sorted(by_db.items())
        },
        "by_difficulty": {
            difficulty: bucket_summary(items)
            for difficulty, items in sorted(by_difficulty.items())
        },
    }
    (run_dir / "summary.json").write_text(
        json.dumps(summary, ensure_ascii=False, indent=2),
        encoding="utf-8",
    )

    per_question = []
    for index in indices:
        record = records.get(index)
        question = by_id[index]
        per_question.append(
            {
                "index": index,
                "db_id": question.get("db_id"),
                "difficulty": question.get("difficulty"),
                "completed": record is not None,
                "old_any_correct": bool(
                    record and record.get("old_any_correct")
                ),
                "old_judge_correct": bool(
                    record and record.get("old_judge_correct")
                ),
                "cleaned_gold_available": index in clean_available,
                "cleaned_any_correct": bool(
                    record and index in clean_available
                    and record.get("cleaned_any_correct")
                ),
                "cleaned_judge_correct": bool(
                    record and index in clean_available
                    and record.get("cleaned_judge_correct")
                ),
                "candidate_count": (
                    len(record.get("candidates", [])) if record else 0
                ),
                "judge_choice_tag": (
                    (record.get("judge_choice") or {}).get("tag")
                    if record else None
                ),
            }
        )
    with (run_dir / "per_question_summary.jsonl").open(
        "w", encoding="utf-8"
    ) as stream:
        for item in per_question:
            stream.write(json.dumps(item, ensure_ascii=False) + "\n")

    report_lines = [
        "# Schema Router v4 剩余 265 题评测总结",
        "",
        f"- 计划题目：{len(indices)}",
        f"- 已完成：{len(completed)}",
        f"- 原始 Dev gold：任一候选正确 {old_any}/{len(completed)} "
        f"({pct(old_any, len(completed))}%)，"
        f"裁决正确 {old_judge}/{len(completed)} "
        f"({pct(old_judge, len(completed))}%)",
        f"- Dev 1106 gold：可匹配 {len(clean_completed)} 题，"
        f"任一候选正确 {clean_any}/{len(clean_completed)} "
        f"({pct(clean_any, len(clean_completed))}%)，"
        f"裁决正确 {clean_judge}/{len(clean_completed)} "
        f"({pct(clean_judge, len(clean_completed))}%)",
        f"- 候选执行成功：{executed_ok}/{len(candidates)}",
        f"- 总成本：${total_cost:.4f}",
        "",
        "## 按数据库",
        "",
        "| DB | 完成 | 原始候选对 | 原始裁决对 | 清理候选对 | 清理裁决对 |",
        "|---|---:|---:|---:|---:|---:|",
    ]
    for db, item in sorted(by_db.items()):
        summary_item = bucket_summary(item)
        report_lines.append(
            f"| {db} | {summary_item['completed']} | "
            f"{summary_item['old_any_correct']} | "
            f"{summary_item['old_judge_correct']} | "
            f"{summary_item['cleaned_any_correct']} | "
            f"{summary_item['cleaned_judge_correct']} |"
        )
    report_lines += [
        "",
        "## 按难度",
        "",
        "| 难度 | 完成 | 原始候选对 | 原始裁决对 | 清理候选对 | 清理裁决对 |",
        "|---|---:|---:|---:|---:|---:|",
    ]
    for difficulty, item in sorted(by_difficulty.items()):
        summary_item = bucket_summary(item)
        report_lines.append(
            f"| {difficulty} | {summary_item['completed']} | "
            f"{summary_item['old_any_correct']} | "
            f"{summary_item['old_judge_correct']} | "
            f"{summary_item['cleaned_any_correct']} | "
            f"{summary_item['cleaned_judge_correct']} |"
        )
    (run_dir / "report.md").write_text(
        "\n".join(report_lines) + "\n",
        encoding="utf-8",
    )
    print(json.dumps(summary, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
