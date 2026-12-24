#!/usr/bin/env python3
"""Two-role experimental workflow on a fixed unit sample.

Role 1: Semantic Spec Agent (no candidate SQL anchoring).
Code executes its read-only probes.
Role 2: Spec SQL Agent solves from the verified specification.
v2.4 deterministic scorer decides whether the new SQL may replace the baseline.
"""

from __future__ import annotations

import argparse
import json
import os
import sys
import threading
import time
from concurrent.futures import FIRST_COMPLETED, ThreadPoolExecutor, wait
from pathlib import Path
from typing import Any

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from keen_overall_v2_4 import agent as A  # noqa: E402
from keen_overall_v2_4 import rerank as R  # noqa: E402
from keen_overall_v2_4 import v2_contract as V2  # noqa: E402


SPEC_SYSTEM = """You are a semantic specification specialist for SQLite BIRD questions.
Do not write the final answer SQL. Read the question, Evidence and full M-Schema.
Produce a detailed machine-checkable specification covering:
- counted/measured unit, canonical entity key, DISTINCT need and denominator;
- join path, driving rows and whether unmatched entities must be retained;
- every filter, quantifier (exists/not exists/only/all/any), NULL and placeholder policy;
- temporal semantics (exact day, range, latest/as-of snapshot, local time);
- unit normalization (0..1 ratio vs 0..100 percent), rounding and output types;
- output columns, row cardinality and tie behavior.
When a database value convention is uncertain, request at most FOUR read-only SQLite
SELECT probes that return compact evidence. Do not request writes.
Keep every string field concise (<=200 characters), lists <=6 items, and return only
the strict JSON object below. Prefer 1-3 focused probes over long prose.
Return strict JSON:
{
 "spec": {
  "counted_unit": "...",
  "canonical_key": "table.column or null",
  "grain_and_distinct": "...",
  "joins_and_driving_rows": "...",
  "filters_and_quantifiers": ["..."],
  "null_and_placeholder_policy": "...",
  "temporal_semantics": "...",
  "units_and_rounding": "...",
  "output_shape_and_ties": "...",
  "risks": ["..."]
 },
 "probes": [{"purpose": "...", "sql": "SELECT ..."}]
}"""

SPEC_COMPACT_SYSTEM = """Return ONLY compact strict JSON, no prose and no markdown.
Keys: counted_unit, canonical_key, grain, joins, filters_quantifiers, null_policy,
time_semantics, units, output, risks, probes. Each string <=100 chars, each list <=4 items.
Probes contains at most ONE read-only SELECT. Do not write the final answer SQL."""

SOLVER_SYSTEM = """You are a SQL specialist solving from a verified semantic specification.
Use the Question, Evidence, M-Schema, specification and probe observations.
Follow exact schema names and SQLite semantics. Return strict JSON only:
{"sql":"one complete executable WITH/SELECT statement","reason":"..."}.
Do not invent values contradicted by probe evidence."""


def _complete_json(llm: A.DeepSeekLLM, cfg: A.AgentConfig, messages: list[dict], max_tokens: int):
    total = A.new_telemetry()
    last_raw, last_finish = "", None
    budgets = [max_tokens]
    if max_tokens < 16384:
        budgets.append(16384)
    for budget in budgets:
        call_tele = A.new_telemetry()
        raw, finish = llm.complete(messages, 0.0, call_tele, max_tokens=budget)
        for key, value in call_tele.items():
            if isinstance(value, (int, float)):
                total[key] = total.get(key, 0) + value
        obj = V2.parse_json_object(raw)
        last_raw, last_finish = raw, finish
        if obj is not None:
            return obj, raw, finish, total
    return None, last_raw, last_finish, total


def tie_prefer_new(
    base_sql: str,
    new_sql: str,
    question: str,
    contract: dict[str, Any],
) -> tuple[bool, str]:
    """Release equal-score replacement only on a narrow verifiable SQL delta."""
    b = (base_sql or "").lower()
    n = (new_sql or "").lower()
    q = (question or "").lower()
    if contract.get("avoid_unstated_null_filter"):
        b_null = len(A.re.findall(r"\bis\s+not\s+null\b", b))
        n_null = len(A.re.findall(r"\bis\s+not\s+null\b", n))
        if b_null >= 3 and n_null < b_null:
            return True, f"removed_{b_null-n_null}_unstated_not_null_guards"
    if A.re.search(r"\b(?:fastest|elapsed|time|lap|q3)\b", q):
        base_round = ("round(" in b and "* 1000" in b) or ("round(" in b and "*1000" in b)
        new_exact = bool(A.re.search(r"instr\s*\([^)]*'\.'|instr\s*\([^)]*\"\.\"|substr\s*\([^)]*'\.", n))
        if base_round and new_exact:
            return True, "exact_fractional_time_parsing"
    if A.re.search(r"\bcard type\b", q):
        base_plural_type = bool(A.re.search(r"(?:[a-z_]+\.)?[`\"\[]?types[`\"\]]?\b", b))
        new_singular_type = bool(A.re.search(r"(?:[a-z_]+\.)?[`\"\[]?type[`\"\]]?\b", n))
        if base_plural_type and new_singular_type:
            return True, "singular_card_type_column"
    return False, ""


def solve_one(
    index: int,
    question: dict[str, Any],
    base_row: dict[str, Any],
    schema_root: Path,
    db_root: Path,
    llm: A.DeepSeekLLM,
    cfg: A.AgentConfig,
) -> dict[str, Any]:
    db_id = question["db_id"]
    db_file = db_root / db_id / f"{db_id}.sqlite"
    schema_text = (schema_root / f"{db_id}.txt").read_text(encoding="utf-8")
    contract = A.v2_answer_contract(question["question"], question.get("evidence") or "")
    base_sql = str(base_row["sql"])
    telemetry = A.new_telemetry()
    started = time.time()

    spec_messages = [
        {"role": "system", "content": SPEC_SYSTEM},
        {
            "role": "user",
            "content": (
                f"Question:\n{question['question']}\n\n"
                f"Evidence:\n{question.get('evidence') or ''}\n\n"
                f"Answer Contract:\n{V2.contract_text(contract)}\n\n"
                f"Full M-Schema:\n{schema_text}"
            ),
        },
    ]
    spec_obj, spec_raw, spec_finish, spec_tele = _complete_json(
        llm, cfg, spec_messages, 12288
    )
    telemetry = spec_tele
    if not spec_obj or not isinstance(spec_obj.get("spec"), dict):
        # Truncation fallback: request a flat, very short specification rather
        # than retrying the verbose schema at an even larger output budget.
        compact_messages = [
            {"role": "system", "content": SPEC_COMPACT_SYSTEM},
            {
                "role": "user",
                "content": (
                    f"Question:\n{question['question']}\n\n"
                    f"Evidence:\n{question.get('evidence') or ''}\n\n"
                    f"Relevant schema:\n{V2.relevant_schema(schema_text, '') or schema_text[:20000]}"
                ),
            },
        ]
        compact_obj, compact_raw, compact_finish, compact_tele = _complete_json(
            llm, cfg, compact_messages, 16384
        )
        for key, value in compact_tele.items():
            if isinstance(value, (int, float)):
                telemetry[key] = telemetry.get(key, 0) + value
        if isinstance(compact_obj, dict):
            spec_obj = {
                "spec": compact_obj.get("spec")
                if isinstance(compact_obj.get("spec"), dict)
                else compact_obj,
                "probes": compact_obj.get("probes") or [],
            }
            spec_raw = compact_raw
            spec_finish = compact_finish
    if not spec_obj or not isinstance(spec_obj.get("spec"), dict):
        return {
            "index": index,
            "status": "spec_parse_failed",
            "finish": spec_finish,
            "raw": spec_raw[:2000],
            "base_sql": base_sql,
            "selected_sql": base_sql,
            "selected": "v2.4_base",
            "telemetry": telemetry,
        }
    spec = spec_obj["spec"]
    probes_out = []
    for probe in (spec_obj.get("probes") or [])[:4]:
        if isinstance(probe, str):
            probe = {"purpose": "compact specification probe", "sql": probe}
        if not isinstance(probe, dict):
            continue
        sql = str(probe.get("sql") or "").strip()
        if not sql or not sql.lower().lstrip().startswith(("select", "with")):
            continue
        execution = A.v2_execute_sql(sql, db_file, db_id, 12)
        probes_out.append(
            {
                "purpose": str(probe.get("purpose") or "")[:240],
                "sql": sql,
                "execution": A._execution_brief(execution, sample_rows=12),
            }
        )
    solve_messages = [
        {"role": "system", "content": SOLVER_SYSTEM},
        {
            "role": "user",
            "content": (
                f"Question:\n{question['question']}\n\n"
                f"Evidence:\n{question.get('evidence') or ''}\n\n"
                f"Full M-Schema:\n{schema_text}\n\n"
                f"Semantic specification:\n{json.dumps(spec, ensure_ascii=False, indent=2)}\n\n"
                f"Probe observations:\n{json.dumps(probes_out, ensure_ascii=False, indent=2)}"
            ),
        },
    ]
    solve_obj, solve_raw, solve_finish, solve_tele = _complete_json(
        llm, cfg, solve_messages, 12288
    )
    for key, value in solve_tele.items():
        if isinstance(value, (int, float)):
            telemetry[key] = telemetry.get(key, 0) + value
    new_sql = str((solve_obj or {}).get("sql") or "").strip()
    if not new_sql:
        return {
            "index": index,
            "status": "solver_parse_failed",
            "spec": spec,
            "probes": probes_out,
            "finish": solve_finish,
            "raw": solve_raw[:2000],
            "base_sql": base_sql,
            "selected_sql": base_sql,
            "selected": "v2.4_base",
            "telemetry": telemetry,
        }

    v2_context = {
        "question": question["question"],
        "evidence": question.get("evidence") or "",
        "schema_text": schema_text,
        "contract": contract,
        "plan": (base_row.get("v2") or {}).get("plan"),
    }
    base_score = R.score_candidate(
        base_sql, question["question"], contract, v2_context, db_file, db_id, cfg
    )
    new_score = R.score_candidate(
        new_sql, question["question"], contract, v2_context, db_file, db_id, cfg
    )
    bonus, bonus_signals = R.differential_bonus(
        base_sql,
        new_sql,
        question["question"],
        contract,
        new_score.get("execution") or {},
    )
    new_score["score"] += bonus
    new_score["signals"].extend(bonus_signals)
    base_hard = {
        str(x.get("code"))
        for x in base_score.get("issues") or []
        if R.ISSUE_PENALTY.get(str(x.get("code")), 0) >= 4
    }
    new_hard = {
        str(x.get("code"))
        for x in new_score.get("issues") or []
        if R.ISSUE_PENALTY.get(str(x.get("code")), 0) >= 4
    }
    tie_ok, tie_reason = (
        tie_prefer_new(base_sql, new_sql, question["question"], contract)
        if new_score["score"] == base_score["score"]
        else (False, "")
    )
    replace = (
        A.normalize_sql(new_sql) != A.normalize_sql(base_sql)
        and new_hard.issubset(base_hard)
        and (new_score["score"] > base_score["score"] or tie_ok)
    )
    return {
        "index": index,
        "status": "ok",
        "spec": spec,
        "probes": probes_out,
        "new_sql": new_sql,
        "new_score": new_score,
        "base_score": base_score,
        "replace": replace,
        "tie_rule": tie_reason,
        "base_sql": base_sql,
        "selected_sql": new_sql if replace else base_sql,
        "selected": "spec_agent" if replace else "v2.4_base",
        "telemetry": telemetry,
        "secs": round(time.time() - started, 1),
    }


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--questions", type=Path, required=True)
    parser.add_argument("--base-results", type=Path, required=True)
    parser.add_argument("--db-root", type=Path, required=True)
    parser.add_argument("--schema-dir", type=Path, required=True)
    parser.add_argument("--subset-file", type=Path, required=True)
    parser.add_argument("--out", type=Path, required=True)
    parser.add_argument("--workers", type=int, default=10)
    args = parser.parse_args()
    key = os.environ.get("DEEPSEEK_API_KEY", "").strip()
    if not key:
        raise SystemExit("DEEPSEEK_API_KEY is not set")
    questions = json.loads(args.questions.read_text(encoding="utf-8"))
    base = {
        int(r["index"]): r
        for r in map(
            json.loads,
            args.base_results.read_text(encoding="utf-8").splitlines(),
        )
    }
    wanted = sorted(set(json.loads(args.subset_file.read_text(encoding="utf-8"))))
    args.out.mkdir(parents=True, exist_ok=True)
    path = args.out / "results.jsonl"
    done = set()
    if path.exists():
        done = {
            int(row["index"])
            for row in (json.loads(x) for x in path.read_text().splitlines() if x.strip())
            if row.get("status") == "ok"
        }
    cfg = A.AgentConfig(
        api_format="deepseek_anthropic",
        model="deepseek-flash",
        max_tokens=12288,
        v2_second_pass=False,
    )
    llm = A.DeepSeekLLM(cfg, key)
    lock = threading.Lock()

    def record(row: dict[str, Any]) -> None:
        with lock, path.open("a", encoding="utf-8") as f:
            f.write(json.dumps(row, ensure_ascii=False) + "\n")
            print(row["index"], row["status"], row["selected"], flush=True)

    with ThreadPoolExecutor(max_workers=args.workers) as pool:
        futures = [
            pool.submit(
                solve_one,
                i,
                questions[i],
                base[i],
                args.schema_dir,
                args.db_root,
                llm,
                cfg,
            )
            for i in wanted
            if i not in done
        ]
        for future in futures:
            record(future.result())


if __name__ == "__main__":
    main()
