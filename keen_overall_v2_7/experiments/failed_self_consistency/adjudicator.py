#!/usr/bin/env python3
"""Structured, blind, execution-grounded adjudicator over candidate result clusters.

The adjudicator is the same DeepSeek model. It sees the question, Evidence,
schema and shuffled candidate result groups (representative SQL + rows), but
no mode labels, no original candidate order and no gold. It selects one group;
if the API/parse fails it safely keeps the prior v2.6 answer.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import sys
import threading
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from pathlib import Path
from typing import Any

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from keen_overall_v2_4 import agent as A  # noqa: E402
from keen_overall_v2_6 import selector_v26 as S26  # noqa: E402
from keen_overall_v2_7 import self_consistency as SC  # noqa: E402


JUDGE_SYSTEM = """You are a strict relational-query answer auditor for SQLite.
You receive a question, oracle Evidence, the full M-Schema, and several candidate
result groups. Each group contains a representative SQL and the actual rows it
returns. Candidate groups have mutually different result sets. Order and labels
are randomized and carry no meaning; do not vote by majority.

Independently audit the requested semantics:
- exact output columns, types, rounding/format and row grain;
- driving rows and join cardinality;
- every filter, strict/inclusive boundary, negation, NULL and placeholder rule;
- aggregation key, DISTINCT entity key, denominator and whether zero rows count;
- same-record versus independent-record predicates;
- extremum/tie handling and all requested rows;
- whether the SQL silently invents assumptions not present in the question.

Only one group can match the exact answer-table semantics. Choose it even if it
appears only once and all other groups agree. Return strict JSON only:
{"choice": <1-based integer>, "reason": "<concise semantic justification>"}"""

JUDGE_SYSTEM_REFUTER = """You are a skeptical counterexample specialist auditing SQLite answers.
You receive a question, oracle Evidence, full M-Schema and several candidate result
groups in random order. Groups with multiple supporters may share the same model bias;
popularity is not evidence of correctness. Your task is to refute each popular group
by finding one concrete mismatch with an explicit word, threshold, quantifier, NULL
rule, join grain, denominator, tie requirement or output type in the question.

Independently derive the expected rows. Select the one group whose SQL and actual rows
survive this refutation. If all but one groups contain an invented assumption, choose
the surviving group even when it has only one supporter.
Return strict JSON only: {"choice": <1-based integer>, "reason": "<concrete refutation>"}"""

JUDGE_SYSTEM_EXECUTION = """You are an execution semantics reviewer for SQLite text-to-SQL.
You see the question, oracle Evidence, M-Schema and randomized groups of actual SQL
and returned rows. Do not follow majority or SQL style. Reconstruct the required table:
column order/types, row cardinality, grouping key, distinctness, zero preservation,
filter boundaries, tie expansion and whether predicates must match one record.

For every group identify the exact operator/join/grouping difference that changes its
returned table. Select the group matching the requested relational semantics. Explain
why competing groups' rows are wrong, not why the SQL looks plausible.
Return strict JSON only: {"choice": <1-based integer>, "reason": "<execution comparison>"}"""

SYSTEM_VARIANTS = {
    "auditor": JUDGE_SYSTEM,
    "refuter": JUDGE_SYSTEM_REFUTER,
    "execution": JUDGE_SYSTEM_EXECUTION,
}


def load_jsonl(path: Path) -> dict[int, dict[str, Any]]:
    return {
        int(row["index"]): row
        for row in map(
            json.loads, path.read_text(encoding="utf-8").splitlines()
        )
        if row
    }


def make_groups(row: dict[str, Any], db_file: Path) -> list[dict[str, Any]]:
    executable = []
    for candidate in row.get("candidate_summaries") or []:
        if not candidate.get("ok"):
            continue
        execution = SC.execute_full(str(candidate["sql"]), db_file)
        if execution.get("ok"):
            executable.append({"candidate": candidate, "execution": execution})
    clusters: list[list[dict[str, Any]]] = []
    assigned: set[int] = set()
    for i, item in enumerate(executable):
        if i in assigned:
            continue
        members = [item]
        assigned.add(i)
        for j in range(i + 1, len(executable)):
            if j in assigned:
                continue
            if SC.same_result(item["execution"], executable[j]["execution"]):
                members.append(executable[j])
                assigned.add(j)
        clusters.append(members)
    groups = []
    for items in clusters:
        members = [item["candidate"] for item in items]
        representative = min(
            members, key=lambda c: len(" ".join(str(c["sql"]).split()))
        )
        execution = next(
            item["execution"]
            for item in items
            if item["candidate"] is representative
        )
        rows = sorted(execution["rows"], key=repr)
        sample = [
            [None if value is None else str(value) for value in result]
            for result in rows[:15]
        ]
        groups.append(
            {
                "support": len(members),
                "modes": [c["mode"] for c in members],
                "sql": representative["sql"],
                "row_count": len(rows),
                "rows_preview_15": sample,
                "truncated_preview": len(rows) > 15,
            }
        )
    return groups


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--questions", type=Path, required=True)
    parser.add_argument("--schema-dir", type=Path, required=True)
    parser.add_argument("--db-root", type=Path, required=True)
    parser.add_argument("--input", type=Path, action="append", required=True)
    parser.add_argument("--out", type=Path, required=True)
    parser.add_argument("--workers", type=int, default=8)
    parser.add_argument("--variant", choices=sorted(SYSTEM_VARIANTS), default="auditor")
    parser.add_argument("--temperature", type=float, default=0.0)
    parser.add_argument("--shuffle-salt", type=int, default=0)
    args = parser.parse_args()

    key = os.environ.get("DEEPSEEK_API_KEY", "").strip()
    if not key:
        raise SystemExit("DEEPSEEK_API_KEY is not set")
    S26.relax_readonly_values_validator()
    questions = {
        int(q["question_id"]): q
        for q in json.loads(args.questions.read_text(encoding="utf-8"))
    }
    inputs: dict[int, dict[str, Any]] = {}
    for path in args.input:
        inputs.update(load_jsonl(path))
    args.out.mkdir(parents=True, exist_ok=True)
    cfg = A.AgentConfig(
        api_format="deepseek_anthropic",
        model="deepseek-flash",
        max_tokens=12288,
        v2_second_pass=False,
    )
    llm = A.DeepSeekLLM(cfg, key)
    write_lock = threading.Lock()
    output_path = args.out / "results.jsonl"
    checkpoint = args.out / "judgments.jsonl"
    done: dict[int, dict[str, Any]] = {}
    if checkpoint.exists():
        done = load_jsonl(checkpoint)

    def judge(index: int) -> dict[str, Any]:
        started = time.time()
        q = questions[index]
        prior = inputs[index]
        db_id = str(q["db_id"])
        db_file = args.db_root / db_id / f"{db_id}.sqlite"
        groups = make_groups(prior, db_file)
        # Stable per-question shuffle; mode names/support are hidden from the judge.
        order = sorted(
            groups,
            key=lambda g: hashlib.sha256(
                f"{args.variant}:{args.shuffle_salt}:{index}:{g['sql']}".encode("utf-8")
            ).hexdigest(),
        )
        visible = [
            {
                "id": position + 1,
                "sql": group["sql"],
                "row_count": group["row_count"],
                "rows_preview": group["rows_preview_15"],
                "rows_truncated": group["truncated_preview"],
            }
            for position, group in enumerate(order)
        ]
        schema_text = (args.schema_dir / f"{db_id}.txt").read_text(encoding="utf-8")
        messages = [
            {"role": "system", "content": SYSTEM_VARIANTS[args.variant]},
            {
                "role": "user",
                "content": (
                    f"Question:\n{q['question']}\n\n"
                    f"Oracle Evidence:\n{q.get('evidence') or ''}\n\n"
                    f"Full M-Schema:\n{schema_text}\n\n"
                    "Candidate result groups (random order):\n"
                    f"{json.dumps(visible, ensure_ascii=False, indent=2)}"
                ),
            },
        ]
        error = ""
        obj = None
        raw = ""
        finish = None
        tele = A.new_telemetry()
        try:
            obj, raw, finish, tele = SC.complete_json(
                llm, messages, temperature=args.temperature, max_tokens=12288
            )
            if obj is None:
                error = "json_parse_failed"
        except Exception as exc:  # noqa: BLE001
            error = f"{type(exc).__name__}: {str(exc)[:400]}"
        choice = None
        if isinstance(obj, dict):
            try:
                choice = int(obj.get("choice"))
            except (TypeError, ValueError):
                choice = None
        valid = bool(choice and 1 <= choice <= len(order))
        if valid:
            selected = order[choice - 1]
            selected_sql = str(selected["sql"])
            judgment = "judge_choice"
        else:
            selected_sql = str(prior["selected_sql"])
            judgment = "v2.6_fallback"
            if not error:
                error = f"invalid_choice:{obj.get('choice') if isinstance(obj, dict) else None}"
        return {
            "index": index,
            "status": "ok",
            "prior_selected_sql": str(prior["selected_sql"]),
            "prior_selected": (
                "v2.7_judge" if valid else "v2.6_fallback"
            ),
            "selected_sql": selected_sql,
            "sql": selected_sql,
            "selected": judgment,
            "judge": {
                "choice": choice,
                "variant": args.variant,
                "temperature": args.temperature,
                "shuffle_salt": args.shuffle_salt,
                "reason": (
                    str(obj.get("reason") or "")[:2000]
                    if isinstance(obj, dict)
                    else ""
                ),
                "n_groups": len(order),
                "error": error,
                "finish": finish,
                "raw": raw[:1500],
                "seconds": round(time.time() - started, 2),
            },
            "consensus": {
                "max_cluster_size": None,
                "n_executable_unique": None,
            },
            "candidate_summaries": prior.get("candidate_summaries") or [],
            "telemetry": tele,
        }

    pending = [index for index in sorted(inputs) if index not in done]
    print(f"judge: total={len(inputs)} cached={len(done)} pending={len(pending)}", flush=True)
    with ThreadPoolExecutor(max_workers=args.workers) as pool:
        futures = {pool.submit(judge, i): i for i in pending}
        for future in as_completed(futures):
            row = future.result()
            with write_lock:
                with checkpoint.open("a", encoding="utf-8") as handle:
                    handle.write(json.dumps(row, ensure_ascii=False) + "\n")
            done[int(row["index"])] = row
            print(
                row["index"],
                row["selected"],
                row["judge"]["choice"],
                row["judge"]["n_groups"],
                row["judge"]["seconds"],
                flush=True,
            )
    temp = output_path.with_suffix(".jsonl.tmp")
    with temp.open("w", encoding="utf-8") as handle:
        for index in sorted(inputs):
            handle.write(json.dumps(done[index], ensure_ascii=False) + "\n")
    temp.replace(output_path)
    print(f"wrote {output_path} ({len(done)} rows)", flush=True)


if __name__ == "__main__":
    main()
