#!/usr/bin/env python3
"""Execution-grounded candidate generation for failed dev questions.

The generator is deliberately independent of gold SQL/results. It turns a failed
candidate into a fresh, verified SQL candidate through six model roles:

1. Explore Spec: diagnose the old failure, enumerate competing interpretations,
   and request up to four read-only SQLite probes;
2. Finalize Spec: adjudicate the hypotheses using real probe rows and request up
   to three follow-up probes;
3. Lock Spec: reconcile the specification with the follow-up observations;
4. Clean Solver: solve from the locked specification without seeing old SQL;
5. Execution Audit: compare the generated SQL's actual columns/rows with the
   locked spec, request up to two probes, and propose a concrete repair;
6. Final Audit: verify the repaired SQL against real execution before accepting.

Every probe runs through a read-only validator with a wall-clock timeout and a
hard fetch cap. Telemetry is recorded per stage and overall.
"""

from __future__ import annotations

import argparse
import json
import os
import re
import sqlite3
import sys
import threading
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from pathlib import Path
from typing import Any

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from keen_overall_v2_4 import agent as A  # noqa: E402
from keen_overall_v2_6 import selector_v26 as S26  # noqa: E402
from keen_overall_v2_7 import execution_repair as ER  # noqa: E402


SPEC_FIELDS = """{
 "question_goal": "...",
 "output_contract": {
   "requested_items": ["..."],
   "columns": [
     {"item":"...", "sql_expression":"table.column or explicit computed expression",
      "type_and_format":"...", "decision_basis":"...", "alternatives_considered":["..."]}
   ],
   "row_grain":"...",
   "distinct_policy":"...",
   "ordering_and_limit":"..."
 },
 "column_bindings": [
   {"phrase":"...", "sql_expression":"...", "observed_values":"...",
    "decision_basis":"...", "rejected_alternatives":["..."]}
 ],
 "entity_grain_and_joins":"...",
 "driving_population_and_filters":[
   {"filter":"...", "sql_predicate":"...", "evidence":"..."}
 ],
 "aggregation_and_denominator":"...",
 "null_placeholder_policy":"...",
 "temporal_policy":"...",
 "tie_ordinality_policy":"...",
 "rowset_vs_scalar_policy":"...",
 "failure_diagnosis":["..."],
 "verification_checks":["quantitative or structural check"]
}"""


EXPLORE_SPEC_SYSTEM = f"""You are a database forensics and semantic specification agent for SQLite.
A prior SQL answer was executed and is known to be WRONG, but its gold answer is hidden.
Read the Question, Evidence, full M-Schema, prior SQL, and the prior SQL's actual rows/error.

Your job is NOT to immediately rewrite the answer. First form competing semantic hypotheses,
then propose compact read-only SQLite SELECT probes that discriminate between them.

Audit all of these dimensions:
- output contract: which source column or computed expression answers each requested item,
  how many output columns, order/concatenation, exact code vs human-readable label, rounding;
- table/column binding: the same business word may map to multiple schema columns;
- entity/population grain: driving rows, required vs optional entities, join cardinality/fan-out;
- filters and predicates: exact/inclusive bounds, same-record vs independent-record, negation, codes;
- aggregation: COUNT/SUM/AVG unit, DISTINCT scope, denominator, zero/missing groups, row vs scalar;
- temporal anchors/units and superlative tie/LIMIT behavior.

Be concise: do not restate the schema or probe rows, keep lists to at most four short items,
and keep the provisional spec compact. For each material ambiguity, name concrete SQL options and the data that would
distinguish them. Use probes to inspect actual domains, NULLs, cardinalities, duplicates,
boundary counts, and how alternative bindings change result shape. Do not merely confirm your
favourite interpretation. Never request any write/DDL/PRAGMA statement.
Return strict JSON only:
{{
 "failure_diagnosis":["specific likely mismatch in prior SQL"],
 "ambiguities":[
   {{"id":"A1","phrase":"business phrase", "kind":"output|column_binding|join|grain|filter|aggregation|null|temporal|tie|rowset",
     "options":[
       {{"option":"concrete SQL table.column or predicate", "rationale":"..."}},
       {{"option":"alternative SQL binding", "rationale":"..."}}
     ],
     "material_impact":"how the answer changes",
     "probe_goal":"what observation decides between options"}}
 ],
 "provisional_spec": {SPEC_FIELDS},
 "probes":[
   {{"ambiguity_id":"A1", "purpose":"...", "expected_discrimination":"...",
     "sql":"SELECT ... (small table; aggregate instead of returning thousands of rows)"}}
 ]
}}
Propose at most FOUR probes. If the prior SQL is invalid, inspect schema/domains needed to solve
from scratch. Do not return the final answer SQL in this stage."""


FINALIZE_SPEC_SYSTEM = f"""You are an evidence adjudicator finalizing a SQLite semantic specification.
You receive the provisional specification, competing hypotheses, and actual rows/errors from
executed read-only probes. Real observations override model guesses.

Rules:
- Adjudicate EVERY ambiguity by id. Mark it supported/refuted/unresolved and quote concrete
  observed values/counts/domains that justify the decision.
- Check result-shape ambiguities as rigorously as filter ambiguities: separate columns vs
  concatenation, direct source column vs synonym, code vs label, raw value vs rounded value.
- Prefer the binding explicitly entailed by Question/Evidence and schema definitions. If two
  columns remain genuinely indistinguishable after data probes, make a `convention_choice`
  using the most literal requested output and record why; do not silently invent a fact.
- If an unresolved material issue can still be tested, request at most THREE new probes.
  Otherwise return an empty probes list.
- Do not copy a provisional claim contradicted by observations.
Return strict JSON only:
{{
 "adjudications":[
   {{"id":"A1","status":"supported|refuted|unresolved","winning_option":"...",
     "observed_evidence":"concrete values/counts", "decision_basis":"...",
     "remaining_uncertainty":"..."}}
 ],
 "spec": {SPEC_FIELDS},
 "probes":[{{"ambiguity_id":"A1","purpose":"...","expected_discrimination":"...","sql":"SELECT ..."}}]
}}."""


LOCK_SPEC_SYSTEM = f"""You are locking a SQLite semantic specification after a second round of
database observations. Reconcile the current spec with every new probe result. Correct any
claim contradicted by data. This stage cannot ask for more probes.

Before returning, make the output contract executable as written:
- each requested output item maps to one unambiguous SQL expression;
- do not merge several separately requested fields into one string unless the Question or
  Evidence explicitly requires a combined value;
- remove optional filters not required by Question/Evidence (for example do not exclude
  zero-valued measurements or NULLs merely because they exist unless semantics require it);
- describe exactly which rows define each aggregate denominator;
- record genuine convention choices instead of hiding them.
Return strict JSON only:
{{"spec": {SPEC_FIELDS}, "change_log":["what the new observations changed"], "ready_for_solver":true}}."""


CLEAN_SOLVER_SYSTEM = """You are an independent SQLite solver in a clean room.
Use ONLY the Question, Evidence, full M-Schema, locked semantic specification, and executed
probe observations. The previous failed SQL is intentionally hidden from you.

Translate the locked specification literally into one complete read-only SQLite WITH/SELECT
query. In particular:
- project the exact output columns in the specified order; never substitute a readable synonym,
  silently add/remove columns, or concatenate separately requested columns;
- implement the exact filters and do NOT invent extra guards such as `height <> 0`;
- make the aggregate denominator/grain and scalar-vs-rowset shape match the specification;
- use actual observed values for string literals and SQLite-compatible date/number expressions;
- keep every joined table necessary and avoid fan-out that changes the specified grain;
- include ORDER BY/LIMIT only when grounded in superlative/ranking semantics.

Return strict JSON only:
{
 "sql":"one complete executable WITH/SELECT statement",
 "clause_map":[
   {"spec_item":"output column / filter / join / aggregate / temporal / tie",
    "sql_fragment":"the exact SQL clause implementing it"}
 ],
 "self_check":["..."],
 "reason":"..."
}."""


EXECUTION_AUDIT_SYSTEM = """You are an execution-grounded SQLite auditor.
You receive the Question, Evidence, M-Schema, locked specification, probe observations, a
candidate SQL, and the candidate's ACTUAL execution result/error.

Verify concretely against the actual rows, not by style:
1. SQL executed; result has the specified number/order of columns and expected values/domains;
2. empty results, unexpected NULLs, duplicated rows, or truncation/tie behavior fit the spec;
3. projected columns are the exact source expressions in the output contract;
4. filters/population, join fan-out, aggregate denominator, and temporal predicates fit spec.

Distinguish a CONFIRMED defect (actual column/row/value contradicts Question/Evidence/locked
spec) from an unproven preference. Never invent a defect merely for style. If a decisive
failure needs database evidence, request at most TWO compact read-only SELECT probes.
If there is a concrete defect, return a materially repaired complete SQL. Otherwise keep it.
Return strict JSON only:
{
 "decision":"keep|repair",
 "defects":[{"spec_item":"...","observed":"...","required":"...","evidence":"..."}],
 "probes":[{"purpose":"...","expected_discrimination":"...","sql":"SELECT ..."}],
 "sql":"complete WITH/SELECT SQL; repaired SQL when decision=repair, otherwise original SQL",
 "checks_performed":["..."],
 "reason":"..."
}."""


FINAL_AUDIT_SYSTEM = """You are finalizing an execution-grounded SQLite repair.
You receive the Question, Evidence, M-Schema, locked specification, all database probe
observations, the current SQL and its actual execution result/error, plus the previous audit
proposal. Recheck every proposed change against real rows and the locked output contract.

If the current SQL already satisfies the locked specification, keep it. If a confirmed defect
remains, return one repaired complete WITH/SELECT SQL. Do not alternate between defensible
wordings or make stylistic edits. Return strict JSON only:
{
 "decision":"keep|repair",
 "defects":[{"spec_item":"...","observed":"...","required":"..."}],
 "checks_performed":["..."],
 "sql":"final complete SQL",
 "reason":"..."
}."""


def _plain(value: Any) -> Any:
    if isinstance(value, (bytes, bytearray)):
        return value.decode("utf-8", "replace")
    return value


def execute_tool_preview(
    sql: str,
    db_file: Path,
    max_rows: int = 24,
    timeout_s: float = 25.0,
) -> dict[str, Any]:
    """Run a validated read-only query and return at most max_rows actual rows."""
    if not sql or not sql.strip():
        return {"ok": False, "columns": [], "rows_returned": 0, "has_more": False, "rows": [], "error": "empty_sql"}
    try:
        A.st.validate_readonly_sql(sql)
    except Exception as exc:  # noqa: BLE001
        return {"ok": False, "columns": [], "rows_returned": 0, "has_more": False, "rows": [], "error": f"validation:{exc}"}
    deadline = time.time() + timeout_s
    try:
        con = sqlite3.connect(f"file:{db_file}?mode=ro", uri=True)
        con.text_factory = lambda b: b.decode("utf-8", errors="replace")
        con.set_progress_handler(lambda: 1 if time.time() > deadline else 0, 10000)
        try:
            cur = con.execute(sql)
            columns = [d[0] for d in (cur.description or [])]
            fetched = cur.fetchmany(max_rows + 1)
        finally:
            con.close()
        has_more = len(fetched) > max_rows
        rows = [[None if v is None else str(_plain(v)) for v in row] for row in fetched[:max_rows]]
        return {
            "ok": True,
            "columns": columns,
            "rows_returned": len(rows),
            "has_more": has_more,
            "rows": rows,
            "error": "",
        }
    except Exception as exc:  # noqa: BLE001
        return {
            "ok": False,
            "columns": [],
            "rows_returned": 0,
            "has_more": False,
            "rows": [],
            "error": f"{type(exc).__name__}:{str(exc)[:300]}",
        }


def execute_probe_list(probes: Any, db_file: Path, max_probes: int = 4) -> list[dict[str, Any]]:
    output: list[dict[str, Any]] = []
    for probe in (probes or [])[:max_probes]:
        if isinstance(probe, str):
            probe = {"purpose": "diagnostic probe", "sql": probe}
        if not isinstance(probe, dict):
            continue
        sql = str(probe.get("sql") or "").strip()
        if not sql or not sql.lower().lstrip().startswith(("select", "with")):
            continue
        output.append(
            {
                "ambiguity_id": str(probe.get("ambiguity_id") or "")[:64],
                "purpose": str(probe.get("purpose") or "")[:300],
                "expected_discrimination": str(probe.get("expected_discrimination") or "")[:300],
                "sql": sql,
                "execution": execute_tool_preview(sql, db_file, max_rows=24),
            }
        )
    return output


def load_jsonl(path: Path) -> dict[int, dict[str, Any]]:
    if not path.exists():
        return {}
    return {
        int(r["index"]): r
        for r in map(json.loads, path.read_text(encoding="utf-8").splitlines())
        if r
    }


def add_telemetry(total: dict[str, Any], part: dict[str, Any]) -> None:
    for key, value in part.items():
        if isinstance(value, (int, float)):
            total[key] = total.get(key, 0) + value
        elif isinstance(value, dict):
            target = total.setdefault(key, {})
            for sub_key, sub_value in value.items():
                target[sub_key] = target.get(sub_key, 0) + sub_value


def parse_complete_json(raw: str) -> dict[str, Any] | None:
    """Accept only one complete JSON object, never a nested fragment of truncated output."""
    text = (raw or "").strip()
    text = re.sub(r"^```(?:json)?\s*", "", text, flags=re.I)
    text = re.sub(r"\s*```$", "", text)
    try:
        value = json.loads(text)
        return value if isinstance(value, dict) else None
    except Exception:
        pass
    start = text.find("{")
    if start < 0:
        return None
    try:
        value, end = json.JSONDecoder().raw_decode(text[start:])
    except Exception:
        return None
    if not isinstance(value, dict):
        return None
    trailing = text[start + end :].strip()
    return value if not trailing else None


def complete_json_strict(
    llm: ER.MaxEffortDeepSeekLLM,
    messages: list[dict[str, str]],
) -> tuple[dict[str, Any] | None, str, Any, dict[str, Any]]:
    total = A.new_telemetry()
    last_raw = ""
    last_finish: Any = None
    for budget in (16384, 24576):
        call_tele = A.new_telemetry()
        raw, finish = llm.complete(messages, 0.0, call_tele, max_tokens=budget)
        add_telemetry(total, call_tele)
        last_raw, last_finish = raw, finish
        if finish == "length":
            continue
        obj = parse_complete_json(raw)
        if isinstance(obj, dict):
            return obj, raw, finish, total
    return None, last_raw, last_finish, total


def call_stage(
    llm: ER.MaxEffortDeepSeekLLM,
    name: str,
    messages: list[dict[str, str]],
    raw_stages: dict[str, str],
    stage_telemetry: dict[str, Any],
    stage_secs: dict[str, float],
) -> dict[str, Any] | None:
    started = time.time()
    obj, raw, _, tele = complete_json_strict(llm, messages)
    stage_secs[name] = round(stage_secs.get(name, 0.0) + time.time() - started, 3)
    stage_telemetry[name] = tele
    raw_stages[name] = raw[:8000]
    return obj if isinstance(obj, dict) else None


def first_dict(obj: dict[str, Any], keys: tuple[str, ...]) -> dict[str, Any]:
    for key in keys:
        value = obj.get(key)
        if isinstance(value, dict) and value:
            return value
    return {}


def first_text(obj: dict[str, Any], keys: tuple[str, ...]) -> str:
    for key in keys:
        value = obj.get(key)
        if isinstance(value, str) and value.strip():
            return value.strip()
    return ""


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--questions", type=Path, required=True)
    parser.add_argument("--prior-results", type=Path, required=True)
    parser.add_argument("--schema-dir", type=Path, required=True)
    parser.add_argument("--db-root", type=Path, required=True)
    parser.add_argument("--subset-file", type=Path, required=True)
    parser.add_argument("--out", type=Path, required=True)
    parser.add_argument("--workers", type=int, default=4)
    args = parser.parse_args()
    key = os.environ.get("DEEPSEEK_API_KEY", "").strip()
    if not key:
        raise SystemExit("DEEPSEEK_API_KEY is not set")
    S26.relax_readonly_values_validator()
    questions = {
        int(q["question_id"]): q
        for q in json.loads(args.questions.read_text(encoding="utf-8"))
    }
    prior = load_jsonl(args.prior_results)
    wanted = sorted(set(json.loads(args.subset_file.read_text(encoding="utf-8"))))
    args.out.mkdir(parents=True, exist_ok=True)
    result_path = args.out / "results.jsonl"
    existing = load_jsonl(result_path)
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
    print(f"forge_v2: wanted={len(wanted)} cached={len(wanted) - len(pending)} pending={len(pending)}", flush=True)

    def forge_one(index: int) -> dict[str, Any]:
        started = time.time()
        q = questions[index]
        old = prior[index]
        db_id = str(q["db_id"])
        db_file = args.db_root / db_id / f"{db_id}.sqlite"
        schema = (args.schema_dir / f"{db_id}.txt").read_text(encoding="utf-8")
        old_sql = str(old.get("selected_sql") or old.get("sql") or "")
        old_exec = execute_tool_preview(old_sql, db_file, max_rows=16)
        telemetry = A.new_telemetry()
        stage_telemetry: dict[str, Any] = {}
        stage_secs: dict[str, float] = {}
        raw_stages: dict[str, str] = {}
        base_common = (
            f"Question:\n{q['question']}\n\nEvidence:\n{q.get('evidence') or ''}\n\n"
            f"Full M-Schema:\n{schema}"
        )
        failure_context = (
            f"\n\nPreviously failed SQL:\n{old_sql}\n\n"
            "Actual execution of previously failed SQL (at most 16 rows):\n"
            + json.dumps(old_exec, ensure_ascii=False, indent=2)
        )

        error = ""
        spec_draft: dict[str, Any] = {}
        spec_final: dict[str, Any] = {}
        spec_locked: dict[str, Any] = {}
        probes1: list[dict[str, Any]] = []
        probes2: list[dict[str, Any]] = []
        probes_audit: list[dict[str, Any]] = []
        adjudication1: Any = []
        solved: dict[str, Any] = {}
        audit1: dict[str, Any] = {}
        audit2: dict[str, Any] = {}
        clean_sql = ""
        current_sql = ""
        accepted_sql = ""
        final_decision = ""
        repair1_valid = False
        repair2_valid = False
        lock_obj: dict[str, Any] = {}

        try:
            # 1) Failure-aware hypothesis construction and first database probes.
            obj1 = call_stage(
                llm,
                "explore",
                [
                    {"role": "system", "content": EXPLORE_SPEC_SYSTEM},
                    {"role": "user", "content": base_common + failure_context},
                ],
                raw_stages,
                stage_telemetry,
                stage_secs,
            )
            if not obj1:
                raise RuntimeError("explore_parse_failed")
            spec_draft = first_dict(
                obj1,
                ("provisional_spec", "provisional_specification", "draft_spec", "spec"),
            )
            if not spec_draft:
                raise RuntimeError(
                    "explore_empty_spec:keys=" + ",".join(sorted(obj1.keys()))[:240]
                )
            probes1 = execute_probe_list(obj1.get("probes"), db_file, 4)

            # 2) Adjudicate hypotheses against data and request follow-up probes.
            obj2 = call_stage(
                llm,
                "finalize",
                [
                    {"role": "system", "content": FINALIZE_SPEC_SYSTEM},
                    {
                        "role": "user",
                        "content": (
                            base_common
                            + failure_context
                            + "\n\nProvisional spec:\n"
                            + json.dumps(spec_draft, ensure_ascii=False, indent=2)
                            + "\n\nCompeting ambiguities:\n"
                            + json.dumps(obj1.get("ambiguities") or [], ensure_ascii=False, indent=2)
                            + "\n\nRound-1 probe observations:\n"
                            + json.dumps(probes1, ensure_ascii=False, indent=2)
                        ),
                    },
                ],
                raw_stages,
                stage_telemetry,
                stage_secs,
            )
            final_spec_candidate = (
                first_dict(obj2, ("spec", "final_spec", "finalized_spec")) if obj2 else {}
            )
            if not final_spec_candidate:
                raise RuntimeError("finalize_parse_failed")
            adjudication1 = obj2.get("adjudications") or []
            spec_final = final_spec_candidate
            probes2 = execute_probe_list(obj2.get("probes"), db_file, 3)

            # 3) Reconcile round-2 observations and lock an executable spec.
            obj3 = call_stage(
                llm,
                "lock",
                [
                    {"role": "system", "content": LOCK_SPEC_SYSTEM},
                    {
                        "role": "user",
                        "content": (
                            base_common
                            + "\n\nAdjudicated spec before round-2 probes:\n"
                            + json.dumps(spec_final, ensure_ascii=False, indent=2)
                            + "\n\nAdjudications:\n"
                            + json.dumps(adjudication1, ensure_ascii=False, indent=2)
                            + "\n\nRound-2 probe observations:\n"
                            + json.dumps(probes2, ensure_ascii=False, indent=2)
                        ),
                    },
                ],
                raw_stages,
                stage_telemetry,
                stage_secs,
            )
            locked_spec_candidate = (
                first_dict(obj3, ("spec", "locked_spec", "final_spec")) if obj3 else {}
            )
            if not locked_spec_candidate:
                raise RuntimeError("lock_parse_failed")
            lock_obj = obj3
            spec_locked = locked_spec_candidate
            all_probes = probes1 + probes2

            # 4) Clean-room solution: old SQL is never included in this context.
            obj4 = call_stage(
                llm,
                "solve",
                [
                    {"role": "system", "content": CLEAN_SOLVER_SYSTEM},
                    {
                        "role": "user",
                        "content": (
                            base_common
                            + "\n\nLOCKED semantic specification:\n"
                            + json.dumps(spec_locked, ensure_ascii=False, indent=2)
                            + "\n\nExecuted database observations:\n"
                            + json.dumps(all_probes, ensure_ascii=False, indent=2)
                        ),
                    },
                ],
                raw_stages,
                stage_telemetry,
                stage_secs,
            )
            if not obj4:
                raise RuntimeError("solve_parse_failed")
            solved = obj4
            clean_sql = first_text(solved, ("sql", "final_sql", "query"))
            if not clean_sql:
                raise RuntimeError("clean_solver_empty_sql")
            clean_exec = execute_tool_preview(clean_sql, db_file, max_rows=24)
            current_sql = clean_sql
            accepted_sql = clean_sql

            # 5) Execution audit; it may keep, repair, or request targeted probes.
            obj5 = call_stage(
                llm,
                "audit1",
                [
                    {"role": "system", "content": EXECUTION_AUDIT_SYSTEM},
                    {
                        "role": "user",
                        "content": (
                            base_common
                            + "\n\nLOCKED semantic specification:\n"
                            + json.dumps(spec_locked, ensure_ascii=False, indent=2)
                            + "\n\nDatabase probe observations:\n"
                            + json.dumps(all_probes, ensure_ascii=False, indent=2)
                            + f"\n\nCandidate SQL:\n{clean_sql}\n\n"
                            + "Actual candidate execution:\n"
                            + json.dumps(clean_exec, ensure_ascii=False, indent=2)
                        ),
                    },
                ],
                raw_stages,
                stage_telemetry,
                stage_secs,
            )
            if not obj5:
                raise RuntimeError("audit1_parse_failed")
            audit1 = obj5
            decision1 = str(audit1.get("decision") or "").lower()
            probes_audit = execute_probe_list(audit1.get("probes"), db_file, 2)
            proposed1 = first_text(audit1, ("sql", "repaired_sql", "final_sql"))
            if decision1 == "repair" and proposed1:
                proposed_exec = execute_tool_preview(proposed1, db_file, max_rows=24)
                if proposed_exec.get("ok"):
                    current_sql = proposed1
                    accepted_sql = proposed1
                    repair1_valid = proposed1.strip().rstrip(";") != clean_sql.strip().rstrip(";")
                else:
                    audit1["repair_execution_error"] = proposed_exec.get("error")

            # 6) Verify any repair or probe-backed dispute against the actual result.
            needs_final_audit = bool(probes_audit) or decision1 == "repair"
            if needs_final_audit:
                current_exec = execute_tool_preview(current_sql, db_file, max_rows=24)
                obj6 = call_stage(
                    llm,
                    "audit2",
                    [
                        {"role": "system", "content": FINAL_AUDIT_SYSTEM},
                        {
                            "role": "user",
                            "content": (
                                base_common
                                + "\n\nLOCKED semantic specification:\n"
                                + json.dumps(spec_locked, ensure_ascii=False, indent=2)
                                + "\n\nAll database probe observations:\n"
                                + json.dumps(all_probes + probes_audit, ensure_ascii=False, indent=2)
                                + "\n\nPrevious audit proposal:\n"
                                + json.dumps(audit1, ensure_ascii=False, indent=2)
                                + f"\n\nCurrent SQL to verify:\n{current_sql}\n\n"
                                + "Actual current execution:\n"
                                + json.dumps(current_exec, ensure_ascii=False, indent=2)
                            ),
                        },
                    ],
                    raw_stages,
                    stage_telemetry,
                    stage_secs,
                )
                if not obj6:
                    raise RuntimeError("audit2_parse_failed")
                audit2 = obj6
                decision2 = str(audit2.get("decision") or "").lower()
                proposed2 = first_text(audit2, ("sql", "repaired_sql", "final_sql"))
                if decision2 == "repair" and proposed2:
                    proposed2_exec = execute_tool_preview(proposed2, db_file, max_rows=24)
                    if proposed2_exec.get("ok"):
                        repair2_valid = proposed2.strip().rstrip(";") != current_sql.strip().rstrip(";")
                        accepted_sql = proposed2
                        final_decision = "repair2"
                    else:
                        audit2["repair_execution_error"] = proposed2_exec.get("error")
                        final_decision = "repair1_fallback" if repair1_valid else "clean_fallback"
                else:
                    final_decision = "keep_repaired" if repair1_valid else "keep_clean"
            else:
                final_decision = "keep_clean"

            if not accepted_sql:
                raise RuntimeError("no_candidate_sql")
            final_exec = execute_tool_preview(accepted_sql, db_file, max_rows=24)
            if not final_exec.get("ok"):
                raise RuntimeError(f"final_sql_invalid:{final_exec.get('error')}")
        except Exception as exc:  # noqa: BLE001
            error = f"{type(exc).__name__}: {str(exc)[:500]}"
            accepted_sql = old_sql
            final_decision = "failed_kept_old"

        for part in stage_telemetry.values():
            add_telemetry(telemetry, part)
        if repair1_valid or repair2_valid:
            selected = "forge_v2_execution_repair"
        elif not error:
            selected = "forge_v2_clean_candidate"
        else:
            selected = "forge_v2_failed_kept_old"
        return {
            "index": index,
            "status": "ok" if not error else "candidate_forge_failed",
            "prior_selected_sql": old_sql,
            "prior_selected": old.get("selected"),
            "selected_sql": accepted_sql,
            "sql": accepted_sql,
            "selected": selected,
            "forge": {
                "version": "forge_v2",
                "spec_draft": spec_draft,
                "spec_final": spec_final,
                "spec_locked": spec_locked,
                "adjudications_round1": adjudication1,
                "lock_change_log": lock_obj.get("change_log") or [],
                "probes_round1": probes1,
                "probes_round2": probes2,
                "probes_audit": probes_audit,
                "clean_sql": clean_sql,
                "solve_clause_map": solved.get("clause_map") or [],
                "solve_self_check": solved.get("self_check") or [],
                "audit1": audit1,
                "audit2": audit2,
                "final_audit_decision": final_decision,
                "error": error,
                "raw": raw_stages,
                "stage_telemetry": stage_telemetry,
                "stage_secs": stage_secs,
            },
            "telemetry": telemetry,
            "secs": round(time.time() - started, 2),
        }

    with ThreadPoolExecutor(max_workers=args.workers) as pool:
        futures = {pool.submit(forge_one, i): i for i in pending}
        for fut in as_completed(futures):
            row = fut.result()
            with write_lock:
                with result_path.open("a", encoding="utf-8") as handle:
                    handle.write(json.dumps(row, ensure_ascii=False) + "\n")
            print(
                row["index"],
                row["status"],
                row["selected"],
                row["secs"],
                row.get("forge", {}).get("final_audit_decision"),
                flush=True,
            )
    rows = load_jsonl(result_path)
    temp = result_path.with_suffix(".jsonl.tmp")
    with temp.open("w", encoding="utf-8") as handle:
        for index in wanted:
            if index in rows:
                handle.write(json.dumps(rows[index], ensure_ascii=False) + "\n")
    temp.replace(result_path)
    print(f"wrote {result_path} rows={sum(i in rows for i in wanted)}", flush=True)


if __name__ == "__main__":
    main()
