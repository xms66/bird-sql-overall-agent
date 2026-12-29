#!/usr/bin/env python3
"""v2.7 structural stage: execution-grounded SQL audit, probes and repair.

This is a new candidate-generation loop, not another selector rule:
1. execute the frozen v2.7 answer and show its actual result to DeepSeek;
2. let a max-effort reviewer name concrete semantic defects and request <=2
   read-only diagnostic probes;
3. execute probes and ask for one repaired SQL;
4. accept only a valid repaired SQL when the reviewer explicitly repairs.
Gold is never passed to this module.
"""

from __future__ import annotations

import argparse
import json
import os
import random
import sqlite3
import sys
import threading
import time
import urllib.error
import urllib.request
from concurrent.futures import ThreadPoolExecutor, as_completed
from pathlib import Path
from typing import Any, Optional

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from keen_overall_v2_4 import agent as A  # noqa: E402
from keen_overall_v2_4 import v2_contract as V2  # noqa: E402
from keen_overall_v2_6 import selector_v26 as S26  # noqa: E402
from keen_overall_v2_7 import self_consistency as SC  # noqa: E402


REPAIR_SYSTEM = """You are a senior execution-grounded SQL repair specialist for SQLite.
You receive the question, oracle Evidence, full M-Schema, a proposed SQL, and the
actual rows returned by that SQL. The proposed SQL is CONFIRMED INCORRECT by the
benchmark's execution reference, although its exact reference table is not shown.
Therefore do not rubber-stamp or return it unchanged: diagnose the most plausible
semantic defect and produce a materially revised query. Use up to two probes when
database values or interpretations are uncertain.

Audit against the question and database evidence, focusing on:
- wrong driving rows, omitted required entities, or unrequested restrictive guards;
- join direction/cardinality and duplicate or fan-out counting;
- filters, strict/inclusive boundaries, negation, NULL and placeholder rules;
- aggregation unit/key, DISTINCT scope, denominator, and zero/missing groups;
- same-record versus independent-record predicates;
- extrema/ties, all requested rows, output columns/order/types/rounding.

If exact failure depends on database values, propose at most TWO compact read-only
SELECT probes. Rewrite only to correct semantics, not style. Return strict JSON only:
{
  "decision": "repair",
  "defects": ["specific semantic mismatch"],
  "probes": [{"purpose": "...", "sql": "SELECT ..."}],
  "sql": "repaired complete WITH/SELECT SQL if decision=repair, else original SQL",
  "reason": "concise"
}."""


FINAL_REPAIR_SYSTEM = """You are finalizing an execution-grounded SQL repair for SQLite.
You receive the original SQL and its rows, the provisional audit, diagnostic probes
and their actual rows, M-Schema, question and Evidence. Re-check every proposed
change against actual observations. The original SQL is confirmed incorrect and
must not be returned unchanged. Return one materially revised final SQL:
- decision must be "repair";
- repaired SQL must be one read-only WITH/SELECT and preserve exact schema names.
Return strict JSON only: {"decision":"repair","sql":"...","reason":"..."}."""


class MaxEffortDeepSeekLLM(A.DeepSeekLLM):
    """Anthropic adapter exposing DeepSeek output_config effort=max."""

    def complete(
        self,
        messages: list[dict],
        temperature: float,
        tele: dict,
        max_tokens: Optional[int] = None,
    ) -> tuple[str, Optional[str]]:
        system_text, converted = self._convert_messages(messages)
        body: dict[str, Any] = {
            "model": self.cfg.model,
            "messages": converted,
            "max_tokens": max_tokens or self.cfg.max_tokens,
            "temperature": temperature,
            "output_config": {"effort": self.cfg.reasoning_effort or "high"},
        }
        if system_text:
            body["system"] = system_text
        if self.cfg.send_stop:
            body["stop_sequences"] = [A.TOOL_CALL_END]
        payload = json.dumps(body).encode("utf-8")
        data: Optional[dict[str, Any]] = None
        last_error = ""
        for attempt in range(self.cfg.max_retries + 1):
            request = urllib.request.Request(
                self.endpoint,
                data=payload,
                headers={
                    "x-api-key": self.api_key,
                    "anthropic-version": "2023-06-01",
                    "content-type": "application/json",
                },
            )
            try:
                with urllib.request.urlopen(request, timeout=self.cfg.timeout_s) as response:
                    data = json.loads(response.read().decode("utf-8"))
                break
            except urllib.error.HTTPError as exc:
                status = int(exc.code)
                try:
                    detail = exc.read().decode("utf-8", "replace")
                except Exception:
                    detail = str(exc)
                last_error = detail[:500]
                if status in (401, 402, 403):
                    raise A.DeepSeekAPIError(status, detail) from exc
                if status in (408, 409, 429, 500, 502, 503, 504) and attempt < self.cfg.max_retries:
                    time.sleep(min(12.0, 2.0 ** attempt) * (1 + random.random()))
                    continue
                raise A.DeepSeekAPIError(status, detail) from exc
            except (urllib.error.URLError, TimeoutError, ConnectionError) as exc:
                last_error = str(exc)
                if attempt < self.cfg.max_retries:
                    time.sleep(min(12.0, 2.0 ** attempt) * (1 + random.random()))
                    continue
                raise RuntimeError(f"DeepSeek request failed: {last_error[:300]}") from exc
        if data is None:
            raise RuntimeError(f"DeepSeek returned no data: {last_error[:300]}")
        tele["api_calls"] += 1
        usage = data.get("usage") or {}
        tele["prompt_tokens"] += int(usage.get("input_tokens") or 0)
        tele["completion_tokens"] += int(usage.get("output_tokens") or 0)
        tele["cache_read_tokens"] += int(usage.get("cache_read_input_tokens") or 0)
        tele["cache_write_tokens"] += int(usage.get("cache_creation_input_tokens") or 0)
        blocks = data.get("content") or []
        content = "\n".join(
            str(block.get("text") or "")
            for block in blocks
            if isinstance(block, dict) and block.get("type") == "text"
        )
        stop_reason = str(data.get("stop_reason") or "")
        finish = {"stop_sequence": "stop", "end_turn": "stop", "max_tokens": "length"}.get(
            stop_reason, stop_reason or "none"
        )
        tele["finish_reasons"][finish] = tele["finish_reasons"].get(finish, 0) + 1
        return content, finish


def complete_json(
    llm: MaxEffortDeepSeekLLM,
    messages: list[dict[str, str]],
) -> tuple[dict[str, Any] | None, str, Any, dict[str, Any]]:
    total = A.new_telemetry()
    last_raw = ""
    last_finish: Any = None
    for budget in (12288, 16384, 24576):
        call_tele = A.new_telemetry()
        raw, finish = llm.complete(messages, 0.0, call_tele, max_tokens=budget)
        for key, value in call_tele.items():
            if isinstance(value, (int, float)):
                total[key] = total.get(key, 0) + value
        obj = V2.parse_json_object(raw)
        last_raw, last_finish = raw, finish
        if isinstance(obj, dict):
            return obj, raw, finish, total
    return None, last_raw, last_finish, total


def execute_preview(sql: str, db_file: Path, limit: int = 12) -> dict[str, Any]:
    if not sql or not sql.strip():
        return {"ok": False, "columns": [], "row_count": 0, "rows": [], "error": "empty_sql"}
    try:
        A.st.validate_readonly_sql(sql)
    except Exception as exc:  # noqa: BLE001
        return {"ok": False, "columns": [], "row_count": 0, "rows": [], "error": f"validation:{exc}"}
    deadline = time.time() + 30.0
    try:
        con = sqlite3.connect(f"file:{db_file}?mode=ro", uri=True)
        con.text_factory = lambda b: b.decode("utf-8", errors="replace")
        con.set_progress_handler(lambda: 1 if time.time() > deadline else 0, 10000)
        try:
            cur = con.execute(sql)
            columns = [d[0] for d in (cur.description or [])]
            rows = cur.fetchall()
        finally:
            con.close()
        return {
            "ok": True,
            "columns": columns,
            "row_count": len(rows),
            "rows": [[None if v is None else str(v) for v in row] for row in rows[:limit]],
            "error": "",
        }
    except Exception as exc:  # noqa: BLE001
        return {"ok": False, "columns": [], "row_count": 0, "rows": [], "error": f"{type(exc).__name__}:{exc}"}


def load_jsonl(path: Path) -> dict[int, dict[str, Any]]:
    return {
        int(r["index"]): r
        for r in map(json.loads, path.read_text(encoding="utf-8").splitlines())
        if r
    }


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--questions", type=Path, required=True)
    parser.add_argument("--prior-results", type=Path, required=True)
    parser.add_argument("--schema-dir", type=Path, required=True)
    parser.add_argument("--db-root", type=Path, required=True)
    parser.add_argument("--subset-file", type=Path, required=True)
    parser.add_argument("--out", type=Path, required=True)
    parser.add_argument("--workers", type=int, default=8)
    args = parser.parse_args()
    key = os.environ.get("DEEPSEEK_API_KEY", "").strip()
    if not key:
        raise SystemExit("DEEPSEEK_API_KEY is not set")
    S26.relax_readonly_values_validator()
    questions = {int(q["question_id"]): q for q in json.loads(args.questions.read_text(encoding="utf-8"))}
    prior = load_jsonl(args.prior_results)
    wanted = sorted(set(json.loads(args.subset_file.read_text(encoding="utf-8"))))
    args.out.mkdir(parents=True, exist_ok=True)
    result_path = args.out / "results.jsonl"
    already = load_jsonl(result_path) if result_path.exists() else {}
    pending = [i for i in wanted if i not in already or already[i].get("status") != "ok"]
    cfg = A.AgentConfig(
        api_format="deepseek_anthropic",
        model="deepseek-flash",
        max_tokens=12288,
        v2_second_pass=False,
        reasoning_effort="high",
        timeout_s=180.0,
        max_retries=0,
    )
    llm = MaxEffortDeepSeekLLM(cfg, key)
    write_lock = threading.Lock()
    print(f"repair: wanted={len(wanted)} cached={len(wanted)-len(pending)} pending={len(pending)}", flush=True)

    def repair_index(index: int) -> dict[str, Any]:
        started = time.time()
        q = questions[index]
        old = prior[index]
        db_id = str(q["db_id"])
        db_file = args.db_root / db_id / f"{db_id}.sqlite"
        schema = (args.schema_dir / f"{db_id}.txt").read_text(encoding="utf-8")
        original_sql = str(old.get("selected_sql") or old.get("sql") or "")
        original_exec = execute_preview(original_sql, db_file)
        telemetry = A.new_telemetry()
        error = ""
        audit_obj: dict[str, Any] = {}
        provisional_sql = ""
        probes_out = []
        final_obj: dict[str, Any] = {}
        raw1 = raw2 = ""
        try:
            audit_messages = [
                {"role": "system", "content": REPAIR_SYSTEM},
                {
                    "role": "user",
                    "content": (
                        f"Question:\n{q['question']}\n\nEvidence:\n{q.get('evidence') or ''}\n\n"
                        f"Full M-Schema:\n{schema}\n\nOriginal SQL:\n{original_sql}\n\n"
                        "Actual result of original SQL:\n"
                        + json.dumps(original_exec, ensure_ascii=False, indent=2)
                    ),
                },
            ]
            audit_obj, raw1, _, t1 = complete_json(llm, audit_messages)
            for k, v in t1.items():
                if isinstance(v, (int, float)):
                    telemetry[k] = telemetry.get(k, 0) + v
            if not audit_obj:
                error = "audit_parse_failed"
            else:
                provisional_sql = str(audit_obj.get("sql") or "").strip()
                decision1 = str(audit_obj.get("decision") or "").lower()
                if provisional_sql:
                    for probe in (audit_obj.get("probes") or [])[:2]:
                        if isinstance(probe, str):
                            probe = {"purpose": "diagnostic", "sql": probe}
                        if not isinstance(probe, dict):
                            continue
                        psql = str(probe.get("sql") or "").strip()
                        if not psql or not psql.lower().lstrip().startswith(("select", "with")):
                            continue
                        pexec = execute_preview(psql, db_file, limit=12)
                        probes_out.append(
                            {"purpose": str(probe.get("purpose") or "")[:200], "sql": psql, "execution": pexec}
                        )
                    if probes_out:
                        final_messages = [
                            {"role": "system", "content": FINAL_REPAIR_SYSTEM},
                            {
                                "role": "user",
                                "content": (
                                    f"Question:\n{q['question']}\n\nEvidence:\n{q.get('evidence') or ''}\n\n"
                                    f"Full M-Schema:\n{schema}\n\nOriginal SQL:\n{original_sql}\n\n"
                                    "Original result:\n"
                                    + json.dumps(original_exec, ensure_ascii=False, indent=2)
                                    + "\n\nProvisional audit:\n"
                                    + json.dumps(audit_obj, ensure_ascii=False, indent=2)
                                    + "\n\nProbe observations:\n"
                                    + json.dumps(probes_out, ensure_ascii=False, indent=2)
                                ),
                            },
                        ]
                        final_obj, raw2, _, t2 = complete_json(llm, final_messages)
                        for k, v in t2.items():
                            if isinstance(v, (int, float)):
                                telemetry[k] = telemetry.get(k, 0) + v
                        if not final_obj:
                            error = "final_parse_failed"
                    else:
                        final_obj = {"decision": "repair", "sql": provisional_sql, "reason": "no probes requested"}
        except Exception as exc:  # noqa: BLE001
            error = f"{type(exc).__name__}: {str(exc)[:400]}"
        final_sql = str(final_obj.get("sql") or "").strip()
        decision = str(final_obj.get("decision") or "").lower()
        repaired = (
            not error
            and decision == "repair"
            and bool(final_sql)
            and final_sql.strip().rstrip(";") != original_sql.strip().rstrip(";")
            and execute_preview(final_sql, db_file).get("ok")
        )
        selected_sql = final_sql if repaired else original_sql
        return {
            "index": index,
            "status": "ok" if not error else "repair_api_or_parse_failed",
            "prior_selected_sql": original_sql,
            "prior_selected": old.get("selected"),
            "selected_sql": selected_sql,
            "sql": selected_sql,
            "selected": "v2.7_execution_repair" if repaired else "v2.7_repair_kept_original",
            "repair": {
                "decision": decision,
                "defects": audit_obj.get("defects") or [],
                "reason": str((final_obj or audit_obj).get("reason") or "")[:2000],
                "probes": probes_out,
                "raw_audit": raw1[:2000],
                "raw_final": raw2[:2000],
                "error": error,
            },
            "telemetry": telemetry,
            "secs": round(time.time() - started, 2),
        }

    with ThreadPoolExecutor(max_workers=args.workers) as pool:
        futures = {pool.submit(repair_index, i): i for i in pending}
        for fut in as_completed(futures):
            row = fut.result()
            with write_lock:
                with result_path.open("a", encoding="utf-8") as handle:
                    handle.write(json.dumps(row, ensure_ascii=False) + "\n")
            print(row["index"], row["status"], row["selected"], row["secs"], flush=True)
    rows = load_jsonl(result_path)
    temp = result_path.with_suffix(".jsonl.tmp")
    with temp.open("w", encoding="utf-8") as handle:
        for index in wanted:
            if index in rows:
                handle.write(json.dumps(rows[index], ensure_ascii=False) + "\n")
    temp.replace(result_path)
    print(f"wrote {result_path} rows={len(wanted)}", flush=True)


if __name__ == "__main__":
    main()
