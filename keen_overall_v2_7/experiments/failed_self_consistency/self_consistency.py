#!/usr/bin/env python3
"""v2.7: execution-consensus ensemble over independent DeepSeek solvers.

Design goals:
- same model only (DeepSeek Flash), no gold and no question-ID rules;
- four general solver roles add independent SQL candidates;
- candidates are deduplicated by normalized SQL and clustered by exact SQLite
  result sets (the benchmark's strict EX relation);
- override v2.6 only when >=3 distinct SQLs agree on the same result and form
  a strict majority of all executable unique candidates;
- otherwise preserve the v2.6 answer (safe fallback).
"""

from __future__ import annotations

import argparse
import json
import os
import sqlite3
import sys
import threading
import time
from collections import Counter
from concurrent.futures import ThreadPoolExecutor, as_completed
from pathlib import Path
from typing import Any

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from keen_overall_v2_4 import agent as A  # noqa: E402
from keen_overall_v2_4 import v2_contract as V2  # noqa: E402
from keen_overall_v2_6 import selector_v26 as S26  # noqa: E402


MODE_CONFIGS: dict[str, tuple[float, str]] = {
    "clean_room": (
        0.35,
        """You are an independent SQLite analyst solving a BIRD text-to-SQL question from scratch.
Do not assume any earlier candidate exists. Derive the query only from the question,
Evidence and full M-Schema. Before writing SQL, determine internally:
1) requested output columns, order, types, rounding and row grain;
2) driving entity/record and whether unmatched rows must be preserved;
3) joins and one-to-many fan-out;
4) every filter, strict/inclusive boundary, negation, NULL/unknown/placeholder policy;
5) aggregation key, DISTINCT scope, denominator and zero-group semantics;
6) extremum, ties, ordering and whether all tied rows must be returned.
Return strict JSON only: {"sql":"one complete WITH/SELECT SQLite statement","reason":"..."}.""",
    ),
    "spec_auditor": (
        0.55,
        """You are a skeptical SQL auditor. Independently solve the question from the
question, Evidence, full M-Schema, provisional semantic specification and executed
probe observations. Treat the specification only as a hypothesis: verify every unit,
join, filter, boundary, NULL rule, aggregation grain, denominator and tie rule.
Correct anything unsupported and return a fresh executable SQLite query.
Return strict JSON only: {"sql":"one complete WITH/SELECT SQLite statement","reason":"..."}.""",
    ),
    "relational_plan": (
        0.75,
        """You are a relational-query specialist. Build a concise logical plan from the
question, Evidence and full M-Schema: entities -> join graph -> row predicates ->
grouping/key -> aggregate or projection -> extremum/tie -> ordering/output contract.
Then translate that plan to one complete SQLite WITH/SELECT query. Pay special attention
to same-record predicates, distinct entity counting, anti-joins, inclusive zero rows,
strict inequalities and set/tie cardinality.
Return strict JSON only: {"sql":"one complete WITH/SELECT SQLite statement","reason":"..."}.""",
    ),
    "counterexample_guard": (
        0.9,
        """You are a defensive SQL verifier asked to solve the question directly without
looking at any prior SQL. Before finalizing, actively reject these failure modes:
wrong driving rows, INNER JOIN dropping required zeros, join fan-out double counting,
COUNT(*) instead of COUNT(DISTINCT entity), independent EXISTS predicates that must
match one record, wrong numerator/denominator population, unstated NULL filters,
off-by-one strict boundaries, returning only one row when ties must all be listed,
and changing numeric/text/time output types. Use only the question, Evidence and
full M-Schema. Return strict JSON only: {"sql":"one complete WITH/SELECT SQLite statement","reason":"..."}.""",
    ),
}


def complete_json(
    llm: A.DeepSeekLLM,
    messages: list[dict[str, str]],
    temperature: float,
    max_tokens: int = 12288,
) -> tuple[dict[str, Any] | None, str, Any, dict[str, Any]]:
    total = A.new_telemetry()
    last_raw: str = ""
    last_finish: Any = None
    budgets = [max_tokens]
    if max_tokens < 16384:
        budgets.append(16384)
    for budget in budgets:
        call_tele = A.new_telemetry()
        raw, finish = llm.complete(
            messages, temperature, call_tele, max_tokens=budget
        )
        for key, value in call_tele.items():
            if isinstance(value, (int, float)):
                total[key] = total.get(key, 0) + value
        obj = V2.parse_json_object(raw)
        last_raw, last_finish = raw, finish
        if obj is not None:
            return obj, raw, finish, total
    return None, last_raw, last_finish, total


def execute_full(
    sql: str, db_file: Path, timeout_s: float = 30.0
) -> dict[str, Any]:
    """Validate read-only SQL and return the full exact EX row set."""
    if not sql or not sql.strip():
        return {"ok": False, "rows": set(), "error": "empty_sql"}
    try:
        A.st.validate_readonly_sql(sql)
    except Exception as exc:  # noqa: BLE001
        return {"ok": False, "rows": set(), "error": f"validation: {exc}"}
    deadline = time.time() + timeout_s
    try:
        con = sqlite3.connect(f"file:{db_file}?mode=ro", uri=True)
        con.text_factory = lambda b: b.decode("utf-8", errors="replace")
        con.set_progress_handler(
            lambda: 1 if time.time() > deadline else 0, 10000
        )
        try:
            rows = con.execute(sql).fetchall()
        finally:
            con.close()
        return {"ok": True, "rows": {tuple(row) for row in rows}, "error": ""}
    except Exception as exc:  # noqa: BLE001
        return {"ok": False, "rows": set(), "error": f"{type(exc).__name__}: {str(exc)[:240]}"}


def same_result(left: dict[str, Any], right: dict[str, Any]) -> bool:
    return bool(left.get("ok") and right.get("ok") and left["rows"] == right["rows"])


def result_signature(result: dict[str, Any]) -> str:
    """Only for diagnostics; equality decisions use native Python row-set equality."""
    if not result.get("ok"):
        return "ERROR"
    rows = sorted(result["rows"], key=repr)
    return repr(rows)[:500]


def load_jsonl(path: Path) -> dict[int, dict[str, Any]]:
    rows: dict[int, dict[str, Any]] = {}
    if not path.exists():
        return rows
    for line in path.read_text(encoding="utf-8").splitlines():
        if line.strip():
            row = json.loads(line)
            rows[int(row["index"])] = row
    return rows


def load_generation_cache(path: Path) -> dict[tuple[int, str], dict[str, Any]]:
    cache: dict[tuple[int, str], dict[str, Any]] = {}
    if not path.exists():
        return cache
    for line in path.read_text(encoding="utf-8").splitlines():
        if line.strip():
            row = json.loads(line)
            cache[(int(row["index"]), str(row["mode"]))] = row
    return cache


def build_messages(
    mode: str,
    question: dict[str, Any],
    schema_text: str,
    prior: dict[str, Any],
) -> list[dict[str, str]]:
    if mode == "spec_auditor":
        user = (
            f"Question:\n{question['question']}\n\n"
            f"Evidence:\n{question.get('evidence') or ''}\n\n"
            f"Full M-Schema:\n{schema_text}\n\n"
            "Provisional specification:\n"
            f"{json.dumps(prior.get('spec') or {}, ensure_ascii=False, indent=2)}\n\n"
            "Executed read-only probes:\n"
            f"{json.dumps(prior.get('probes') or [], ensure_ascii=False, indent=2)}"
        )
    else:
        user = (
            f"Question:\n{question['question']}\n\n"
            f"Evidence:\n{question.get('evidence') or ''}\n\n"
            f"Full M-Schema:\n{schema_text}"
        )
    return [
        {"role": "system", "content": MODE_CONFIGS[mode][1]},
        {"role": "user", "content": user},
    ]


def cluster_and_select(
    index: int,
    prior: dict[str, Any],
    generated: list[dict[str, Any]],
    db_file: Path,
) -> dict[str, Any]:
    """Cluster unique executable SQLs by exact result-set equality."""
    raw_candidates: list[dict[str, Any]] = [
        {
            "mode": "v2.4_base",
            "sql": str(prior.get("base_sql") or ""),
        },
        {
            "mode": "v2.6_spec",
            "sql": str(prior.get("new_sql") or ""),
        },
    ]
    for item in generated:
        if item.get("sql"):
            raw_candidates.append({"mode": item["mode"], "sql": item["sql"]})

    unique: list[dict[str, Any]] = []
    seen: set[str] = set()
    for candidate in raw_candidates:
        normalized = A.normalize_sql(candidate["sql"])
        if not normalized or normalized in seen:
            continue
        seen.add(normalized)
        execution = execute_full(candidate["sql"], db_file)
        unique.append(
            {
                **candidate,
                "normalized": normalized,
                "execution": execution,
                "signature": result_signature(execution),
            }
        )

    valid = [candidate for candidate in unique if candidate["execution"].get("ok")]
    clusters: list[list[int]] = []
    assigned: set[int] = set()
    for i, candidate in enumerate(valid):
        if i in assigned:
            continue
        members = [i]
        assigned.add(i)
        for j in range(i + 1, len(valid)):
            if j in assigned:
                continue
            if same_result(candidate["execution"], valid[j]["execution"]):
                members.append(j)
                assigned.add(j)
        clusters.append(members)
    clusters.sort(key=lambda members: (-len(members), members[0]))

    prior_selected_sql = str(prior.get("selected_sql") or "")
    prior_exec = execute_full(prior_selected_sql, db_file)
    decision = "v2.6_fallback"
    selected_sql = prior_selected_sql
    consensus: dict[str, Any] = {
        "n_unique": len(unique),
        "n_executable_unique": len(valid),
        "max_cluster_size": len(clusters[0]) if clusters else 0,
        "selected": False,
        "reason": "no_executable_candidates",
    }
    if clusters and prior_exec.get("ok"):
        top = clusters[0]
        top_size = len(top)
        share = top_size / len(valid) if valid else 0.0
        strict_unique_max = (
            len(clusters) == 1 or top_size > len(clusters[1])
        )
        consensus.update(
            {
                "max_cluster_size": top_size,
                "share": round(share, 4),
                "strict_unique_max": strict_unique_max,
            }
        )
        if top_size >= 3 and share > 0.5 and strict_unique_max:
            consensus["selected"] = True
            consensus["reason"] = "three_plus_distinct_sql_strict_majority"
            # If v2.6 already matches the consensus result, preserve its exact SQL.
            matches_prior = same_result(prior_exec, valid[top[0]]["execution"])
            if matches_prior:
                selected_sql = prior_selected_sql
                decision = "v2.6_confirmed_by_consensus"
            else:
                members = [valid[j] for j in top]
                # Prefer an existing v2.6 candidate if it belongs to the cluster;
                # otherwise the shortest normalized SQL is deterministic and
                # every member produces the same benchmark answer table.
                preferred = next(
                    (
                        candidate
                        for candidate in members
                        if candidate["mode"] in {"v2.4_base", "v2.6_spec"}
                    ),
                    None,
                )
                representative = preferred or min(
                    members, key=lambda c: (len(c["normalized"]), c["mode"])
                )
                selected_sql = representative["sql"]
                decision = "v2.7_consensus_override"
        else:
            consensus["reason"] = "no_3plus_strict_majority"

    return {
        "index": index,
        "status": "ok",
        "prior_selected_sql": prior_selected_sql,
        "prior_selected": prior.get("selected"),
        "selected_sql": selected_sql,
        "sql": selected_sql,
        "selected": decision,
        "consensus": consensus,
        "candidate_summaries": [
            {
                "mode": c["mode"],
                "sql": c["sql"],
                "ok": bool(c["execution"].get("ok")),
                "error": c["execution"].get("error") or "",
                "signature": c["signature"],
            }
            for c in unique
        ],
        "telemetry": {
            "generated_samples": len(generated),
            "api_calls": sum(
                int((g.get("telemetry") or {}).get("api_calls") or 0)
                for g in generated
            ),
            "prompt_tokens": sum(
                int((g.get("telemetry") or {}).get("prompt_tokens") or 0)
                for g in generated
            ),
            "cache_read_tokens": sum(
                int((g.get("telemetry") or {}).get("cache_read_tokens") or 0)
                for g in generated
            ),
            "completion_tokens": sum(
                int((g.get("telemetry") or {}).get("completion_tokens") or 0)
                for g in generated
            ),
        },
    }


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--questions", type=Path, required=True)
    parser.add_argument("--prior-results", type=Path, required=True)
    parser.add_argument("--schema-dir", type=Path, required=True)
    parser.add_argument("--db-root", type=Path, required=True)
    parser.add_argument("--subset-file", type=Path, required=True)
    parser.add_argument("--out", type=Path, required=True)
    parser.add_argument("--workers", type=int, default=10)
    parser.add_argument("--modes", default=",".join(MODE_CONFIGS))
    args = parser.parse_args()

    key = os.environ.get("DEEPSEEK_API_KEY", "").strip()
    if not key:
        raise SystemExit("DEEPSEEK_API_KEY is not set")
    S26.relax_readonly_values_validator()
    questions = {
        int(q["question_id"]): q
        for q in json.loads(args.questions.read_text(encoding="utf-8"))
    }
    prior_rows = load_jsonl(args.prior_results)
    wanted = sorted(set(json.loads(args.subset_file.read_text(encoding="utf-8"))))
    modes = [mode.strip() for mode in args.modes.split(",") if mode.strip()]
    for mode in modes:
        if mode not in MODE_CONFIGS:
            raise SystemExit(f"unknown mode: {mode}")

    args.out.mkdir(parents=True, exist_ok=True)
    gen_path = args.out / "generations.jsonl"
    cache = load_generation_cache(gen_path)
    cfg = A.AgentConfig(
        api_format="deepseek_anthropic",
        model="deepseek-flash",
        max_tokens=12288,
        v2_second_pass=False,
    )
    llm = A.DeepSeekLLM(cfg, key)
    write_lock = threading.Lock()

    pending = [
        (index, mode)
        for index in wanted
        for mode in modes
        if (index, mode) not in cache
    ]
    print(
        f"v27: wanted={len(wanted)} modes={len(modes)} cached={len(cache)} pending={len(pending)}",
        flush=True,
    )

    def generate(index: int, mode: str) -> dict[str, Any]:
        started = time.time()
        q = questions[index]
        db_id = str(q["db_id"])
        schema_text = (args.schema_dir / f"{db_id}.txt").read_text(encoding="utf-8")
        prior = prior_rows[index]
        temperature, _ = MODE_CONFIGS[mode]
        messages = build_messages(mode, q, schema_text, prior)
        try:
            obj, raw, finish, tele = complete_json(
                llm, messages, temperature=temperature, max_tokens=12288
            )
            sql = str((obj or {}).get("sql") or "").strip()
            reason = str((obj or {}).get("reason") or "")[:2000]
            error = "" if sql else "parse_or_empty_sql"
        except Exception as exc:  # noqa: BLE001
            sql, reason, raw, finish, tele, error = (
                "",
                "",
                "",
                None,
                A.new_telemetry(),
                f"{type(exc).__name__}: {str(exc)[:400]}",
            )
        return {
            "index": index,
            "mode": mode,
            "temperature": temperature,
            "sql": sql,
            "reason": reason,
            "raw": raw[:2000],
            "finish": finish,
            "error": error,
            "telemetry": tele,
            "secs": round(time.time() - started, 2),
        }

    with ThreadPoolExecutor(max_workers=args.workers) as pool:
        futures = {
            pool.submit(generate, index, mode): (index, mode)
            for index, mode in pending
        }
        for future in as_completed(futures):
            row = future.result()
            with write_lock:
                with gen_path.open("a", encoding="utf-8") as handle:
                    handle.write(json.dumps(row, ensure_ascii=False) + "\n")
            cache[(int(row["index"]), str(row["mode"]))] = row
            print(
                row["index"],
                row["mode"],
                "sql" if row["sql"] else f"FAIL:{row['error'][:60]}",
                f"{row['secs']}s",
                flush=True,
            )

    result_path = args.out / "results.jsonl"
    temp_path = args.out / "results.jsonl.tmp"

    def cluster_index(index: int) -> dict[str, Any]:
        q = questions[index]
        db_id = str(q["db_id"])
        db_file = args.db_root / db_id / f"{db_id}.sqlite"
        generated = [cache[(index, mode)] for mode in modes]
        return cluster_and_select(index, prior_rows[index], generated, db_file)

    with ThreadPoolExecutor(max_workers=args.workers) as pool, temp_path.open(
        "w", encoding="utf-8"
    ) as handle:
        for result in pool.map(cluster_index, wanted):
            handle.write(json.dumps(result, ensure_ascii=False) + "\n")
            print(
                result["index"],
                result["selected"],
                result["consensus"]["max_cluster_size"],
                "/",
                result["consensus"]["n_executable_unique"],
                flush=True,
            )
    temp_path.replace(result_path)
    print(f"wrote {result_path} ({len(wanted)} rows)", flush=True)


if __name__ == "__main__":
    main()
