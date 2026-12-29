#!/usr/bin/env python3
"""Guided single-agent SQL loop: more disciplined prompt, same model autonomy.

Compared with simple_dynamic_agent.py:
- the same model still decides all SQL, queries, revisions and when to finish;
- prompt requires explicit question understanding, purpose-driven database
  checks, evidence-grounded claims, and a structured validation turn after a
  candidate has executed;
- the harness enforces only that a `finish` must follow a validated latest
  executable candidate. It does not prescribe semantic answers or split the
  model into multiple roles.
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
from keen_overall_v2_7.fewshot_examples import FEWSHOT_MESSAGE  # noqa: E402
from keen_overall_v2_7 import simple_dynamic_agent as SD  # noqa: E402


GUIDED_SYSTEM_PROMPT = """You are a careful SQLite analyst solving a BIRD-style question.
Question, Evidence, and the full M-Schema are provided. You control the investigation
and all SQL decisions. Use the database as a real tool, not as decoration.

Before choosing SQL, understand the question precisely:
- What exactly must the result contain: columns/expression, values vs labels,
  row cardinality, ordering/tie behavior?
- What is the measured/counted unit and entity grain?
- Which driving rows/tables, joins, filters, quantifiers, time boundaries and
  aggregation denominator does the wording imply?
- Which of these are explicitly settled by Question/Evidence, which are real
  database facts that must be checked, and which remain genuine ambiguities?

When using the database:
- Call query only for a concrete uncertainty. In reason, state what you currently
  believe and what observation would confirm or refute it.
- Use compact aggregate/cardinality/domain probes (counts, NULLs, duplicates,
  boundary counts, join multiplicity), not huge raw dumps.
- Treat only actual tool output as observed fact. Never claim a value/count/domain
  you did not observe. Actual data overrides assumptions; if a query fails, read
  the error and correct the query.
- Distinguish observed data from business/benchmark convention. Do not invent an
  unstated filter or sentinel rule merely because it sounds plausible. If two
  materially different schema-valid interpretations remain, investigate the one
  your candidate uses and check whether its actual result and wording support it.

Return exactly one JSON action per turn:
1. {"action":"query","sql":"SELECT ...","reason":"current understanding + why this query"}
   Read-only diagnostic query; its real result/error is returned to you.
2. {"action":"candidate","sql":"complete WITH/SELECT ...","reason":"answer intent"}
   Candidate answer SQL; it is executed and its actual columns/rows/error are
   returned before your next decision.
3. {"action":"validate","reason":"...","validation":{
     "checks":[
       {"aspect":"output columns/cardinality","status":"pass|fail","observed":"actual execution evidence"},
       {"aspect":"grain/joins/filters","status":"pass|fail","observed":"..."},
       {"aspect":"aggregation/time/ties","status":"pass|fail","observed":"..."}
     ],
     "needs_revision": false
   }}
   Required after every executable candidate before finish. Compare the ACTUAL
   returned columns/rows with the original question. If a concrete mismatch is
   found, mark it fail/needs_revision true and then submit a revised candidate.
4. {"action":"finish","reason":"why the latest validated candidate is correct"}
   Allowed only after the latest executable candidate has passed validate.

You may investigate freely, revise as often as useful within the turn budget,
and finish as soon as the latest candidate truly satisfies the question.
SQL must be one read-only SQLite SELECT/WITH statement. No gold is shown.
Return strict JSON only, no markdown."""


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--questions", type=Path, required=True)
    parser.add_argument("--prior-results", type=Path, required=True)
    parser.add_argument("--schema-dir", type=Path, required=True)
    parser.add_argument("--db-root", type=Path, required=True)
    parser.add_argument("--subset-file", type=Path, required=True)
    parser.add_argument("--out", type=Path, required=True)
    parser.add_argument("--workers", type=int, default=4)
    parser.add_argument("--max-turns", type=int, default=12)
    parser.add_argument("--max-queries", type=int, default=6)
    parser.add_argument("--max-candidates", type=int, default=4)
    parser.add_argument("--max-validations", type=int, default=5)
    parser.add_argument(
        "--fewshot",
        action="store_true",
        help="prepend the five train-derived v2.7 experience exemplars",
    )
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
        f"guided_dynamic: wanted={len(wanted)} cached={len(wanted)-len(pending)} "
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
        messages: list[dict[str, str]] = [{"role": "system", "content": GUIDED_SYSTEM_PROMPT}]
        if args.fewshot:
            messages.extend(
                [
                    {"role": "user", "content": FEWSHOT_MESSAGE},
                    {
                        "role": "assistant",
                        "content": (
                            "Understood. I will follow the transferable principles, use the "
                            "new question's own Evidence/schema/data, and return one JSON action."
                        ),
                    },
                ]
            )
        messages.append(
            {
                "role": "user",
                "content": (
                    f"Question:\n{q['question']}\n\nEvidence:\n{q.get('evidence') or ''}\n\n"
                    f"Full M-Schema:\n{schema}"
                ),
            }
        )
        turns: list[dict[str, Any]] = []
        queries: list[dict[str, Any]] = []
        candidates: list[dict[str, Any]] = []
        validations: list[dict[str, Any]] = []
        telemetry = A.new_telemetry()
        error = ""
        selected_sql = old_sql
        selected_candidate_id = ""
        finish_mode = ""
        validated_candidate_id = ""

        def add_turn(
            tele: dict[str, Any],
            obj: dict[str, Any] | None,
            raw: str,
            action: str,
            observation: dict[str, Any] | None,
            elapsed_ms: float | None,
        ) -> None:
            turns.append(
                {
                    "turn": len(turns) + 1,
                    "action": action,
                    "model_output": obj or {},
                    "raw": raw[:8000],
                    "execution": observation if action == "query" else None,
                    "observation": observation,
                    "execution_ms": elapsed_ms,
                }
            )
            for k, v in tele.items():
                if isinstance(v, (int, float)):
                    telemetry[k] = telemetry.get(k, 0) + v

        def append_obs(raw: str, observation: dict[str, Any]) -> None:
            messages.append({"role": "assistant", "content": raw})
            messages.append(
                {"role": "user", "content": "Observation:\n" + json.dumps(observation, ensure_ascii=False)}
            )

        try:
            for _ in range(args.max_turns):
                obj: dict[str, Any] | None = None
                raw = ""
                call_tele = A.new_telemetry()
                for attempt in range(3):
                    try:
                        obj, raw, _, one_tele = ER.complete_json(llm, messages)
                        for k, v in one_tele.items():
                            if isinstance(v, (int, float)):
                                call_tele[k] = call_tele.get(k, 0) + v
                        if obj is not None:
                            break
                    except Exception:
                        if attempt == 2:
                            raise
                    if attempt < 2:
                        time.sleep(1.5 * (attempt + 1))
                if obj is None:
                    add_turn(call_tele, None, raw, "invalid_json", {"ok": False, "error": "invalid JSON"}, None)
                    raise RuntimeError("invalid_json")
                action = SD.normalize_action(obj.get("action"))
                sql = str(obj.get("sql") or "").strip()
                reason = str(obj.get("reason") or "")[:900]

                if action == "query":
                    if len(queries) >= args.max_queries:
                        observation = {
                            "ok": False,
                            "error": f"query budget exhausted ({args.max_queries}); use observed facts and submit/revise candidate or validate it",
                        }
                        add_turn(call_tele, obj, raw, "query_budget_exhausted", observation, 0.0)
                        append_obs(raw, observation)
                        continue
                    if not sql:
                        observation = {"ok": False, "error": "query action requires sql"}
                        add_turn(call_tele, obj, raw, "query_missing_sql", observation, 0.0)
                    else:
                        execution, elapsed_ms = SD.execute_tool_sql(sql, db_file, db_id, 30)
                        queries.append(
                            {"query_id": f"Q{len(queries)+1}", "sql": sql, "reason": reason, "execution": execution}
                        )
                        observation = execution
                        add_turn(call_tele, obj, raw, "query", observation, elapsed_ms)
                    append_obs(raw, observation)
                    continue

                if action == "validate":
                    last_exec = next((c for c in reversed(candidates) if c["execution"].get("ok")), None)
                    if last_exec is None:
                        observation = {
                            "ok": False,
                            "error": "validate requires an executed executable candidate first",
                        }
                        add_turn(call_tele, obj, raw, "validate_blocked_no_candidate", observation, 0.0)
                        append_obs(raw, observation)
                        continue
                    if len(validations) >= args.max_validations:
                        observation = {
                            "ok": False,
                            "error": f"validation budget exhausted ({args.max_validations}); finish if the latest candidate is validated, otherwise submit a corrected candidate",
                        }
                        add_turn(call_tele, obj, raw, "validate_budget_exhausted", observation, 0.0)
                        append_obs(raw, observation)
                        continue
                    validation = obj.get("validation")
                    if isinstance(validation, dict):
                        checks = validation.get("checks") or []
                        needs_revision_raw = validation.get("needs_revision")
                    else:
                        checks = obj.get("checks") or []
                        needs_revision_raw = obj.get("needs_revision")
                    valid_checks = [
                        c for c in checks
                        if isinstance(c, dict)
                        and str(c.get("aspect") or "").strip()
                        and str(c.get("status") or "").strip().lower() in {"pass", "fail", "failed", "unknown"}
                        and str(c.get("observed") or "").strip()
                    ]
                    if (
                        not isinstance(needs_revision_raw, bool)
                        or len(valid_checks) < 3
                        or len(valid_checks) != len(checks)
                    ):
                        observation = {
                            "ok": False,
                            "error": "validate requires validation.checks with >=3 entries, each having aspect/status/observed, and boolean validation.needs_revision",
                        }
                        add_turn(call_tele, obj, raw, "validate_invalid_format", observation, 0.0)
                        append_obs(raw, observation)
                        continue
                    failed = [
                        c for c in valid_checks
                        if str(c.get("status")).lower() in {"fail", "failed", "unknown"}
                    ]
                    needs_revision = bool(needs_revision_raw or failed)
                    vrec = {
                        "validation_id": f"V{len(validations)+1}",
                        "candidate_id": last_exec["candidate_id"],
                        "checks": valid_checks,
                        "needs_revision": needs_revision,
                        "model_needs_revision": needs_revision_raw,
                        "reason": reason,
                    }
                    validations.append(vrec)
                    if needs_revision:
                        validated_candidate_id = ""
                    else:
                        validated_candidate_id = last_exec["candidate_id"]
                    observation = {
                        "ok": True,
                        "validation_id": vrec["validation_id"],
                        "candidate_id": last_exec["candidate_id"],
                        "accepted_for_finish": not needs_revision,
                        "needs_revision": needs_revision,
                        "next": (
                            "Submit a revised candidate SQL addressing the failed check(s)."
                            if needs_revision
                            else "Latest candidate passed validation; action=finish is now allowed."
                        ),
                    }
                    add_turn(call_tele, obj, raw, "validate", observation, 0.0)
                    append_obs(raw, observation)
                    continue

                if action == "finish":
                    last_exec = next((c for c in reversed(candidates) if c["execution"].get("ok")), None)
                    if last_exec is None:
                        observation = {"ok": False, "error": "No executable candidate exists yet. Submit action=candidate first."}
                        add_turn(call_tele, obj, raw, "finish_blocked_no_candidate", observation, 0.0)
                        append_obs(raw, observation)
                        continue
                    if sql and SD.normalize_sql(sql) != SD.normalize_sql(last_exec["sql"]):
                        if len(candidates) >= args.max_candidates:
                            observation = {"ok": False, "error": "candidate revision budget exhausted; validate and finish the latest candidate"}
                            add_turn(call_tele, obj, raw, "finish_revision_blocked", observation, 0.0)
                        else:
                            execution, elapsed_ms = SD.execute_tool_sql(sql, db_file, db_id, 25)
                            cid = f"C{len(candidates)+1}"
                            candidates.append(
                                {
                                    "candidate_id": cid,
                                    "sql": sql,
                                    "reason": reason,
                                    "execution": execution,
                                    "source_action": "finish_with_new_sql",
                                }
                            )
                            validated_candidate_id = ""
                            observation = {
                                "ok": True,
                                "candidate_id": cid,
                                "execution": execution,
                                "note": "Different SQL in finish was executed as a new candidate. It must be validated before finish.",
                            }
                            add_turn(call_tele, obj, raw, "candidate_from_finish", execution, elapsed_ms)
                        append_obs(raw, observation)
                        continue
                    if validated_candidate_id != last_exec["candidate_id"]:
                        observation = {
                            "ok": False,
                            "error": f"Final validation required. Call action=validate for the latest executed candidate {last_exec['candidate_id']} before finish.",
                        }
                        add_turn(call_tele, obj, raw, "finish_blocked_unvalidated", observation, 0.0)
                        append_obs(raw, observation)
                        continue
                    add_turn(call_tele, obj, raw, "finish", {"ok": True, "accepted_candidate_id": last_exec["candidate_id"]}, None)
                    selected_sql = last_exec["sql"]
                    selected_candidate_id = last_exec["candidate_id"]
                    finish_mode = "validated_then_finished"
                    break

                # candidate / revise / unknown SQL-bearing action
                if not sql:
                    observation = {"ok": False, "error": "candidate action requires one complete WITH/SELECT sql"}
                    add_turn(call_tele, obj, raw, "candidate_missing_sql", observation, 0.0)
                    append_obs(raw, observation)
                    continue
                if len(candidates) >= args.max_candidates:
                    observation = {
                        "ok": False,
                        "error": f"candidate budget exhausted ({args.max_candidates}); validate or finish the latest candidate",
                    }
                    add_turn(call_tele, obj, raw, "candidate_budget_exhausted", observation, 0.0)
                    append_obs(raw, observation)
                    continue
                execution, elapsed_ms = SD.execute_tool_sql(sql, db_file, db_id, 25)
                cid = f"C{len(candidates)+1}"
                candidates.append(
                    {
                        "candidate_id": cid,
                        "sql": sql,
                        "reason": reason,
                        "execution": execution,
                        "source_action": action,
                    }
                )
                validated_candidate_id = ""
                duplicate = len(candidates) > 1 and SD.normalize_sql(sql) == SD.normalize_sql(candidates[-2]["sql"])
                observation = {
                    "candidate_id": cid,
                    "execution": execution,
                    "duplicate_of_previous_candidate": duplicate,
                    "required_next": "Inspect the actual columns/rows against the question, then call action=validate (and revise if needed).",
                }
                add_turn(call_tele, obj, raw, "candidate", execution, elapsed_ms)
                append_obs(raw, observation)

            if not selected_candidate_id:
                # If budget ends after a successful validation, finish with that
                # validated candidate; otherwise preserve the last executable one
                # but mark the run as non-finished for transparency.
                last_exec = next((c for c in reversed(candidates) if c["execution"].get("ok")), None)
                if last_exec is not None and validated_candidate_id == last_exec["candidate_id"]:
                    selected_sql = last_exec["sql"]
                    selected_candidate_id = last_exec["candidate_id"]
                    finish_mode = "max_turns_used_validated_candidate"
                elif last_exec is not None:
                    selected_sql = last_exec["sql"]
                    selected_candidate_id = last_exec["candidate_id"]
                    finish_mode = "max_turns_used_last_unvalidated_candidate"
            if not selected_sql or not selected_candidate_id:
                raise RuntimeError("no_executable_candidate_within_turn_budget")
        except Exception as exc:  # noqa: BLE001
            error = f"{type(exc).__name__}: {str(exc)[:500]}"
            selected_sql = old_sql
            selected_candidate_id = ""
            finish_mode = "failed_kept_old"

        first_candidate = candidates[0]["sql"] if candidates else ""
        return {
            "index": index,
            "status": "ok" if not error else "guided_dynamic_failed",
            "prior_selected_sql": old_sql,
            "prior_selected": old.get("selected"),
            "selected_sql": selected_sql,
            "selected_candidate_id": selected_candidate_id,
            "selected": (
                "guided_dynamic_failed_kept_old"
                if error
                else "guided_dynamic_candidate"
            ),
            "agent": {
                "version": "guided_dynamic_v2_fewshot" if args.fewshot else "guided_dynamic_v2",
                "finish_mode": finish_mode,
                "turns": turns,
                "queries": queries,
                "candidates": candidates,
                "validations": validations,
                "n_turns": len(turns),
                "n_queries": len(queries),
                "n_candidates": len(candidates),
                "n_validations": len(validations),
                "n_candidate_revisions": max(0, len([c for c in candidates if c["execution"].get("ok")]) - 1),
                "final_changed_from_first": bool(
                    first_candidate
                    and SD.normalize_sql(first_candidate) != SD.normalize_sql(selected_sql)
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
                f"validations={ag['n_validations']}",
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
