#!/usr/bin/env python3
"""Minimal dynamic SQL agent for a controlled comparison with forge_v3.

Design goal: remove the heavyweight semantic template, pre-enumerated ambiguity
branches, locked specifications and independent Validator. The model receives
only Question + Evidence + full M-Schema and decides its own actions:

    query      run a read-only diagnostic SQL
    candidate  submit a proposed answer SQL; it is executed and the real
               columns/rows/error are returned to the model
    finish     accept the current candidate after inspecting its execution

The program does not tell the model what kind of ambiguity to preserve. Its
only control-flow requirements are:
- every candidate is really executed before the next model turn;
- a model cannot finish before at least one candidate has been executed and
  its real result shown back to the model;
- inspect/query and candidate-revision counts are bounded.

Generation never reads the question's gold ``SQL`` field.
"""

from __future__ import annotations

import argparse
import json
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
from keen_overall_v2_6 import selector_v26 as S26  # noqa: E402
from keen_overall_v2_7 import candidate_forge as CF  # noqa: E402
from keen_overall_v2_7 import candidate_forge_v3 as V3  # noqa: E402
from keen_overall_v2_7 import execution_repair as ER  # noqa: E402


SYSTEM_PROMPT = """You are a SQLite analyst solving a BIRD-style question.
You have the Question, Evidence, and full database M-Schema below. Use the
database as a tool when facts are uncertain. You may choose your own steps:

Actions (return strict JSON only, one action per turn):
1. {"action":"query","sql":"SELECT ...","reason":"what you want to learn"}
   Run a read-only diagnostic query. Its real result/error will be shown.
2. {"action":"candidate","sql":"complete WITH/SELECT ...","reason":"answer intent"}
   Submit a candidate answer SQL. It will be executed and its ACTUAL columns,
   row count and rows/error will be shown before you decide again.
3. {"action":"finish","sql":"","reason":"why the last executed candidate is correct"}
   Accept the last candidate. Do not finish before inspecting an executed
   candidate. If you provide a different SQL in finish, it is first executed as
   a new candidate and shown to you for review.

Solve the question in whatever way is clearest. After a candidate executes,
actively compare its actual result with the question: adjust the SQL when the
result reveals a concrete semantic or output mismatch, otherwise finish.
All SQL must be one read-only SQLite SELECT/WITH statement. No gold is shown.
Return JSON only, no markdown."""


def normalize_action(value: Any) -> str:
    action = str(value or "").strip().lower().replace("-", "_").replace(" ", "_")
    if action in {"query", "sql_query", "inspect", "explore", "probe", "execute_query"}:
        return "query"
    if action in {
        "candidate", "candidate_sql", "propose", "propose_sql", "draft",
        "draft_sql", "generate", "generate_sql", "revise", "revise_sql",
        "adjust", "adjust_sql", "regenerate", "rewrite", "execute_candidate",
    }:
        return "candidate"
    if action in {"finish", "final", "done", "accept", "finalize", "stop"}:
        return "finish"
    return action or "unknown"


def normalize_sql(value: Any) -> str:
    return re.sub(r"\s+", " ", str(value or "").strip()).rstrip(";").strip().lower()


def execute_tool_sql(sql: str, db_file: Path, db_id: str, max_rows: int = 25) -> tuple[dict[str, Any], float]:
    started = time.time()
    try:
        execution = A.v2_execute_sql(sql, db_file, db_id, max_rows=max_rows)
    except Exception as exc:  # noqa: BLE001
        execution = {
            "ok": False,
            "columns": [],
            "rows": [],
            "row_count": None,
            "error": f"{type(exc).__name__}: {str(exc)[:300]}",
        }
    elapsed_ms = round((time.time() - started) * 1000, 1)
    return V3.compact_execution(execution, sample_rows=max_rows), elapsed_ms


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--questions", type=Path, required=True)
    parser.add_argument("--prior-results", type=Path, required=True)
    parser.add_argument("--schema-dir", type=Path, required=True)
    parser.add_argument("--db-root", type=Path, required=True)
    parser.add_argument("--subset-file", type=Path, required=True)
    parser.add_argument("--out", type=Path, required=True)
    parser.add_argument("--workers", type=int, default=4)
    parser.add_argument("--max-turns", type=int, default=8)
    parser.add_argument("--max-queries", type=int, default=5)
    parser.add_argument("--max-candidates", type=int, default=4)
    args = parser.parse_args()
    key = os.environ.get("DEEPSEEK_API_KEY", "").strip()
    if not key:
        raise SystemExit("DEEPSEEK_API_KEY is not set")
    S26.relax_readonly_values_validator()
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
        f"simple_dynamic: wanted={len(wanted)} cached={len(wanted)-len(pending)} "
        f"pending={len(pending)} workers={args.workers}",
        flush=True,
    )

    def solve_index(index: int) -> dict[str, Any]:
        started = time.time()
        q = questions[index]
        old = prior[index]
        db_id = str(q["db_id"])
        db_file = args.db_root / db_id / f"{db_id}.sqlite"
        schema = (args.schema_dir / f"{db_id}.txt").read_text(encoding="utf-8")
        old_sql = str(old.get("selected_sql") or old.get("sql") or "")
        messages: list[dict[str, str]] = [
            {"role": "system", "content": SYSTEM_PROMPT},
            {
                "role": "user",
                "content": (
                    f"Question:\n{q['question']}\n\nEvidence:\n{q.get('evidence') or ''}\n\n"
                    f"Full M-Schema:\n{schema}"
                ),
            },
        ]
        turns: list[dict[str, Any]] = []
        queries: list[dict[str, Any]] = []
        candidates: list[dict[str, Any]] = []
        telemetry = A.new_telemetry()
        error = ""
        selected_sql = old_sql
        selected_candidate_id = ""
        finish_mode = ""

        def add_turn(tele: dict[str, Any], obj: dict[str, Any] | None, raw: str, action: str, execution: dict[str, Any] | None, elapsed_ms: float | None) -> None:
            turns.append(
                {
                    "turn": len(turns) + 1,
                    "action": action,
                    "model_output": obj or {},
                    "raw": raw[:6000],
                    "execution": execution,
                    "execution_ms": elapsed_ms,
                }
            )
            for k, v in tele.items():
                if isinstance(v, (int, float)):
                    telemetry[k] = telemetry.get(k, 0) + v

        try:
            for turn_no in range(1, args.max_turns + 1):
                # The model generally emits one compact action JSON. Use the
                # repository parser that accepts that complete first object even
                # if the model accidentally appends explanatory prose; this is a
                # harness-format tolerance, not a semantic hint to the model.
                obj, raw, _, call_tele = ER.complete_json(llm, messages)
                if obj is None:
                    add_turn(call_tele, None, raw, "invalid_json", None, None)
                    raise RuntimeError("invalid_json_or_length")
                action = normalize_action(obj.get("action"))
                sql = str(obj.get("sql") or "").strip()
                reason = str(obj.get("reason") or "")[:700]

                if action == "query":
                    if len(queries) >= args.max_queries:
                        observation = {
                            "ok": False,
                            "error": f"query budget exhausted ({args.max_queries}); submit or revise a candidate SQL now",
                        }
                        add_turn(call_tele, obj, raw, "query_budget_exhausted", observation, 0.0)
                        messages.append({"role": "assistant", "content": raw})
                        messages.append({"role": "user", "content": "Observation:\n" + json.dumps(observation, ensure_ascii=False)})
                        continue
                    if not sql:
                        observation = {"ok": False, "error": "query action requires sql"}
                        add_turn(call_tele, obj, raw, "query_missing_sql", observation, 0.0)
                    else:
                        execution, elapsed_ms = execute_tool_sql(sql, db_file, db_id, 30)
                        queries.append(
                            {"query_id": f"Q{len(queries)+1}", "sql": sql, "reason": reason, "execution": execution}
                        )
                        observation = execution
                        add_turn(call_tele, obj, raw, "query", execution, elapsed_ms)
                    messages.append({"role": "assistant", "content": raw})
                    messages.append({"role": "user", "content": "Query observation (real database result):\n" + json.dumps(observation, ensure_ascii=False)})
                    continue

                if action == "finish":
                    if not candidates or not any(c["execution"].get("ok") for c in candidates):
                        # Enforce at least one executed candidate before finish.
                        if not sql:
                            observation = {"ok": False, "error": "No executable candidate exists yet. Submit action=candidate with SQL first."}
                            add_turn(call_tele, obj, raw, "finish_blocked", observation, 0.0)
                        elif len(candidates) >= args.max_candidates:
                            observation = {"ok": False, "error": "candidate budget exhausted and none executable; submit a corrected candidate SQL."}
                            add_turn(call_tele, obj, raw, "finish_blocked", observation, 0.0)
                        else:
                            execution, elapsed_ms = execute_tool_sql(sql, db_file, db_id, 25)
                            cid = f"C{len(candidates)+1}"
                            candidates.append(
                                {"candidate_id": cid, "sql": sql, "reason": reason, "execution": execution, "source_action": "finish_without_prior_candidate"}
                            )
                            observation = {
                                "candidate_id": cid,
                                "execution": execution,
                                "note": "Executed as a candidate because at least one executed candidate is required before finishing. Now inspect the actual result and either revise or finish.",
                            }
                            add_turn(call_tele, obj, raw, "candidate_enforced", execution, elapsed_ms)
                        messages.append({"role": "assistant", "content": raw})
                        messages.append({"role": "user", "content": "Observation:\n" + json.dumps(observation, ensure_ascii=False)})
                        continue
                    if sql and normalize_sql(sql) != normalize_sql(candidates[-1]["sql"]):
                        if len(candidates) >= args.max_candidates:
                            observation = {"ok": False, "error": "candidate revision budget exhausted; finish with the latest executed candidate"}
                            add_turn(call_tele, obj, raw, "finish_revision_blocked", observation, 0.0)
                        else:
                            execution, elapsed_ms = execute_tool_sql(sql, db_file, db_id, 25)
                            cid = f"C{len(candidates)+1}"
                            candidates.append(
                                {"candidate_id": cid, "sql": sql, "reason": reason, "execution": execution, "source_action": "finish_with_new_sql"}
                            )
                            observation = {
                                "candidate_id": cid,
                                "execution": execution,
                                "note": "Finish contained a different SQL, so it was executed as a new candidate first. Review its actual result before finishing.",
                            }
                            add_turn(call_tele, obj, raw, "candidate_from_finish", execution, elapsed_ms)
                        messages.append({"role": "assistant", "content": raw})
                        messages.append({"role": "user", "content": "Observation:\n" + json.dumps(observation, ensure_ascii=False)})
                        continue
                    # Accept latest executable candidate after the model has seen its result.
                    last_exec = next((c for c in reversed(candidates) if c["execution"].get("ok")), None)
                    if last_exec is None:
                        observation = {"ok": False, "error": "No executable candidate to finish."}
                        add_turn(call_tele, obj, raw, "finish_blocked_no_exec", observation, 0.0)
                        messages.append({"role": "assistant", "content": raw})
                        messages.append({"role": "user", "content": "Observation:\n" + json.dumps(observation, ensure_ascii=False)})
                        continue
                    add_turn(call_tele, obj, raw, "finish", None, None)
                    selected_sql = last_exec["sql"]
                    selected_candidate_id = last_exec["candidate_id"]
                    finish_mode = "finished_after_execution"
                    break

                # candidate / revise / any other write-like action is treated as candidate proposal
                if not sql:
                    observation = {"ok": False, "error": "candidate action requires one complete WITH/SELECT sql"}
                    add_turn(call_tele, obj, raw, "candidate_missing_sql", observation, 0.0)
                    messages.append({"role": "assistant", "content": raw})
                    messages.append({"role": "user", "content": "Observation:\n" + json.dumps(observation, ensure_ascii=False)})
                    continue
                if len(candidates) >= args.max_candidates:
                    observation = {
                        "ok": False,
                        "error": f"candidate revision budget exhausted ({args.max_candidates}); use action=finish after reviewing the actual results",
                    }
                    add_turn(call_tele, obj, raw, "candidate_budget_exhausted", observation, 0.0)
                    messages.append({"role": "assistant", "content": raw})
                    messages.append({"role": "user", "content": "Observation:\n" + json.dumps(observation, ensure_ascii=False)})
                    continue
                execution, elapsed_ms = execute_tool_sql(sql, db_file, db_id, 25)
                cid = f"C{len(candidates)+1}"
                cand = {
                    "candidate_id": cid,
                    "sql": sql,
                    "reason": reason,
                    "execution": execution,
                    "source_action": action,
                }
                candidates.append(cand)
                duplicate = len(candidates) > 1 and normalize_sql(sql) == normalize_sql(candidates[-2]["sql"])
                observation = {
                    "candidate_id": cid,
                    "execution": execution,
                    "duplicate_of_previous_candidate": duplicate,
                    "note": "This is an executed candidate; inspect the actual result, then fix concrete problems or finish.",
                }
                add_turn(call_tele, obj, raw, "candidate", execution, elapsed_ms)
                messages.append({"role": "assistant", "content": raw})
                messages.append({"role": "user", "content": "Candidate execution observation (real result):\n" + json.dumps(observation, ensure_ascii=False)})

            if not selected_sql or selected_candidate_id == "":
                last_exec = next((c for c in reversed(candidates) if c["execution"].get("ok")), None)
                if last_exec is not None:
                    selected_sql = last_exec["sql"]
                    selected_candidate_id = last_exec["candidate_id"]
                    finish_mode = "max_turns_used_last_executed_candidate"
            if not selected_sql or selected_candidate_id == "":
                raise RuntimeError("no_executable_candidate_within_turn_budget")
        except Exception as exc:  # noqa: BLE001
            error = f"{type(exc).__name__}: {str(exc)[:500]}"
            selected_sql = old_sql
            selected_candidate_id = ""
            finish_mode = "failed_kept_old"

        first_candidate = candidates[0]["sql"] if candidates else ""
        return {
            "index": index,
            "status": "ok" if not error else "simple_dynamic_failed",
            "prior_selected_sql": old_sql,
            "prior_selected": old.get("selected"),
            "selected_sql": selected_sql,
            "selected_candidate_id": selected_candidate_id,
            "selected": (
                "simple_dynamic_failed_kept_old"
                if error
                else "simple_dynamic_candidate"
            ),
            "agent": {
                "version": "simple_dynamic_v1",
                "finish_mode": finish_mode,
                "turns": turns,
                "queries": queries,
                "candidates": candidates,
                "n_turns": len(turns),
                "n_queries": len(queries),
                "n_candidates": len(candidates),
                "n_candidate_revisions": max(0, len([c for c in candidates if c["execution"].get("ok")]) - 1),
                "final_changed_from_first": bool(
                    first_candidate
                    and normalize_sql(first_candidate) != normalize_sql(selected_sql)
                ),
                "error": error,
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
            ag = row["agent"]
            print(
                row["index"],
                row["status"],
                f"turns={ag['n_turns']}",
                f"queries={ag['n_queries']}",
                f"candidates={ag['n_candidates']}",
                f"revised={ag['final_changed_from_first']}",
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
