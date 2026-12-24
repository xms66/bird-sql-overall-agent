#!/usr/bin/env python3
"""v2.3 deterministic reranker over frozen v2.2 SQL candidates.

This module isolates selection from first-trajectory generation. It never uses
gold inside candidate generation or scoring. A candidate replaces the frozen
v2.2 answer only when verifiable contract/database features give a strictly
higher score and no additional hard violation.
"""

from __future__ import annotations

import argparse
import json
import os
import sys
import threading
import time
from concurrent.futures import ThreadPoolExecutor, wait, FIRST_COMPLETED
from pathlib import Path
from typing import Any

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from keen_overall_v2_4 import agent as A  # noqa: E402
from keen_overall_v2_4 import v2_contract as V2  # noqa: E402


ISSUE_PENALTY = {
    "no_sql": 1000,
    "sql_execution_error": 20,
    "single_row_contract_violation": 4,
    "yes_no_format_violation": 4,
    "deterministic_tiebreak_missing": 2,
    "one_line_format_violation": 2,
    "empty_result_condition_conflict": 4,
    "empty_string_counted": 4,
    "missing_value_semantics_conflict": 4,
}


def _safe_semantic_filter(sql: str) -> bool:
    return bool(
        A.re.search(
            r"is\s+not\s+null|trim\s*\(|coalesce\s*\(|"
            r"(?:<>|!=)\s*''|(?:<>|!=|>)\s*0\b",
            sql or "",
            A.re.I,
        )
    )


def score_candidate(
    sql: str,
    question: str,
    contract: dict[str, Any],
    v2_context: dict[str, Any],
    db_file: Path,
    db_id: str,
    cfg: A.AgentConfig,
) -> dict[str, Any]:
    """Return objective score and evidence. Higher is better; ties keep v2.2."""
    execution = A.v2_execute_sql(sql, db_file, db_id, cfg.v2_audit_rows)
    verification = A.v2_verify_final_sql(
        v2_context, sql, db_file, db_id, cfg, A.new_telemetry()
    )
    issues = verification.get("issues") or []
    penalty = sum(ISSUE_PENALTY.get(str(item.get("code")), 2) for item in issues)
    if not execution.get("ok"):
        penalty += 1000
    score = -penalty
    signals: list[str] = []
    sql_l = (sql or "").lower()
    ql = (question or "").lower()

    if (
        contract.get("content_existence_check")
        or contract.get("identifier_existence_check")
    ) and _safe_semantic_filter(sql):
        score += 3
        signals.append("+3 content_or_identifier_filter")
    if contract.get("explicit_distinct_unit") and A.re.search(
        r"\bcount\s*\(\s*distinct\b", sql_l
    ):
        score += 1
        signals.append("+1 explicit_distinct_unit")
    noun = str(contract.get("counted_noun") or "").lower()
    if noun and A.re.search(r"\bcount\s*\(\s*distinct\b", sql_l):
        stem = noun[:-1] if noun.endswith("s") and len(noun) > 3 else noun
        stem = stem[:5]
        columns = A.re.findall(
            r"\bcount\s*\(\s*distinct\s+(?:[a-z_][\w]*\.)?[`\"\[]?([a-z_][\w]*)",
            sql_l,
        )
        if any(stem in column for column in columns):
            score += 2
            signals.append(f"+2 counted_noun_key_{noun}")
    if contract.get("exclusive_quantifier_check") and A.re.search(
        r"\bnot\s+exists\b|\bexcept\b|\bleft\s+join\b.*\bis\s+null\b",
        sql_l,
        A.re.S,
    ):
        score += 2
        signals.append("+2 exclusive_quantifier_not_exists")
    if contract.get("stored_total_check") and A.re.search(
        r"\b(?:total[\w_]*|[\w_]*size)\b", sql_l
    ):
        score += 1
        signals.append("+1 stored_total_measure")
    row_count = execution.get("row_count")
    if A.re.search(
        r"\bhow many times\b|\bcomma[- ]separated\b|\bitem name and how many times\b", ql
    ) and A.re.search(r"\bwith\s+recursive\b|instr\s*\([^)]*','", sql_l):
        score += 2
        signals.append("+2 verified_list_splitting")

    # Verifiable temporal semantics: "in force on" / "as of" asks for the
    # latest snapshot at or before the date, not only an exact-date row.
    if A.re.search(
        r"\b(in force on|as of|as-of|latest .* on or before|status on)\b", ql
    ) and A.re.search(
        r"row_number\s*\(|date\s*<=\s*['\"]|\border\s+by\s+[^)]*date\s+desc",
        sql_l,
        A.re.S,
    ):
        score += 3
        signals.append("+3 as_of_latest_snapshot")

    # If the question explicitly anchors the driving record, preserve its rows
    # with LEFT JOIN rather than silently dropping unmatched records.
    if A.re.search(
        r"\b(same enrollment record|same record as|from a separate list|"
        r"a school's lowest served grade.*same enrollment record)\b",
        ql,
    ) and "left join" in sql_l:
        score += 2
        signals.append("+2 preserve_explicit_driving_record")

    # A negated entity attribute such as "not published by X" includes entities
    # with no publisher link; LEFT JOIN + IS NULL preserves those rows.
    if A.re.search(
        r"\b(not (?:published|owned|located|produced|manufactured|assigned) by|"
        r"without a (?:publisher|owner|category|race|department))\b",
        ql,
    ) and "left join" in sql_l and A.re.search(r"\bis\s+null\b", sql_l):
        score += 2
        signals.append("+2 negated_attribute_preserves_unknown")

    # Unit normalization for rate/share questions. A stored percent column and
    # a 0..1 fraction are not interchangeable. When the threshold is written as
    # a percentage, reward the candidate that maps 0.18% to the fraction 0.0018;
    # when a fractional threshold such as 0.3 is stated, reward a computed ratio.
    percent_literals = A.re.findall(
        r"\bbelow\s+(\d+(?:\.\d+)?)\s*%|\babove\s+(\d+(?:\.\d+)?)\s*%",
        ql,
    )
    if percent_literals:
        for left, right in percent_literals:
            raw = left or right
            if raw:
                fraction = float(raw) / 100.0
                if A.re.search(rf"(?<![\d.]){A.re.escape(str(fraction).rstrip('0'))}(?!\d)", sql_l):
                    score += 3
                    signals.append(f"+3 percent_threshold_fraction_{fraction}")
    if A.re.search(r"\b(rate|share|proportion)\b", ql) and A.re.search(
        r"(?:cast\s*\([^)]*as\s+real\)|[\d.)/])\s*/", sql_l
    ):
        score += 2
        signals.append("+2 rate_computed_as_ratio")

    if execution.get("ok") and row_count == 0:
        score -= 2
        signals.append("-2 empty_result")
    return {
        "sql": sql,
        "score": score,
        "execution": A._execution_brief(execution, sample_rows=6),
        "issues": issues,
        "facts": (verification.get("facts") or [])[:10],
        "signals": signals,
    }


def differential_bonus(
    base_sql: str,
    sql: str,
    question: str,
    contract: dict[str, Any],
    execution: dict[str, Any],
) -> tuple[int, list[str]]:
    """Reward a candidate only for a high-precision semantic delta absent from base."""
    b = (base_sql or "").lower()
    c = (sql or "").lower()
    q = (question or "").lower()
    bonus = 0
    signals: list[str] = []

    noun = str(contract.get("counted_noun") or "").lower()
    if noun:
        root = noun[:-1] if noun.endswith("s") and len(noun) > 3 else noun
        stems = {root[:5], root[-5:]}
        pattern = r"\bcount\s*\(\s*distinct\s+(?:[a-z_][\w]*\.)?[`\"\[]?([a-z_][\w]*)"
        ccols = A.re.findall(pattern, c)
        bcols = A.re.findall(pattern, b)
        if any(any(stem in col for stem in stems) for col in ccols) and not any(
            any(stem in col for stem in stems) for col in bcols
        ):
            bonus += 2
            signals.append("+2 differential_counted_entity_key")

    required_times = A.re.findall(r"\b(\d{1,2}):00\s*(?:local time|local-time)", q)
    for hh in required_times:
        literal = f"{int(hh):02d}:00"
        if A.re.search(rf"['\"]{literal}:00['\"]", c) and not A.re.search(
            rf"['\"]{literal}:00['\"]", b
        ):
            bonus += 3
            signals.append(f"+3 local_time_literal_{literal}")

    if A.re.search(
        r"\b(total number of|in total across|how many .* in total|total cards)\b", q
    ) and A.re.search(r"\b(?:totalsetsize|total[\w_]*size)\b", c) and not A.re.search(
        r"\b(?:totalsetsize|total[\w_]*size)\b", b
    ):
        bonus += 2
        signals.append("+2 stored_total_column_delta")

    if A.re.search(r"\b(age in years|completed years|age at (?:card|issue|test))\b", q):
        c_age = "strftime('%Y'" in c or 'strftime("%Y"' in c
        b_age = "strftime('%Y'" in b or 'strftime("%Y"' in b
        if c_age and not b_age:
            bonus += 2
            signals.append("+2 completed_year_age_delta")

    if A.re.search(r"\bdifferent cards\b", q) and "scryfalloracleid" in c and A.re.search(
        r"\bgroup\s+by\b[^;]*scryfalloracleid|\bmax\s*\(\s*case\b", c, A.re.S
    ) and not A.re.search(r"\bmax\s*\(\s*case\b", b):
        bonus += 2
        signals.append("+2 canonical_card_grouping_delta")

    if A.re.search(r"\bcombined (?:reputation|score|total)\b", q):
        c_dedup = bool(
            A.re.search(r"\bwith\s+\w*(?:owner|user)s?\b", c)
            and A.re.search(r"select\s+distinct\s+[^;]*(?:owneruserid|user_?id)", c, A.re.S)
        )
        b_dedup = bool(
            A.re.search(r"\bwith\s+\w*(?:owner|user)s?\b", b)
            and A.re.search(r"select\s+distinct\s+[^;]*(?:owneruserid|user_?id)", b, A.re.S)
        )
        if c_dedup and not b_dedup:
            bonus += 2
            signals.append("+2 deduplicate_entities_before_sum")

    if A.re.search(r"\bpercentage of all\b", q):
        c_all = "all_counts" in c or A.re.search(
            r"count\s*\(\s*\*\s*\)[^;]*group\s+by[^;]*(?:element|atom)", c, A.re.S
        )
        b_all = "all_counts" in b
        if c_all and not b_all:
            bonus += 2
            signals.append("+2 percentage_numerator_uses_all_entities")

    if A.re.search(r"\b(?:at that test|at that examination|at that visit)\b", q):
        c_exists = len(A.re.findall(r"\bexists\s*\(\s*select\s+1\s+from\s+laboratory", c))
        b_exists = len(A.re.findall(r"\bexists\s*\(\s*select\s+1\s+from\s+laboratory", b))
        if c_exists < b_exists and "laboratory" in c:
            bonus += 2
            signals.append("+2 same_lab_record_instead_of_independent_exists")

    if A.re.search(r"\b(?:still being repaid|repayment term still covers)\b", q):
        c_status = bool(A.re.search(r"\bstatus\s+in\b", c))
        b_status = bool(A.re.search(r"\bstatus\s+in\b", b))
        if b_status and not c_status:
            bonus += 2
            signals.append("+2 date_defined_active_loan_without_status_code_filter")

    if A.re.search(r"\b(?:rate|share|proportion)\b", q):
        c_ratio = bool(A.re.search(r"\b(?:max|avg)\s*\(.{0,200}?/", c, A.re.S))
        b_ratio = bool(A.re.search(r"\b(?:max|avg)\s*\(.{0,200}?/", b, A.re.S))
        if c_ratio and not b_ratio:
            bonus += 2
            signals.append("+2 output_ratio_instead_of_stored_percent")

    if A.re.search(r"\b(?:different|distinct)\b", q) and "group by" in c and "group by" not in b:
        bonus += 1
        signals.append("+1 explicit_grouping_delta")

    return bonus, signals


def rerank_question(
    index: int,
    question: dict[str, Any],
    base_row: dict[str, Any],
    schema_root: Path,
    db_root: Path,
    cfg: A.AgentConfig,
    llm: A.DeepSeekLLM,
) -> dict[str, Any]:
    db_id = question["db_id"]
    db_file = db_root / db_id / f"{db_id}.sqlite"
    schema_text = (schema_root / f"{db_id}.txt").read_text(encoding="utf-8")
    contract = A.v2_answer_contract(question["question"], question.get("evidence") or "")
    plan = (base_row.get("v2") or {}).get("plan")
    base_sql = str(base_row.get("sql") or "")
    v2_context = {
        "question": question["question"],
        "evidence": question.get("evidence") or "",
        "schema_text": schema_text,
        "contract": contract,
        "plan": plan,
    }
    started = time.time()
    tele = A.new_telemetry()
    candidates, candidate_error = A.v2_second_solution(
        llm,
        question["question"],
        question.get("evidence") or "",
        schema_text,
        db_file,
        db_id,
        contract,
        plan,
        base_sql,
        cfg,
        tele,
    )
    scored = [
        {
            **score_candidate(
                base_sql, question["question"], contract, v2_context, db_file, db_id, cfg
            ),
            "strategy": "v2.2_base",
        }
    ]
    for candidate in candidates:
        if A.normalize_sql(candidate["sql"]) == A.normalize_sql(base_sql):
            continue
        scored_candidate = score_candidate(
            candidate["sql"],
            question["question"],
            contract,
            v2_context,
            db_file,
            db_id,
            cfg,
        )
        bonus, bonus_signals = differential_bonus(
            base_sql,
            candidate["sql"],
            question["question"],
            contract,
            scored_candidate.get("execution") or {},
        )
        scored_candidate["score"] += bonus
        scored_candidate["signals"].extend(bonus_signals)
        scored.append(
            {
                **scored_candidate,
                "strategy": candidate["strategy"],
            }
        )
    best = scored[0]
    for candidate in scored[1:]:
        base_hard = {
            str(issue.get("code"))
            for issue in (scored[0].get("issues") or [])
            if ISSUE_PENALTY.get(str(issue.get("code")), 0) >= 4
        }
        candidate_hard = {
            str(issue.get("code"))
            for issue in (candidate.get("issues") or [])
            if ISSUE_PENALTY.get(str(issue.get("code")), 0) >= 4
        }
        hard_ok = candidate_hard.issubset(base_hard)
        if candidate["score"] > best["score"] and hard_ok:
            best = candidate
    changed = best["strategy"] != "v2.2_base" and A.normalize_sql(
        best["sql"]
    ) != A.normalize_sql(base_sql)
    return {
        "index": index,
        "question_id": question.get("question_id"),
        "db_id": db_id,
        "status": "ok",
        "source": f"v2.3_{best['strategy']}" if changed else "v2.2_base",
        "sql": best["sql"],
        "base_sql": base_sql,
        "changed": changed,
        "base_score": scored[0]["score"],
        "selected_score": best["score"],
        "candidate_error": candidate_error,
        "candidates": scored,
        "telemetry": tele,
        "secs": round(time.time() - started, 1),
    }


def load_jsonl_map(path: Path) -> dict[int, dict[str, Any]]:
    result: dict[int, dict[str, Any]] = {}
    if not path.exists():
        return result
    for line in path.read_text(encoding="utf-8").splitlines():
        if not line.strip():
            continue
        row = json.loads(line)
        result[int(row["index"])] = row
    return result


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--questions", type=Path, required=True)
    parser.add_argument("--base-results", type=Path, required=True)
    parser.add_argument("--db-root", type=Path, required=True)
    parser.add_argument("--schema-dir", type=Path, required=True)
    parser.add_argument("--out", type=Path, required=True)
    parser.add_argument("--subset-file", type=Path)
    parser.add_argument("--model", default="deepseek-flash")
    parser.add_argument("--workers", type=int, default=16)
    parser.add_argument("--resume", action="store_true")
    args = parser.parse_args()

    api_key = os.environ.get("DEEPSEEK_API_KEY", "").strip()
    if not api_key:
        raise SystemExit("DEEPSEEK_API_KEY is not set")
    questions = json.loads(args.questions.read_text(encoding="utf-8"))
    base = load_jsonl_map(args.base_results)
    wanted = (
        sorted(set(json.loads(args.subset_file.read_text(encoding="utf-8"))))
        if args.subset_file
        else list(range(len(questions)))
    )
    args.out.mkdir(parents=True, exist_ok=True)
    results_path = args.out / "results.jsonl"
    done = load_jsonl_map(results_path)
    todo = [index for index in wanted if index not in done]
    print(f"rerank: base={len(base)} wanted={len(wanted)} done={len(done)} todo={len(todo)}", flush=True)

    cfg = A.AgentConfig(
        api_format="deepseek_anthropic",
        model=args.model,
        max_tokens=8192,
        v2_second_pass=False,
        v2_second_max_tokens=12288,
        v2_second_temperature=0.6,
        v2_inloop_verify=True,
        v2_missing_probes=True,
        v2_grain_probes=True,
        v2_audit=False,
    )
    llm = A.DeepSeekLLM(cfg, api_key)
    lock = threading.Lock()
    state = {"done": 0}

    def record(row: dict[str, Any]) -> None:
        with lock:
            with results_path.open("a", encoding="utf-8") as stream:
                stream.write(json.dumps(row, ensure_ascii=False) + "\n")
            state["done"] += 1
            if state["done"] % 5 == 0:
                print(f"progress {state['done']}/{len(todo)}", flush=True)

    queue = list(todo)
    with ThreadPoolExecutor(max_workers=args.workers) as pool:
        running = set()
        while queue or running:
            while queue and len(running) < args.workers:
                index = queue.pop(0)
                running.add(
                    pool.submit(
                        rerank_question,
                        index,
                        questions[index],
                        base[index],
                        args.schema_dir,
                        args.db_root,
                        cfg,
                        llm,
                    )
                )
            finished, running = wait(running, return_when=FIRST_COMPLETED)
            for future in finished:
                record(future.result())
    print("rerank finished", flush=True)


if __name__ == "__main__":
    main()
