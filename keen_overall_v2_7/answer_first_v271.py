#!/usr/bin/env python3
"""v2.7.1 experiment: determine the answer first, then realize it as SQL.

This layer consumes a frozen v2.7 result (semantic spec + already executed
probes). It does NOT receive gold:

1. Answer Agent: using Question/Evidence/M-Schema plus v2.7 spec/probes,
   determine the exact answer table. It may issue new read-only queries. An
   answer can be:
     - promoted from an executed probe/query that already returns the answer;
     - stated explicitly as typed JSON rows after investigation.
2. Realizer Agent: write one SQLite SQL whose ACTUAL result reproduces the
   target answer table. If execution differs, repair only the SQL first.
3. Candidate pool keeps both the answer-bearing source query (if any) and
   realized SQL versions. The final candidate is the executed SQL satisfying
   the target answer whenever one exists.

Evaluation (separate script) checks:
- target answer == gold result;
- realized SQL result == target answer;
- final SQL == gold result.
This separates problem-solving failure from SQL-translation failure.
"""

from __future__ import annotations

import argparse
import copy
import json
import math
import os
import re
import sys
import threading
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from pathlib import Path
from typing import Any

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from keen_overall_v2_4 import agent as A  # noqa: E402
from keen_overall_v2_7 import candidate_forge as CF  # noqa: E402
from keen_overall_v2_7 import execution_repair as ER  # noqa: E402


ANSWER_SOLVER_SYSTEM = """You are an answer-solving agent for SQLite BIRD questions.
Your goal is to determine the exact FINAL ANSWER, not merely to write report SQL.
You already receive a frozen v2.7 semantic analysis and its executed probe results.
Treat those as prior evidence but re-check anything that looks inconsistent.

You may use the database with read-only queries. Use them to inspect/compute facts
that determine the answer, including counts, values, joins, domains, duplicates,
aggregates, dates or ties when needed. Up to FOUR new query actions are allowed.

Available actions (strict JSON only, one per turn):
1. {"action":"query","sql":"SELECT ...","reason":"how this determines the answer"}
   A compact read-only diagnostic/computational query. Its real result is returned.
2. {"action":"answer","answer":{
      "columns":["col1", "..."],
      "rows":[[value, ...], ...],
      "source_query_id":"Q1 or P2 or null",
      "derivation":"concise evidence-based reasoning",
      "confidence":0.0
   }}
   Finish answer solving.
   - If an existing executed probe/query already returns the requested answer,
     set source_query_id to its id; its real full result will be the target.
     rows may be omitted in that case.
   - Otherwise put the exact typed answer rows in rows (for example [[42]] for
     one scalar integer). Do not put explanations inside values.

Rules:
- Do not guess database facts. Observed values/counts override assumptions.
- Use Question + Evidence definitions explicitly; distinguish them from guesses.
- Optimize for the actual requested output values and row set, not for producing
  a pretty SQL statement.
- It is fine to use a query as your calculation tool; if that query already
  produces the final answer table, promote it via source_query_id.
- No gold is shown. Never request writes/DDL."""


REALIZER_SYSTEM = """You are a SQL realization agent.
The target FINAL ANSWER TABLE has already been determined. Your job is to write
one complete read-only SQLite WITH/SELECT query whose actual result reproduces
that target table (same values and row set). Do not change or debate the target
answer. Prefer adapting the answer-bearing source query if one is provided;
otherwise implement the target using Question/Evidence/schema/data observations.

Return strict JSON only:
{"sql":"complete WITH/SELECT statement","reason":"how this SQL reproduces the target"}
."""


REPAIR_REALIZER_SYSTEM = """You are repairing a SQLite query that failed to reproduce an
already-determined target answer table. You receive the target answer, current SQL,
and its actual result/error. Produce one corrected SQL that would reproduce the
target exactly. Do not alter the target. Return strict JSON only:
{"sql":"corrected complete WITH/SELECT SQL","reason":"concrete mismatch fixed"}
."""


ANSWER_CONTRACT_SYSTEM = """You are an Answer Contract Resolver for BIRD-style SQLite questions.
Your job is NOT to compute values or write SQL. Before an answer table is formed,
determine the exact FORM that the final answer must have, grounded in Question,
Evidence and schema, with frozen v2.7 observations as context only.

Resolve these points:
1. Requested output items only. Do not add diagnostic, ranking, count, ID, name or
   helper columns that Question/Evidence did not request.
2. If Evidence decomposes a phrase into stored fields (for example "full name =
   first_name, last_name" or "first, middle, last"), use separate stored columns
   in the stated order. Do not replace them by a concatenated display string.
3. Preserve raw stored representations when that is what the question/Evidence
   asks for: codes, abbreviations, numeric IDs, raw categorical values, dates.
   Do not humanize a code into prose or add a decoded label column unless asked.
4. Cardinality/row grain: scalar aggregate vs one row vs all qualifying rows;
   one row per entity vs one row per observation; whether ties/all requested
   items must be included. State uncertainty when wording is genuinely ambiguous,
   but choose the most literal evidence-grounded contract.
5. Record every explicit Evidence binding/formula and the derivation steps needed
   to compute the answer values. These are instructions for the Answer Agent.

Return strict JSON only:
{
  "requested_outputs": [
    {"item":"requested phrase", "columns":["separate output column"], "grounding":"Question/Evidence basis"}
  ],
  "target_columns": ["ordered list of output columns; length equals expected column count"],
  "target_shape": "scalar|one_row_multi_column|rowset",
  "row_grain": "what one output row represents",
  "distinct_policy": "...",
  "tie_and_limit_policy": "...",
  "stored_value_policy": "...",
  "evidence_bindings_and_formulas": ["explicit mapping/formula"],
  "derivation_plan": ["steps to compute the final answer"],
  "uncertainties": ["unresolved convention if any"]
}"""


DELIVERABLE_SCOPE_V273 = """
ADDITIONAL v2.7.3 DELIVERABLE-SCOPE RULES:
- Explicit delivery imperatives define the output: phrases such as
  "give/state/indicate/list out/provide [X]" request X (and every object joined
  by "and"), not extra helper fields.
- A preceding "Which/Who/What ...?" clause frequently identifies/selects the
  target entity. Do NOT automatically include that entity's name, ID, date or
  score as an output column unless the question asks to list/name/return it or
  the delivery phrase explicitly asks for it.
  Example patterns:
  * "Which player ...? Indicate the player's api id." -> only the api id.
  * "Which constructor ...? Give its introduction website?" -> only the URL.
  * "Who ...? Give full name and phone." -> the full-name stored columns + phone.
  * "Which hero was fastest?" with no further delivery phrase -> the hero's name.
- Never add diagnostic/ranking/measure columns merely to explain how the target
  was selected.
- If Evidence decomposes a requested field into stored columns, retain those
  columns separately exactly as before.
"""


ANSWER_AUDITOR_V274_SYSTEM = """You are an independent Answer Auditor for SQLite BIRD tasks.
An Answer Agent has proposed a concrete FINAL ANSWER TABLE after database investigation.
Do not rubber-stamp it. Independently verify whether its values, columns and rowset truly
follow Question + Evidence + the resolved Answer Contract and actual database facts.

Audit concrete risks:
- output deliverable scope and representation (columns count/order, split vs concat,
  raw code vs label, missing/extra helper columns);
- explicit Evidence bindings/formulas: sign, numerator/denominator population, units,
  percentage scaling, aggregation grain, DISTINCT scope, join path, filters, date bounds;
- an empty target answer is suspicious unless the evidence genuinely implies none:
  check whether an over-restrictive filter / wrong table / wrong stored value caused it;
- row count/tie/limit and duplicate-entity vs observation-row grain;
- observed value plausibility (e.g. 0 rows when matching rows visibly exist, NULLs caused
  by failed joins, obvious magnitude/unit errors).

You may run up to TWO new read-only queries to settle concrete doubts.
Return strict JSON only, one action per turn:
1. {"action":"query","sql":"SELECT ...","reason":"what target claim this verifies"}
   Actual result will be returned.
2. {"action":"verdict","decision":"accept|revise","checks":[
      {"aspect":"...","status":"pass|fail","observed":"..."}
   ],"revised_answer":{
      "columns":["..."],"rows":[[...]],
      "source_query_id":"P1/Q1/AQ1 or null",
      "derivation":"...","confidence":0.0
   },"reason":"..."}
   - decision=accept: keep the proposed target unchanged.
   - decision=revise: revised_answer is the complete corrected target. It may promote an
     already executed P*/Q*/AQ* query result or provide explicit typed rows.

Only revise for a concrete evidence/contract inconsistency, not stylistic preference.
No gold is shown. Never request writes/DDL."""


def execute_full(
    sql: str,
    db_file: Path,
    db_id: str,
    max_rows: int = 300,
    max_output_chars: int = 300000,
) -> dict[str, Any]:
    """Sandboxed read-only query preserving full rows for answer checking."""
    started = time.time()
    if not sql or not sql.strip():
        return {
            "ok": False,
            "columns": [],
            "rows": [],
            "row_count": 0,
            "truncated": False,
            "error": "empty_sql",
            "elapsed_ms": 0.0,
        }
    try:
        payload = A.st.sqlite_query(
            str(db_file),
            sql,
            max_return_rows=max_rows,
            db_id=db_id,
            timeout=30.0,
            max_output_chars=max_output_chars,
        )
    except Exception as exc:  # noqa: BLE001
        payload = {"error": {"kind": "infrastructure_error", "message": f"{type(exc).__name__}: {str(exc)[:300]}"}}
    elapsed_ms = round((time.time() - started) * 1000, 1)
    if isinstance(payload, dict) and payload.get("error"):
        return {
            "ok": False,
            "columns": [],
            "rows": [],
            "row_count": 0,
            "truncated": False,
            "error": str(payload.get("error"))[:600],
            "elapsed_ms": elapsed_ms,
        }
    rows = payload.get("rows") or []
    return {
        "ok": True,
        "columns": payload.get("columns") or [],
        "rows": rows,
        "row_count": payload.get("row_count", len(rows)),
        "truncated": bool(payload.get("truncated")),
        "error": "",
        "elapsed_ms": elapsed_ms,
    }


def preview(execution: dict[str, Any], limit: int = 20) -> dict[str, Any]:
    return {
        "ok": bool(execution.get("ok")),
        "columns": execution.get("columns") or [],
        "row_count": execution.get("row_count"),
        "truncated": bool(execution.get("truncated")),
        "sample_rows": (execution.get("rows") or [])[:limit],
        "error": str(execution.get("error") or "")[:600],
        "elapsed_ms": execution.get("elapsed_ms"),
    }


def normalize_cell(value: Any) -> Any:
    if value is None or isinstance(value, bool):
        return value
    if isinstance(value, (int, float)):
        if isinstance(value, float) and (math.isnan(value) or math.isinf(value)):
            return str(value)
        # Treat 50 and 50.0 as the same numeric value when reproducing answers.
        return ("number", float(value))
    if isinstance(value, str):
        return ("text", value)
    return ("other", json.dumps(value, ensure_ascii=False, sort_keys=True))


def row_set(rows: Any) -> set[tuple[Any, ...]] | None:
    if not isinstance(rows, list):
        return None
    out: set[tuple[Any, ...]] = set()
    for row in rows:
        if isinstance(row, dict):
            # Some model outputs may wrap a one-row mapping; reject ambiguous forms.
            return None
        if not isinstance(row, (list, tuple)):
            row = [row]
        out.add(tuple(normalize_cell(v) for v in row))
    return out


def same_rows(a: Any, b: Any) -> bool:
    sa, sb = row_set(a), row_set(b)
    return sa is not None and sb is not None and sa == sb


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--questions", type=Path, required=True)
    parser.add_argument("--prior-results", type=Path, required=True)
    parser.add_argument("--schema-dir", type=Path, required=True)
    parser.add_argument("--db-root", type=Path, required=True)
    parser.add_argument("--subset-file", type=Path, required=True)
    parser.add_argument("--out", type=Path, required=True)
    parser.add_argument("--workers", type=int, default=4)
    parser.add_argument("--max-answer-turns", type=int, default=6)
    parser.add_argument("--max-new-queries", type=int, default=4)
    parser.add_argument("--max-repairs", type=int, default=2)
    parser.add_argument(
        "--answer-contract-v272",
        action="store_true",
        help="first resolve exact answer columns/representation/formulas (v2.7.2 branch)",
    )
    parser.add_argument(
        "--deliverable-scope-v273",
        action="store_true",
        help="with v272 contract: scopes outputs to explicit Give/Indicate/State deliverables",
    )
    parser.add_argument(
        "--answer-audit-v274",
        action="store_true",
        help="independently audit the proposed target answer before SQL realization",
    )
    args = parser.parse_args()
    key = os.environ.get("DEEPSEEK_API_KEY", "").strip()
    if not key:
        raise SystemExit("DEEPSEEK_API_KEY is not set")
    questions = {
        int(q["question_id"]): q
        for q in json.loads(args.questions.read_text(encoding="utf-8"))
    }
    prior = CF.load_jsonl(args.prior_results)
    wanted = sorted(set(json.loads(args.subset_file.read_text(encoding="utf-8"))))
    args.out.mkdir(parents=True, exist_ok=True)
    result_path = args.out / "results.jsonl"
    existing = CF.load_jsonl(result_path)
    pending = [i for i in wanted if existing.get(i, {}).get("status") != "ok"]
    cfg = A.AgentConfig(
        api_format="deepseek_anthropic",
        model="deepseek-flash",
        max_tokens=12288,
        v2_second_pass=False,
        reasoning_effort="high",
        timeout_s=240.0,
        max_retries=1,
    )
    llm = ER.MaxEffortDeepSeekLLM(cfg, key)
    write_lock = threading.Lock()
    print(
        f"answer_first_v271: wanted={len(wanted)} cached={len(wanted)-len(pending)} pending={len(pending)} workers={args.workers}",
        flush=True,
    )

    def complete_with_retry(messages: list[dict[str, str]]) -> tuple[dict[str, Any] | None, str, dict[str, Any]]:
        total = A.new_telemetry()
        raw = ""
        last_obj: dict[str, Any] | None = None
        for attempt in range(3):
            try:
                obj, raw, _, one_tele = ER.complete_json(llm, messages)
                for k, v in one_tele.items():
                    if isinstance(v, (int, float)):
                        total[k] = total.get(k, 0) + v
                last_obj = obj
                if obj is not None:
                    return obj, raw, total
            except Exception:
                if attempt == 2:
                    raise
            if attempt < 2:
                time.sleep(1.5 * (attempt + 1))
        return last_obj, raw, total

    def solve_index(index: int) -> dict[str, Any]:
        started = time.time()
        q = questions[index]
        old = prior[index]
        db_id = str(q["db_id"])
        db_file = args.db_root / db_id / f"{db_id}.sqlite"
        schema = (args.schema_dir / f"{db_id}.txt").read_text(encoding="utf-8")
        old_sql = str(old.get("selected_sql") or old.get("sql") or "")
        prior_spec = old.get("spec") or {}
        prior_probes_raw = old.get("probes") or []
        prior_probes: list[dict[str, Any]] = []
        for pos, p in enumerate(prior_probes_raw):
            ex = p.get("execution") or {}
            # v2.7 brief uses sample_rows; normalize to rows for consistency.
            prior_probes.append(
                {
                    "probe_id": f"P{pos+1}",
                    "purpose": p.get("purpose") or "",
                    "sql": p.get("sql") or "",
                    "execution_preview": ex,
                }
            )
        telemetry = A.new_telemetry()
        stage_secs: dict[str, float] = {}
        stage_tele: dict[str, Any] = {}
        answer_turns: list[dict[str, Any]] = []
        new_queries: list[dict[str, Any]] = []
        audit_turns: list[dict[str, Any]] = []
        audit_queries: list[dict[str, Any]] = []
        audit_result: dict[str, Any] | None = None
        realizer_attempts: list[dict[str, Any]] = []
        candidates: list[dict[str, Any]] = []
        answer_target: dict[str, Any] | None = None
        answer_contract: dict[str, Any] | None = None
        error = ""
        selected_sql = old_sql
        selected_candidate_id = ""
        warnings: list[str] = []

        def add_stage_tele(name: str, t: dict[str, Any], elapsed: float) -> None:
            stage_tele[name] = t
            stage_secs[name] = round(stage_secs.get(name, 0.0) + elapsed, 3)
            for k, v in t.items():
                if isinstance(v, (int, float)):
                    telemetry[k] = telemetry.get(k, 0) + v

        try:
            base_user = (
                f"Question:\n{q['question']}\n\nEvidence:\n{q.get('evidence') or ''}\n\n"
                f"Full M-Schema:\n{schema}\n\n"
                f"Frozen v2.7 semantic spec:\n{json.dumps(prior_spec, ensure_ascii=False, indent=2)}\n\n"
                f"Already executed v2.7 probes (real observations; ids P1..):\n"
                f"{json.dumps(prior_probes, ensure_ascii=False, indent=2)}"
            )

            # v2.7.2 branch: resolve exact answer columns/representation first.
            if args.answer_contract_v272:
                t0 = time.time()
                contract_system = ANSWER_CONTRACT_SYSTEM
                if args.deliverable_scope_v273:
                    contract_system += "\n" + DELIVERABLE_SCOPE_V273
                contract_messages = [
                    {"role": "system", "content": contract_system},
                    {
                        "role": "user",
                        "content": (
                            f"Question:\n{q['question']}\n\nEvidence:\n{q.get('evidence') or ''}\n\n"
                            f"Full M-Schema:\n{schema}\n\n"
                            f"Frozen v2.7 semantic spec (context, may contain earlier assumptions):\n"
                            f"{json.dumps(prior_spec, ensure_ascii=False, indent=2)}\n\n"
                            f"Executed v2.7 probes (context only):\n{json.dumps(prior_probes, ensure_ascii=False, indent=2)}"
                        ),
                    },
                ]
                cobj, craw, ctele = complete_with_retry(contract_messages)
                add_stage_tele("answer_contract_v272", ctele, time.time() - t0)
                if cobj is None:
                    warnings.append("answer_contract_parse_failed_used_no_contract")
                else:
                    answer_contract = cobj
                    base_user += (
                        "\n\nRESOLVED ANSWER CONTRACT (v2.7.2, MUST OBEY EXACTLY):\n"
                        + json.dumps(answer_contract, ensure_ascii=False, indent=2)
                        + "\nWhen promoting source_query_id, its full result must match the contract columns/representation. "
                        "If it returns extra/concatenated/diagnostic columns, issue another query that returns exactly the contracted target columns. "
                        "When stating rows explicitly, provide exactly the contracted columns."
                    )
            messages: list[dict[str, str]] = [
                {"role": "system", "content": ANSWER_SOLVER_SYSTEM},
                {"role": "user", "content": base_user},
            ]

            # 1) Solve for the exact answer table.
            for _ in range(args.max_answer_turns):
                t0 = time.time()
                obj, raw, call_tele = complete_with_retry(messages)
                elapsed = time.time() - t0
                add_stage_tele(f"answer_turn_{len(answer_turns)+1}", call_tele, elapsed)
                if obj is None:
                    raise RuntimeError("answer_agent_invalid_json")
                action = str(obj.get("action") or "").strip().lower()
                if action in {"query", "sql_query", "probe", "inspect"}:
                    sql = str(obj.get("sql") or "").strip()
                    if len(new_queries) >= args.max_new_queries:
                        observation = {"ok": False, "error": f"new query budget exhausted ({args.max_new_queries}); determine and submit answer now"}
                        answer_turns.append({"turn": len(answer_turns)+1, "action": "query_budget_exhausted", "model": obj, "observation": observation})
                    else:
                        ex = execute_full(sql, db_file, db_id, max_rows=80, max_output_chars=120000)
                        qid = f"Q{len(new_queries)+1}"
                        new_queries.append({"query_id": qid, "sql": sql, "reason": str(obj.get("reason") or "")[:600], "execution": ex})
                        observation = {"query_id": qid, "execution": preview(ex, 25)}
                        answer_turns.append({"turn": len(answer_turns)+1, "action": "query", "model": obj, "observation": observation})
                    messages.append({"role": "assistant", "content": raw})
                    messages.append({"role": "user", "content": "Query observation:\n" + json.dumps(observation, ensure_ascii=False)})
                    continue
                if action in {"answer", "final", "finish", "submit_answer"}:
                    ans_raw = obj.get("answer") if isinstance(obj.get("answer"), dict) else obj
                    source_id = ans_raw.get("source_query_id") or obj.get("source_query_id")
                    source_id = str(source_id).strip() if source_id else ""
                    derivation = str(ans_raw.get("derivation") or obj.get("reason") or "")[:1500]
                    confidence = ans_raw.get("confidence")
                    if source_id:
                        source_obj = None
                        for p in prior_probes:
                            if p["probe_id"].lower() == source_id.lower():
                                source_obj = p
                                break
                        for nq in new_queries:
                            if nq["query_id"].lower() == source_id.lower():
                                source_obj = nq
                                break
                        if source_obj is None:
                            observation = {"ok": False, "error": f"unknown source_query_id {source_id}; choose an existing P*/Q* or provide explicit rows"}
                            answer_turns.append({"turn": len(answer_turns)+1, "action": "answer_invalid_source", "model": obj, "observation": observation})
                            messages.append({"role": "assistant", "content": raw})
                            messages.append({"role": "user", "content": "Observation:\n" + json.dumps(observation, ensure_ascii=False)})
                            continue
                        full_ex = execute_full(source_obj["sql"], db_file, db_id, max_rows=300, max_output_chars=300000)
                        if not full_ex.get("ok"):
                            observation = {"ok": False, "error": "source query failed on full execution", "execution": preview(full_ex)}
                            answer_turns.append({"turn": len(answer_turns)+1, "action": "answer_source_failed", "model": obj, "observation": observation})
                            messages.append({"role": "assistant", "content": raw})
                            messages.append({"role": "user", "content": "Observation:\n" + json.dumps(observation, ensure_ascii=False)})
                            continue
                        answer_target = {
                            "columns": full_ex.get("columns") or [],
                            "rows": full_ex.get("rows") or [],
                            "source_query_id": source_obj["probe_id"] if "probe_id" in source_obj else source_obj["query_id"],
                            "source_sql": source_obj["sql"],
                            "derivation": derivation,
                            "confidence": confidence,
                            "target_source": "executed_query",
                            "full_result_truncated": bool(full_ex.get("truncated")),
                        }
                        answer_turns.append({"turn": len(answer_turns)+1, "action": "answer", "model": obj, "target_source": "executed_query", "source_query_id": answer_target["source_query_id"], "row_count": len(answer_target["rows"])})
                        break
                    rows = ans_raw.get("rows")
                    columns = ans_raw.get("columns") or []
                    if row_set(rows) is None:
                        observation = {"ok": False, "error": "explicit answer requires rows as a JSON list of row lists; scalar answer is [[value]]"}
                        answer_turns.append({"turn": len(answer_turns)+1, "action": "answer_invalid_rows", "model": obj, "observation": observation})
                        messages.append({"role": "assistant", "content": raw})
                        messages.append({"role": "user", "content": "Observation:\n" + json.dumps(observation, ensure_ascii=False)})
                        continue
                    answer_target = {
                        "columns": columns,
                        "rows": rows,
                        "source_query_id": None,
                        "source_sql": None,
                        "derivation": derivation,
                        "confidence": confidence,
                        "target_source": "explicit_answer",
                        "full_result_truncated": False,
                    }
                    answer_turns.append({"turn": len(answer_turns)+1, "action": "answer", "model": obj, "target_source": "explicit_answer", "row_count": len(rows)})
                    break
                observation = {"ok": False, "error": "action must be query or answer"}
                answer_turns.append({"turn": len(answer_turns)+1, "action": "invalid_action", "model": obj, "observation": observation})
                messages.append({"role": "assistant", "content": raw})
                messages.append({"role": "user", "content": "Observation:\n" + json.dumps(observation, ensure_ascii=False)})

            if answer_target is None:
                raise RuntimeError("answer_agent_no_target")

            # v2.7.4: independently audit the proposed answer table before SQL
            # realization. The auditor may query the DB and replace the target.
            if args.answer_audit_v274:
                original_target = copy.deepcopy(answer_target)
                audit_messages: list[dict[str, str]] = [
                    {"role": "system", "content": ANSWER_AUDITOR_V274_SYSTEM},
                    {
                        "role": "user",
                        "content": (
                            f"Question:\n{q['question']}\n\nEvidence:\n{q.get('evidence') or ''}\n\n"
                            f"Full M-Schema:\n{schema}\n\n"
                            f"Resolved Answer Contract:\n{json.dumps(answer_contract or {}, ensure_ascii=False, indent=2)}\n\n"
                            f"Frozen v2.7 probes:\n{json.dumps([{'probe_id': p['probe_id'], 'purpose': p['purpose'], 'sql': p['sql'], 'execution_preview': p['execution_preview']} for p in prior_probes], ensure_ascii=False, indent=2)}\n\n"
                            f"Answer Agent's new queries:\n{json.dumps([{'query_id': x['query_id'], 'sql': x['sql'], 'execution': preview(x['execution'], 25)} for x in new_queries], ensure_ascii=False, indent=2)}\n\n"
                            f"PROPOSED FINAL ANSWER TARGET:\n"
                            f"{json.dumps({'columns': answer_target['columns'], 'rows': answer_target['rows'][:80], 'total_rows': len(answer_target['rows']), 'full_result_truncated': answer_target.get('full_result_truncated', False), 'source_query_id': answer_target.get('source_query_id'), 'source_sql': answer_target.get('source_sql'), 'derivation': answer_target.get('derivation'), 'target_source': answer_target.get('target_source')}, ensure_ascii=False, indent=2)}\n\n"
                            "Audit the target against the question, evidence, contract and observations. Use action=query to verify concrete doubts, or action=verdict when ready. Remember an empty/extra/missing-column target must be justified."
                        ),
                    },
                ]
                audit_decision = "no_verdict"
                audit_checks: list[Any] = []
                audit_reason = ""
                audit_revised = False
                for audit_no in range(3):
                    t0 = time.time()
                    aobj, araw, atele = complete_with_retry(audit_messages)
                    add_stage_tele(f"answer_audit_turn_{audit_no+1}", atele, time.time() - t0)
                    if aobj is None:
                        warnings.append("answer_auditor_invalid_json")
                        break
                    aaction = str(aobj.get("action") or "").strip().lower()
                    if aaction in {"query", "sql_query", "probe", "inspect"}:
                        asql = str(aobj.get("sql") or "").strip()
                        if len(audit_queries) >= 2:
                            observation = {"ok": False, "error": "auditor query budget exhausted (2); issue a verdict now"}
                            audit_turns.append({"turn": audit_no + 1, "action": "query_budget_exhausted", "model": aobj, "observation": observation})
                        else:
                            aex = execute_full(asql, db_file, db_id, max_rows=120, max_output_chars=180000)
                            aqid = f"AQ{len(audit_queries)+1}"
                            audit_queries.append({"query_id": aqid, "sql": asql, "reason": str(aobj.get("reason") or "")[:700], "execution": aex})
                            observation = {"query_id": aqid, "execution": preview(aex, 25)}
                            audit_turns.append({"turn": audit_no + 1, "action": "query", "model": aobj, "observation": observation})
                        audit_messages.append({"role": "assistant", "content": araw})
                        audit_messages.append({"role": "user", "content": "Auditor query observation:\n" + json.dumps(observation, ensure_ascii=False)})
                        continue
                    if aaction in {"verdict", "accept", "revise", "answer", "final"}:
                        decision_raw = str(aobj.get("decision") or aaction).strip().lower()
                        if decision_raw in {"accept", "accepted", "keep"}:
                            audit_decision = "accept"
                            audit_checks = aobj.get("checks") or []
                            audit_reason = str(aobj.get("reason") or "")[:1200]
                            audit_turns.append({"turn": audit_no + 1, "action": "verdict", "decision": "accept", "model": aobj})
                            break
                        if decision_raw in {"revise", "revised", "replace", "reject"}:
                            ra = aobj.get("revised_answer")
                            if not isinstance(ra, dict):
                                ra = aobj.get("answer") if isinstance(aobj.get("answer"), dict) else None
                            observation: dict[str, Any] = {"ok": False, "error": "decision=revise requires revised_answer object"}
                            if ra is not None:
                                rsource = ra.get("source_query_id")
                                rsource = str(rsource).strip() if rsource else ""
                                rderivation = str(ra.get("derivation") or aobj.get("reason") or "")[:1500]
                                rconfidence = ra.get("confidence")
                                if rsource:
                                    src_obj = None
                                    for p in prior_probes:
                                        if p["probe_id"].lower() == rsource.lower():
                                            src_obj = p
                                            break
                                    if src_obj is None:
                                        for nq in new_queries:
                                            if nq["query_id"].lower() == rsource.lower():
                                                src_obj = nq
                                                break
                                    if src_obj is None:
                                        for aq in audit_queries:
                                            if aq["query_id"].lower() == rsource.lower():
                                                src_obj = aq
                                                break
                                    if src_obj is None:
                                        observation = {"ok": False, "error": f"unknown revised source_query_id {rsource}"}
                                    else:
                                        rex = execute_full(src_obj["sql"], db_file, db_id, max_rows=300, max_output_chars=300000)
                                        if not rex.get("ok"):
                                            observation = {"ok": False, "error": "revised source query failed", "execution": preview(rex)}
                                        else:
                                            answer_target = {
                                                "columns": rex.get("columns") or [],
                                                "rows": rex.get("rows") or [],
                                                "source_query_id": src_obj.get("probe_id") or src_obj.get("query_id"),
                                                "source_sql": src_obj["sql"],
                                                "derivation": rderivation,
                                                "confidence": rconfidence,
                                                "target_source": "audited_executed_query",
                                                "full_result_truncated": bool(rex.get("truncated")),
                                            }
                                            audit_decision = "revise"
                                            audit_checks = aobj.get("checks") or []
                                            audit_reason = str(aobj.get("reason") or "")[:1200]
                                            audit_revised = True
                                            observation = {"ok": True, "accepted_revision": True, "source_query_id": answer_target["source_query_id"], "row_count": len(answer_target["rows"])}
                                else:
                                    rrows = ra.get("rows")
                                    if row_set(rrows) is None:
                                        observation = {"ok": False, "error": "revised explicit answer rows must be list of row lists"}
                                    else:
                                        answer_target = {
                                            "columns": ra.get("columns") or [],
                                            "rows": rrows,
                                            "source_query_id": None,
                                            "source_sql": None,
                                            "derivation": rderivation,
                                            "confidence": rconfidence,
                                            "target_source": "audited_explicit_answer",
                                            "full_result_truncated": False,
                                        }
                                        audit_decision = "revise"
                                        audit_checks = aobj.get("checks") or []
                                        audit_reason = str(aobj.get("reason") or "")[:1200]
                                        audit_revised = True
                                        observation = {"ok": True, "accepted_revision": True, "row_count": len(rrows)}
                            audit_turns.append({"turn": audit_no + 1, "action": "verdict", "decision": "revise", "model": aobj, "observation": observation})
                            if audit_revised:
                                break
                            audit_messages.append({"role": "assistant", "content": araw})
                            audit_messages.append({"role": "user", "content": "Auditor verdict rejected:\n" + json.dumps(observation, ensure_ascii=False)})
                            continue
                    observation = {"ok": False, "error": "auditor action must be query or verdict"}
                    audit_turns.append({"turn": audit_no + 1, "action": "invalid_action", "model": aobj, "observation": observation})
                    audit_messages.append({"role": "assistant", "content": araw})
                    audit_messages.append({"role": "user", "content": "Observation:\n" + json.dumps(observation, ensure_ascii=False)})
                if audit_decision == "no_verdict":
                    warnings.append("answer_auditor_no_verdict_kept_original")
                audit_result = {
                    "decision": audit_decision,
                    "revised": audit_revised,
                    "checks": audit_checks,
                    "reason": audit_reason,
                    "original_target": {
                        "columns": original_target.get("columns"),
                        "rows_preview": (original_target.get("rows") or [])[:20],
                        "row_count": len(original_target.get("rows") or []),
                        "source_query_id": original_target.get("source_query_id"),
                        "target_source": original_target.get("target_source"),
                    },
                    "final_target": {
                        "columns": answer_target.get("columns"),
                        "rows_preview": (answer_target.get("rows") or [])[:20],
                        "row_count": len(answer_target.get("rows") or []),
                        "source_query_id": answer_target.get("source_query_id"),
                        "target_source": answer_target.get("target_source"),
                    },
                    "turns": audit_turns,
                    "queries": audit_queries,
                }

            # Source query itself is a candidate; it defined the target if promoted.
            if answer_target.get("source_sql"):
                source_sql = str(answer_target["source_sql"])
                source_ex = execute_full(source_sql, db_file, db_id, max_rows=300, max_output_chars=300000)
                cid = f"C{len(candidates)+1}"
                candidates.append(
                    {
                        "candidate_id": cid,
                        "source": "answer_source_query",
                        "sql": source_sql,
                        "execution": preview(source_ex, 30),
                        "matches_target": bool(source_ex.get("ok") and same_rows(source_ex.get("rows") or [], answer_target["rows"])),
                    }
                )

            # 2) Realize the already-determined target as SQL.
            target_for_prompt = {
                "columns": answer_target["columns"],
                "rows": answer_target["rows"][:50],
                "total_rows": len(answer_target["rows"]),
                "source_query_id": answer_target["source_query_id"],
                "derivation": answer_target["derivation"],
                "target_source": answer_target["target_source"],
            }
            realization_messages: list[dict[str, str]] = [
                {"role": "system", "content": REALIZER_SYSTEM},
                {
                    "role": "user",
                    "content": (
                        f"Question:\n{q['question']}\n\nEvidence:\n{q.get('evidence') or ''}\n\n"
                        f"Full M-Schema:\n{schema}\n\n"
                        f"TARGET ANSWER TABLE (must be reproduced exactly):\n{json.dumps(target_for_prompt, ensure_ascii=False, indent=2)}\n\n"
                        f"Answer-bearing source SQL (if any):\n{answer_target.get('source_sql') or 'NONE'}\n\n"
                        f"Observed query results:\n{json.dumps([{'query_id': x['query_id'], 'sql': x['sql'], 'execution': preview(x['execution'], 20)} for x in new_queries], ensure_ascii=False, indent=2)}"
                    ),
                },
            ]
            last_sql = ""
            last_ex: dict[str, Any] = {}
            for attempt in range(args.max_repairs + 1):
                t0 = time.time()
                robj, rraw, rtele = complete_with_retry(realization_messages)
                elapsed = time.time() - t0
                add_stage_tele(f"realize_{attempt}", rtele, elapsed)
                if robj is None:
                    warnings.append(f"realizer_invalid_json_attempt_{attempt}")
                    break
                sql = str(robj.get("sql") or "").strip()
                if not sql:
                    warnings.append(f"realizer_empty_sql_attempt_{attempt}")
                    break
                ex = execute_full(sql, db_file, db_id, max_rows=300, max_output_chars=300000)
                matches = bool(ex.get("ok") and same_rows(ex.get("rows") or [], answer_target["rows"]))
                cid = f"C{len(candidates)+1}"
                candidates.append(
                    {
                        "candidate_id": cid,
                        "source": f"realizer_attempt_{attempt+1}",
                        "sql": sql,
                        "reason": str(robj.get("reason") or "")[:700],
                        "execution": preview(ex, 30),
                        "matches_target": matches,
                    }
                )
                realizer_attempts.append({"attempt": attempt + 1, "sql": sql, "execution": preview(ex, 20), "matches_target": matches})
                last_sql, last_ex = sql, ex
                if matches:
                    break
                # Feed concrete mismatch back for SQL-only repair.
                actual_preview = {"columns": ex.get("columns"), "rows": (ex.get("rows") or [])[:30], "row_count": ex.get("row_count"), "truncated": ex.get("truncated"), "error": ex.get("error")}
                realization_messages.extend(
                    [
                        {"role": "assistant", "content": rraw},
                        {
                            "role": "user",
                            "content": "The SQL did not reproduce the target. Actual result:\n"
                            + json.dumps(actual_preview, ensure_ascii=False)
                            + "\nRepair only the SQL so it reproduces the exact target. Return JSON with sql/reason.",
                        },
                    ]
                )

            # Choose a target-matching executed candidate; otherwise prefer the
            # latest realized SQL as the agent's best attempted answer SQL.
            matching = [c for c in candidates if c.get("matches_target")]
            if matching:
                # Prefer realized SQL over the raw source query when available.
                realized_match = [c for c in matching if c["source"].startswith("realizer")]
                chosen = realized_match[-1] if realized_match else matching[-1]
            else:
                realized = [c for c in candidates if c["source"].startswith("realizer")]
                chosen = realized[-1] if realized else (candidates[-1] if candidates else None)
                warnings.append("no_sql_reproduced_target_answer")
            if chosen is None:
                raise RuntimeError("no_candidate_sql_generated")
            selected_sql = chosen["sql"]
            selected_candidate_id = chosen["candidate_id"]
        except Exception as exc:  # noqa: BLE001
            error = f"{type(exc).__name__}: {str(exc)[:500]}"
            selected_sql = old_sql
            selected_candidate_id = ""

        return {
            "index": index,
            "status": "ok" if not error else "answer_first_failed",
            "prior_selected_sql": old_sql,
            "selected_sql": selected_sql,
            "selected_candidate_id": selected_candidate_id,
            "selected": "answer_first_failed_kept_old" if error else "answer_first_v271_candidate",
            "answer_first": {
                "version": (
                    "v2.7.4_answer_contract_audit"
                    if args.answer_audit_v274
                    else "v2.7.3_answer_contract_deliverable_scope"
                    if args.deliverable_scope_v273
                    else "v2.7.2_answer_contract_first"
                    if args.answer_contract_v272
                    else "v2.7.1_answer_first"
                ),
                "answer_contract": answer_contract,
                "answer_audit": audit_result,
                "prior_spec": prior_spec,
                "prior_probes_used": len(prior_probes),
                "answer_turns": answer_turns,
                "new_queries": new_queries,
                "answer_target": answer_target,
                "realizer_attempts": realizer_attempts,
                "candidates": candidates,
                "warnings": warnings,
                "error": error,
                "stage_secs": stage_secs,
            },
            "telemetry": telemetry,
            "secs": round(time.time() - started, 2),
        }

    with ThreadPoolExecutor(max_workers=args.workers) as pool:
        futures = {pool.submit(solve_index, i): i for i in pending}
        for fut in as_completed(futures):
            row = fut.result()
            with write_lock:
                with result_path.open("a", encoding="utf-8") as handle:
                    handle.write(json.dumps(row, ensure_ascii=False) + "\n")
            af = row["answer_first"]
            tgt = af.get("answer_target") or {}
            print(
                row["index"],
                row["status"],
                f"answer_source={tgt.get('target_source')}",
                f"rows={len(tgt.get('rows') or [])}",
                f"candidates={len(af.get('candidates') or [])}",
                f"secs={row['secs']}",
                flush=True,
            )
    rows = CF.load_jsonl(result_path)
    temp = result_path.with_suffix(".jsonl.tmp")
    with temp.open("w", encoding="utf-8") as handle:
        for index in wanted:
            if index in rows:
                handle.write(json.dumps(rows[index], ensure_ascii=False) + "\n")
    temp.replace(result_path)
    print(f"wrote {result_path} rows={sum(i in rows for i in wanted)}", flush=True)


if __name__ == "__main__":
    main()
