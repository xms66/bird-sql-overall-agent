#!/usr/bin/env python3
"""Agentar-Scale-SQL-style demo with three model roles.

Faithful orchestration adapted to available APIs and scaled candidate budget:

1. Task Understanding (DeepSeek):
   extract database literals + question skeleton; retrieve similar masked BIRD
   train examples and matched database cell values.
2. Dual SQL generators:
   - ICL Generator (GPT-6.1 Sol + Gemini 4 Neon): LightSchema Markdown, retrieved
     examples/cells, direct / CoT / decomposition prompts, varied temperatures.
   - Reasoning Generator (DeepSeek high reasoning): DDL schema, matched cells,
     evidence and step-by-step reasoning prompt.
3. Iterative refinement:
   - Gemini SQL Fixer for syntax errors / empty results (up to2 retries).
   - Gemini SQL Reviser: one randomly selected representative per execution-result
     group, up to a configured group cap.
4. SQL Selection:
   group candidates by execution result set; pairwise round-robin tournament
   with GPT-6.1 Sol as reasoning selector (stand-in for unreleased RL selector).

The paper default is 9 ICL + 8 reasoning =17 candidates. This demo defaults to a
smaller 6+4 setup to control paid API latency/cost; all stages remain enabled.
No gold SQL/results are read during generation.
"""

from __future__ import annotations

import argparse
import json
import os
import random
import re
import sys
import threading
import time
import urllib.error
import urllib.request
from collections import Counter, defaultdict
from concurrent.futures import ThreadPoolExecutor, as_completed
from pathlib import Path
from typing import Any

import sqlglot

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from keen_overall_v2_4 import agent as A  # noqa: E402
from keen_overall_v2_4 import v2_contract as V2  # noqa: E402
from keen_overall_v2_7 import askdata_minimal_agent as AD  # noqa: E402
from keen_overall_v2_7 import candidate_forge as CF  # noqa: E402
from keen_overall_v2_7 import execution_repair as ER  # noqa: E402
from keen_overall_v2_7.answer_first_v271 import execute_full  # noqa: E402


GPT_MODEL = "openai/gpt-6.1-sol"
GEMINI_MODEL = "google/gemini-4-neon"


TASK_UNDERSTANDING_SYSTEM = """# Task Description
You are a text-to-SQL expert analyzing a question. Given Database Schema,
Question and Evidence:
1. Identify database literals appearing in the Question or Evidence: concrete
   stored values used to filter rows (e.g. country, entity, date, code).
2. Generate a question skeleton: replace database literals with their column
   category/placeholder and replace detailed column/entity names with <COLUMN>,
   preserving aggregate/operation words such as average,total,difference,count.
Return strict JSON only:
{"database_literals":["..."],"question_skeleton":"..."}"""


DB_ADMIN_RULES = """1. SELECT only columns/values asked for; avoid unnecessary columns.
2. Perform JOINs before using MAX/MIN.
3. Use GROUP BY before ORDER BY when distinct grouping is required.
4. If a column may contain NULL, use JOIN or WHERE col IS NOT NULL when appropriate;
   ascending ORDER BY / MIN on nullable fields may need a NOT NULL guard.
5. FROM/JOIN only tables essential to answer the question.
6. Strictly follow every explicit Evidence definition.
7. Address every condition in the question.
8. Use SELECT DISTINCT when the requested unit is unique entities/values; use
   schema statistics to judge whether it is needed.
9. Carefully choose among similar columns in different tables from descriptions.
10. Do not concatenate separately requested fields in SELECT.
11. Prefer ordinary JOINs over unnecessary nested SELECTs.
12. Use SQLite-compatible functions only.
13. Use STRFTIME for date extraction.
14. Respect requested formatting/precision; *100 for percent where appropriate."""


ICL_DIRECT_SYSTEM = f"""You are an experienced SQLite SQL expert. Formulate one precise
SQL query answering the user's question using the database schema, retrieved
examples and matched database cell values. Evidence is authoritative.
Database Admin Instructions:
{DB_ADMIN_RULES}
Return strict JSON only: {{"sql":"complete SQLite SELECT/WITH SQL","reason":"short"}}."""


ICL_COT_SYSTEM = f"""You are an experienced database expert writing SQLite SQL.
Analyze the question and Evidence, map entities/operations to the schema, and
decompose the problem. If subqueries are needed, first identify each subquery
then the outer query, and finally provide one complete executable SQL query.
Use LightSchema + retrieved examples + matched database cell values.
Database Admin Instructions:
{DB_ADMIN_RULES}
Return strict JSON only: {{"analysis":"concise decomposition","sql":"complete SQLite SELECT/WITH SQL","reason":"short"}}."""


ICL_DECOMP_SYSTEM = f"""You are a database expert solving SQLite SQL by decomposition.
List the required intermediate facts/aggregations in order, determine their
joins/filters/grouping from the LightSchema/Evidence, then compose the final SQL.
Prefer readable CTEs/subqueries when needed.
Database Admin Instructions:
{DB_ADMIN_RULES}
Return strict JSON only: {{"steps":["..."],"sql":"complete SQLite SELECT/WITH SQL","reason":"short"}}."""


REASONING_SYSTEM = f"""You are a data science expert with a SQLite DDL schema.
Deeply understand tables, types, keys, descriptions and matched cell values.
Reason through the question/Evidence step by step, then generate a valid SQLite
query returning exactly what is asked, no extra columns/rows.
Database Admin Instructions:
{DB_ADMIN_RULES}
Return strict JSON only: {{"analysis":"concise reasoning","sql":"complete SQLite SELECT/WITH SQL","reason":"short"}}."""


SQL_FIXER_SYSTEM = """You are a SQLite query fixer. A candidate failed syntax/execution
or returned an empty result. Given schema, Question, Evidence, original SQL and
actual execution outcome, correct syntax/column/value/join errors while preserving
the question's target. Return strict JSON only:
{"sql":"corrected complete SQLite SQL","reason":"what was fixed"}."""


SQL_REVISER_SYSTEM = """You are a SQL semantic revisor. Given Question, Evidence,
schema, matched cell values, a candidate SQL and its actual result, independently
check joins, filters, row grain, DISTINCT, aggregation denominator, temporal logic
and output columns. If a concrete semantic defect exists, return a materially
revised SQL; otherwise return the original SQL unchanged.
Return strict JSON only: {"sql":"complete SQLite SQL","reason":"semantic review"}."""


SELECTOR_SYSTEM = """You are a reasoning SQL selection judge for SQLite.
Compare two candidate SQL queries and their actual execution results against the
Question, Evidence, matched contents and LightSchema. Judge semantic correctness,
completeness, requested output scope/cardinality, filters/joins/grain/aggregation,
and plausibility of the returned values. Do not prefer a query just because it has
more columns or prettier formatting. Return strict JSON only:
{"winner":1,"reason":"concise comparison of candidate 1 vs 2"}"""


ICL_STYLES = [
    ("direct", ICL_DIRECT_SYSTEM, 0.5),
    ("cot", ICL_COT_SYSTEM, 0.5),
    ("decomposition", ICL_DECOMP_SYSTEM, 0.8),
    ("cot", ICL_COT_SYSTEM, 1.0),
    ("direct", ICL_DIRECT_SYSTEM, 1.0),
    ("decomposition", ICL_DECOMP_SYSTEM, 1.2),
    ("cot", ICL_COT_SYSTEM, 1.2),
    ("direct", ICL_DIRECT_SYSTEM, 1.4),
    ("decomposition", ICL_DECOMP_SYSTEM, 1.0),
]


class OpenRouterClient:
    def __init__(self, key: str, usage_lock: threading.Lock):
        self.key = key
        self.usage_lock = usage_lock
        self.endpoint = "https://openrouter.ai/api/v1/chat/completions"

    def complete(
        self,
        model: str,
        messages: list[dict[str, str]],
        temperature: float = 0.5,
        max_tokens: int = 4096,
    ) -> tuple[str, dict[str, Any]]:
        body = {
            "model": model,
            "messages": messages,
            "temperature": temperature,
            "max_tokens": max_tokens,
        }
        payload = json.dumps(body).encode("utf-8")
        last_error = ""
        data: dict[str, Any] | None = None
        for attempt in range(4):
            request = urllib.request.Request(
                self.endpoint,
                data=payload,
                headers={
                    "Authorization": f"Bearer {self.key}",
                    "Content-Type": "application/json",
                    "User-Agent": "codex-agentar-demo",
                },
            )
            try:
                with urllib.request.urlopen(request, timeout=180) as response:
                    data = json.loads(response.read().decode("utf-8"))
                break
            except urllib.error.HTTPError as exc:
                status = int(exc.code)
                try:
                    detail = exc.read().decode("utf-8", "replace")
                except Exception:
                    detail = str(exc)
                last_error = f"HTTP {status}: {detail[:500]}"
                if status in {408, 409, 429, 500, 502, 503, 504} and attempt < 3:
                    time.sleep(min(16.0, 2.0 ** attempt) * (1 + random.random()))
                    continue
                raise RuntimeError(last_error) from exc
            except (urllib.error.URLError, TimeoutError, ConnectionError, OSError) as exc:
                last_error = f"{type(exc).__name__}: {str(exc)[:300]}"
                if attempt < 3:
                    time.sleep(min(16.0, 2.0 ** attempt) * (1 + random.random()))
                    continue
                raise RuntimeError(last_error) from exc
        if data is None:
            raise RuntimeError(last_error or "OpenRouter returned no data")
        if data.get("error"):
            raise RuntimeError("OpenRouter error: " + json.dumps(data["error"], ensure_ascii=False)[:600])
        message = data["choices"][0]["message"]
        content = message.get("content")
        if isinstance(content, list):
            content = "\n".join(str(b.get("text") or b.get("content") or "") for b in content if isinstance(b, dict))
        content = str(content or message.get("reasoning") or "")
        usage = data.get("usage") or {}
        usage = {
            "prompt_tokens": int(usage.get("prompt_tokens") or 0),
            "completion_tokens": int(usage.get("completion_tokens") or 0),
            "cost_usd": float(usage.get("cost") or 0.0),
            "reasoning_tokens": int((usage.get("completion_tokens_details") or {}).get("reasoning_tokens") or 0),
            "finish_reason": data["choices"][0].get("finish_reason") or "",
        }
        return content, usage


def extract_sql(text: str) -> str:
    raw = (text or "").strip()
    # If model returned our requested JSON, extract sql field first.
    obj = V2.parse_json_object(raw)
    if isinstance(obj, dict) and obj.get("sql"):
        return str(obj["sql"]).strip()
    blocks = re.findall(r"```(?:sql|sqlite)?\s*(.*?)```", raw, flags=re.I | re.S)
    for block in reversed(blocks):
        b = block.strip()
        if re.search(r"\b(select|with)\b", b, re.I):
            return b
    m = re.search(r"(?is)\b(with|select)\b.*", raw)
    if m:
        sql = m.group(0).strip()
        # Drop trailing natural-language sentences after a complete semicolon.
        if ";" in sql:
            sql = sql.split(";", 1)[0] + ";"
        return sql
    return raw


def parse_json_or_sql(text: str) -> tuple[str, dict[str, Any], str]:
    obj = V2.parse_json_object(text)
    if isinstance(obj, dict):
        sql = str(obj.get("sql") or obj.get("query") or "").strip()
        if not sql:
            sql = extract_sql(text)
        return sql, obj, text
    return extract_sql(text), {}, text


def parse_fks(schema_text: str) -> dict[str, list[str]]:
    fks: dict[str, list[str]] = defaultdict(list)
    in_fk = False
    for line in (schema_text or "").splitlines():
        if line.startswith("[Foreign Keys]"):
            in_fk = True
            continue
        if not in_fk:
            continue
        if line.startswith("  ["):
            continue
        m = re.match(r"^\s*([^\s.]+)\.(.+?)\s*=\s*([^\s.]+)\.(.+?)\s*$", line)
        if m:
            t1, c1, t2, c2 = m.groups()
            rel = f"{t1}.{c1} = {t2}.{c2}"
            fks[t1].append(rel)
            fks[t2].append(rel)
    return fks


def clean_md(s: str) -> str:
    return re.sub(r"\s+", " ", str(s or "")).replace("|", "\\|").strip()


def build_light_schema(catalog: dict[str, Any], fks: dict[str, list[str]], fields: list[dict[str, Any]] | None = None) -> str:
    chosen = fields if fields is not None else catalog["fields"]
    by_table: dict[str, list[dict[str, Any]]] = defaultdict(list)
    for f in chosen:
        by_table[f["table"]].append(f)
    out: list[str] = []
    for table, tf in by_table.items():
        out.append(f"## Table: {table}")
        out.append("### Column information")
        out.append("| column_name | column_type | column_description | value_examples |")
        out.append("|---|---|---|---|")
        for f in tf:
            vals = list(sorted(f["values"]))[:4]
            desc = clean_md(f.get("description") or f["name"])[:260]
            out.append(f"| {clean_md(f['name'])} | {f['type'].lower()} | {desc} | {clean_md(str(vals))} |")
        pks = [f["name"] for f in tf if f.get("pk")]
        if pks:
            out.append("### Primary keys")
            out.append(str(pks))
        rels = fks.get(table) or []
        if rels:
            out.append("### Foreign keys")
            out.append(str(rels[:10]))
        out.append("")
    return "\n".join(out)


def build_ddl(catalog: dict[str, Any], fks: dict[str, list[str]]) -> str:
    out: list[str] = []
    for table, fs in catalog["by_table"].items():
        lines = []
        for f in fs:
            examples = list(sorted(f["values"]))[:3]
            comment = clean_md(f.get("description") or f["name"])[:140]
            if examples:
                comment += f"; examples: {examples}"
            lines.append(f'  "{f["name"]}" {f["type"]} -- {comment}')
        pks = [f'"{f["name"]}"' for f in fs if f.get("pk")]
        if pks:
            lines.append("  PRIMARY KEY (" + ", ".join(pks) + ")")
        # Keep FK constraints simple/unambiguous.
        for rel in (fks.get(table) or [])[:8]:
            m = re.match(r"^([^.]+)\.(.+?) = ([^.]+)\.(.+)$", rel)
            if m:
                t1, c1, t2, c2 = m.groups()
                if t1 == table:
                    lines.append(f'  FOREIGN KEY ("{c1}") REFERENCES "{t2}" ("{c2}")')
        out.append(f'CREATE TABLE "{table}" (\n' + ",\n".join(lines) + "\n);")
    return "\n\n".join(out)


def task_understanding(
    llm: A.DeepSeekLLM,
    telemetry: dict[str, Any],
    question: str,
    evidence: str,
    light_schema: str,
) -> tuple[dict[str, Any], float, str]:
    messages = [
        {"role": "system", "content": TASK_UNDERSTANDING_SYSTEM},
        {
            "role": "user",
            "content": f"# Database Schema\n{light_schema}\n# Question\n{question}\n# Evidence\n{evidence}\n[no prose][output JSON only]",
        },
    ]
    t0 = time.time()
    raw, finish = llm.complete(messages, 0.2, telemetry, max_tokens=2048)
    elapsed = time.time() - t0
    obj = V2.parse_json_object(raw)
    if not isinstance(obj, dict):
        obj = {"database_literals": [], "question_skeleton": AD.mask_question_for_retrieval(question)}
    obj.setdefault("database_literals", [])
    obj.setdefault("question_skeleton", AD.mask_question_for_retrieval(question))
    return obj, elapsed, raw


def matched_cells(catalog: dict[str, Any], literals: list[str], question: str, evidence: str, max_cells: int = 16) -> list[dict[str, Any]]:
    texts = [str(x).strip() for x in literals if str(x).strip()]
    ql = (question + " " + evidence).lower()
    hits: list[dict[str, Any]] = []
    seen: set[tuple[str, str]] = set()
    for f in catalog["fields"]:
        matched = []
        for v in f["values"]:
            lv = v.lower()
            if len(lv) < 2:
                continue
            if any(lv == t.lower() or (len(lv) >= 3 and (lv in ql or t.lower() in lv)) for t in texts) or (len(lv) >= 4 and lv in ql):
                matched.append(v)
        if matched:
            key = (f["id"], ",".join(sorted(matched)[:5]))
            if key not in seen:
                seen.add(key)
                hits.append({"field": f["id"], "matched_values": sorted(matched)[:6]})
        if len(hits) >= max_cells:
            break
    return hits


def format_examples(examples: list[tuple[str, str]]) -> str:
    if not examples:
        return "(none)"
    return "\n\n".join(f"Example {i+1}\nQuestion: {q}\nSQL:\n{sql}" for i, (q, sql) in enumerate(examples))


def format_matched_cells(cells: list[dict[str, Any]]) -> str:
    if not cells:
        return "(none)"
    return "\n".join(f"- {c['field']}: {c['matched_values']}" for c in cells)


def validate_sql(sql: str, db_file: Path, db_id: str) -> tuple[bool, str, dict[str, Any], dict[str, Any] | None]:
    try:
        ast = sqlglot.parse_one(sql, read="sqlite")
    except Exception as exc:  # noqa: BLE001
        return False, "sqlglot_parse_error: " + str(exc)[:300], {}, None
    execution = execute_full(sql, db_file, db_id, max_rows=5000, max_output_chars=10_000_000)
    if not execution.get("ok"):
        return False, "execution_error: " + str(execution.get("error") or "")[:500], execution, ast
    return True, "", execution, ast


def result_signature(execution: dict[str, Any]) -> str:
    if not execution.get("ok"):
        return "ERROR"
    rows = execution.get("rows") or []
    vals = sorted({json.dumps(list(r), ensure_ascii=False, sort_keys=True) for r in rows})
    return "\n".join(vals)


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--questions", type=Path, required=True)
    parser.add_argument("--prior-results", type=Path, required=True)
    parser.add_argument("--schema-dir", type=Path, required=True)
    parser.add_argument("--db-root", type=Path, required=True)
    parser.add_argument("--subset-file", type=Path, required=True)
    parser.add_argument("--train-questions", type=Path, default=Path("/data/keenSQL/dataset/all_dataset/train.json"))
    parser.add_argument("--openrouter-key-file", type=Path, default=Path("/home/ubuntu/.config/keenSQL/openrouter.key"))
    parser.add_argument("--out", type=Path, required=True)
    parser.add_argument("--workers", type=int, default=4)
    parser.add_argument("--icl-candidates", type=int, default=6)
    parser.add_argument("--reasoning-candidates", type=int, default=4)
    parser.add_argument("--fewshot-k", type=int, default=4)
    parser.add_argument("--max-refinement-groups", type=int, default=4)
    parser.add_argument("--max-fixer-retries", type=int, default=2)
    parser.add_argument("--max-tournament-groups", type=int, default=4)
    parser.add_argument("--selector-model", choices=["gpt", "gemini"], default="gpt")
    args = parser.parse_args()
    ds_key = os.environ.get("DEEPSEEK_API_KEY", "").strip()
    if not ds_key:
        raise SystemExit("DEEPSEEK_API_KEY is not set")
    if not args.openrouter_key_file.exists():
        raise SystemExit(f"OpenRouter key file missing: {args.openrouter_key_file}")
    or_key = args.openrouter_key_file.read_text(encoding="utf-8").strip()
    if not or_key:
        raise SystemExit("OpenRouter key is empty")
    questions = {int(q["question_id"]): q for q in json.loads(args.questions.read_text(encoding="utf-8"))}
    prior = CF.load_jsonl(args.prior_results)
    wanted = sorted(set(json.loads(args.subset_file.read_text(encoding="utf-8"))))
    args.out.mkdir(parents=True, exist_ok=True)
    result_path = args.out / "results.jsonl"
    existing = CF.load_jsonl(result_path)
    pending = [i for i in wanted if existing.get(i, {}).get("status") != "ok"]
    usage_lock = threading.Lock()
    or_client = OpenRouterClient(or_key, usage_lock)
    ds_task_cfg = A.AgentConfig(api_format="deepseek_anthropic", model="deepseek-flash", max_tokens=2048, v2_second_pass=False, timeout_s=240.0, max_retries=1)
    ds_task_llm = A.DeepSeekLLM(ds_task_cfg, ds_key)
    ds_reason_cfg = A.AgentConfig(api_format="deepseek_anthropic", model="deepseek-flash", max_tokens=4096, v2_second_pass=False, reasoning_effort="high", timeout_s=240.0, max_retries=1)
    ds_reason_llm = ER.MaxEffortDeepSeekLLM(ds_reason_cfg, ds_key)
    retriever = AD.TrainRetriever(json.loads(args.train_questions.read_text(encoding="utf-8")), args.fewshot_k)
    write_lock = threading.Lock()
    print(f"agentar_demo: wanted={len(wanted)} cached={len(wanted)-len(pending)} pending={len(pending)} icl={args.icl_candidates} reasoning={args.reasoning_candidates} fewshot={args.fewshot_k}", flush=True)

    def solve_index(index: int) -> dict[str, Any]:
        started = time.time()
        q = questions[index]
        old = prior[index]
        db_id = str(q["db_id"])
        db_file = args.db_root / db_id / f"{db_id}.sqlite"
        schema_text = (args.schema_dir / f"{db_id}.txt").read_text(encoding="utf-8")
        catalog = AD.parse_catalog(schema_text)
        fks = parse_fks(schema_text)
        light_schema = build_light_schema(catalog, fks)
        ddl_schema = build_ddl(catalog, fks)
        usage: dict[str, Any] = {
            "deepseek_task": {"calls": 0, "prompt_tokens": 0, "completion_tokens": 0},
            "deepseek_reasoning": {"calls": 0, "prompt_tokens": 0, "completion_tokens": 0},
            GPT_MODEL: {"calls": 0, "prompt_tokens": 0, "completion_tokens": 0, "reasoning_tokens": 0, "cost_usd": 0.0},
            GEMINI_MODEL: {"calls": 0, "prompt_tokens": 0, "completion_tokens": 0, "reasoning_tokens": 0, "cost_usd": 0.0},
        }
        call_log: list[dict[str, Any]] = []
        warnings: list[str] = []
        error = ""
        selected_sql = str(old.get("selected_sql") or old.get("sql") or "")
        selected_id = ""
        understanding: dict[str, Any] = {}
        examples: list[tuple[str, str]] = []
        cells: list[dict[str, Any]] = []
        candidates: list[dict[str, Any]] = []
        refined: list[dict[str, Any]] = []
        groups_summary: list[dict[str, Any]] = []
        tournament: dict[str, Any] = {}

        def record_ds(key: str, tele: dict[str, Any]) -> None:
            u = usage[key]
            u["calls"] += int(tele.get("api_calls") or 0)
            u["prompt_tokens"] += int(tele.get("prompt_tokens") or 0)
            u["completion_tokens"] += int(tele.get("completion_tokens") or 0)

        def record_or(model: str, u: dict[str, Any], seconds: float) -> None:
            with usage_lock:
                t = usage[model]
                t["calls"] += 1
                t["prompt_tokens"] += int(u.get("prompt_tokens") or 0)
                t["completion_tokens"] += int(u.get("completion_tokens") or 0)
                t["reasoning_tokens"] += int(u.get("reasoning_tokens") or 0)
                t["cost_usd"] += float(u.get("cost_usd") or 0.0)
                call_log.append({"model": model, "usage": u, "secs": round(seconds, 2)})

        def ds_complete(key: str, llm: Any, messages: list[dict[str, str]], temperature: float, max_tokens: int) -> tuple[str, float]:
            tele = A.new_telemetry()
            t0 = time.time()
            raw, finish = llm.complete(messages, temperature, tele, max_tokens=max_tokens)
            record_ds(key, tele)
            call_log.append({"model": key, "usage": {"prompt_tokens": tele.get("prompt_tokens", 0), "completion_tokens": tele.get("completion_tokens", 0)}, "finish": finish, "secs": round(time.time()-t0,2)})
            return raw, time.time() - t0

        def or_complete(model: str, messages: list[dict[str, str]], temp: float, max_tokens: int) -> str:
            t0 = time.time()
            raw, u = or_client.complete(model, messages, temp, max_tokens)
            record_or(model, u, time.time() - t0)
            return raw

        try:
            # 1) Task Understanding
            ds_task_tele = A.new_telemetry()
            t0 = time.time()
            raw_under, finish_under = ds_task_llm.complete(
                [
                    {"role": "system", "content": TASK_UNDERSTANDING_SYSTEM},
                    {"role": "user", "content": f"# Database Schema\n{light_schema}\n# Question\n{q['question']}\n# Evidence\n{q.get('evidence') or ''}\n[no prose][output JSON only]"},
                ],
                0.2,
                ds_task_tele,
                max_tokens=2048,
            )
            record_ds("deepseek_task", ds_task_tele)
            call_log.append({"model": "deepseek_task", "usage": {"prompt_tokens": ds_task_tele.get("prompt_tokens",0), "completion_tokens": ds_task_tele.get("completion_tokens",0)}, "finish": finish_under, "secs": round(time.time()-t0,2)})
            under_obj = V2.parse_json_object(raw_under)
            if isinstance(under_obj, dict):
                understanding = {
                    "database_literals": under_obj.get("database_literals") or [],
                    "question_skeleton": str(under_obj.get("question_skeleton") or ""),
                    "raw": raw_under[:4000],
                }
            else:
                understanding = {"database_literals": [], "question_skeleton": AD.mask_question_for_retrieval(q["question"]), "raw": raw_under[:4000]}
                warnings.append("task_understanding_parse_failed")
            literals = [str(x) for x in understanding.get("database_literals") or []]
            cells = matched_cells(catalog, literals, q["question"], q.get("evidence") or "")
            retrieval_query = understanding.get("question_skeleton") or q["question"]
            examples = retriever.retrieve(retrieval_query)
            examples_text = format_examples(examples)
            cells_text = format_matched_cells(cells)

            # 2a) ICL generators (GPT-6.1 Sol + Gemini 4 Neon), LightSchema.
            icl_specs = []
            for i in range(args.icl_candidates):
                model = GPT_MODEL if i % 2 == 0 else GEMINI_MODEL
                style, system, base_temp = ICL_STYLES[i % len(ICL_STYLES)]
                icl_specs.append((i + 1, model, style, system, base_temp))

            def gen_icl(spec: tuple[int, str, str, str, float]) -> dict[str, Any]:
                ci, model, style, system, temp = spec
                rng = random.Random(index * 1009 + ci * 53 + 7)
                exs = list(examples)
                rng.shuffle(exs)
                ex_text = format_examples(exs)
                messages = [
                    {"role": "system", "content": system},
                    {
                        "role": "user",
                        "content": (
                            f"# Examples\n{ex_text}\n\n# Database Schema (LightSchema)\n{light_schema}\n\n"
                            f"# Matched contents (real database cells)\n{cells_text}\n\n"
                            f"# Question\n{q['question']}\n\n# Evidence\n{q.get('evidence') or ''}\n\n"
                            "Return strict JSON with sql and concise analysis/reason."
                        ),
                    },
                ]
                raw = or_complete(model, messages, temp, 4096)
                sql, obj, _ = parse_json_or_sql(raw)
                return {
                    "candidate_id": f"ICL{ci}",
                    "family": "icl",
                    "model": model,
                    "prompt_style": style,
                    "temperature": temp,
                    "sql": sql,
                    "raw": raw[:4000],
                }

            icl_results: list[dict[str, Any]] = []
            with ThreadPoolExecutor(max_workers=min(2, max(1, len(icl_specs)))) as pool:
                futs = [pool.submit(gen_icl, s) for s in icl_specs]
                for fut in as_completed(futs):
                    icl_results.append(fut.result())

            # 2b) Reasoning generator: DeepSeek high reasoning on DDL schema.
            reasoning_results: list[dict[str, Any]] = []
            for ri in range(args.reasoning_candidates):
                rng = random.Random(index * 2003 + ri * 131 + 19)
                temp = [0.2, 0.5, 0.8, 1.0][ri % 4]
                # Randomize order of matched cells slightly for diversity while keeping the DDL view.
                rcells = list(cells)
                rng.shuffle(rcells)
                messages = [
                    {"role": "system", "content": REASONING_SYSTEM},
                    {
                        "role": "user",
                        "content": (
                            f"# Database Schema (DDL)\n{ddl_schema}\n\n"
                            f"# Matched contents\n{format_matched_cells(rcells)}\n\n"
                            f"# Evidence\n{q.get('evidence') or ''}\n# Question\n{q['question']}\n\n"
                            "Think through the relational logic and return strict JSON with analysis/sql/reason."
                        ),
                    },
                ]
                raw, _ = ds_complete("deepseek_reasoning", ds_reason_llm, messages, temp, 4096)
                sql, obj, _ = parse_json_or_sql(raw)
                reasoning_results.append({
                    "candidate_id": f"REASON{ri+1}",
                    "family": "reasoning",
                    "model": "deepseek-flash-high",
                    "prompt_style": "ddl_step_by_step",
                    "temperature": temp,
                    "sql": sql,
                    "raw": raw[:4000],
                })

            candidates = sorted(icl_results, key=lambda x: x["candidate_id"]) + reasoning_results

            # Execute candidates; SQL Fixer for invalid/empty results.
            def exec_and_fix(c: dict[str, Any]) -> dict[str, Any]:
                sql = c.get("sql") or ""
                ok, err, ex, _ = validate_sql(sql, db_file, db_id)
                c["initial_execution"] = {"ok": ok, "error": err, "row_count": ex.get("row_count"), "columns": ex.get("columns")}
                fixes = []
                current_sql = sql
                current_ex = ex
                # SQL Fixer conditionally on syntax/execution error OR empty result.
                if (not ok) or (ex.get("row_count") == 0):
                    reasons = []
                    if not ok:
                        reasons.append(err)
                    if ex.get("row_count") == 0:
                        reasons.append("empty_result")
                    for fx in range(args.max_fixer_retries):
                        result_desc = json.dumps({
                            "ok": current_ex.get("ok"), "columns": current_ex.get("columns") or [],
                            "row_count": current_ex.get("row_count"), "error": current_ex.get("error") or "",
                            "sample_rows": (current_ex.get("rows") or [])[:10],
                        }, ensure_ascii=False)
                        messages = [
                            {"role": "system", "content": SQL_FIXER_SYSTEM},
                            {
                                "role": "user",
                                "content": (
                                    f"# Database Schema\n{light_schema}\n# Question\n{q['question']}\n"
                                    f"# Evidence\n{q.get('evidence') or ''}\n# Original SQL\n{current_sql}\n"
                                    f"# Execution Result\n{result_desc}\n# Issues\n" + "; ".join(reasons if fx == 0 else [err or "previous execution"])
                                ),
                            },
                        ]
                        raw = or_complete(GEMINI_MODEL, messages, 0.2, 2048)
                        new_sql, _, _ = parse_json_or_sql(raw)
                        nok, nerr, nex, _ = validate_sql(new_sql, db_file, db_id)
                        fixes.append({"attempt": fx + 1, "sql": new_sql, "ok": nok, "error": nerr, "row_count": nex.get("row_count")})
                        current_sql, current_ex, ok, err, ex = new_sql, nex, nok, nerr, nex
                        if ok and not (ex.get("row_count") == 0):
                            break
                c["sql"] = current_sql
                c["execution"] = ex
                c["execution_ok"] = ok
                c["execution_error"] = err
                c["fixer_attempts"] = fixes
                c["result_signature"] = result_signature(ex) if ok else "ERROR"
                return c

            with ThreadPoolExecutor(max_workers=min(2, max(1, len(candidates)))) as pool:
                candidates = list(pool.map(exec_and_fix, candidates))

            # 3) Semantic revisor: group valid queries by execution result,
            # randomly pick one representative per group, revise up to N groups.
            valid = [c for c in candidates if c.get("execution_ok")]
            by_sig: dict[str, list[dict[str, Any]]] = defaultdict(list)
            for c in valid:
                by_sig[c["result_signature"]].append(c)
            reps: list[dict[str, Any]] = []
            for sig, cs in sorted(by_sig.items(), key=lambda kv: (-len(kv[1]), kv[0])):
                rng = random.Random(index * 31 + len(sig) + len(cs))
                reps.append(rng.choice(cs))
            groups_summary = [{"signature": sig[:100], "size": len(cs), "members": [x["candidate_id"] for x in cs]} for sig, cs in sorted(by_sig.items(), key=lambda kv: (-len(kv[1]), kv[0]))]
            revision_targets = reps[: args.max_refinement_groups]
            revised_results: list[dict[str, Any]] = []

            def revise_one(rep: dict[str, Any]) -> dict[str, Any]:
                ex = rep.get("execution") or {}
                preview = {"columns": ex.get("columns") or [], "row_count": ex.get("row_count"), "sample_rows": (ex.get("rows") or [])[:15]}
                messages = [
                    {"role": "system", "content": SQL_REVISER_SYSTEM},
                    {
                        "role": "user",
                        "content": (
                            f"# Database Schema\n{light_schema}\n\n# Matched contents\n{cells_text}\n\n"
                            f"# Question\n{q['question']}\n# Evidence\n{q.get('evidence') or ''}\n\n"
                            f"# Original SQL\n{rep['sql']}\n# Execution Result\n{json.dumps(preview, ensure_ascii=False)}\n\n"
                            "Return original SQL unchanged unless a concrete semantic correction is justified."
                        ),
                    },
                ]
                raw = or_complete(GEMINI_MODEL, messages, 1.0, 2048)
                new_sql, _, _ = parse_json_or_sql(raw)
                ok, err, nex, _ = validate_sql(new_sql, db_file, db_id)
                return {
                    "candidate_id": f"REV_{rep['candidate_id']}",
                    "family": "revised",
                    "model": GEMINI_MODEL,
                    "source_candidate": rep["candidate_id"],
                    "sql": new_sql,
                    "raw": raw[:4000],
                    "execution": nex,
                    "execution_ok": ok,
                    "execution_error": err,
                    "result_signature": result_signature(nex) if ok else "ERROR",
                }

            if revision_targets:
                with ThreadPoolExecutor(max_workers=min(2, len(revision_targets))) as pool:
                    revised_results = list(pool.map(revise_one, revision_targets))
            refined = candidates + revised_results

            # 4) Group refined candidates by actual execution result set and run
            # pairwise round-robin tournament using a reasoning selector.
            valid_all = [c for c in refined if c.get("execution_ok")]
            if not valid_all:
                raise RuntimeError("no_executable_candidate_after_refinement")
            groups: dict[str, list[dict[str, Any]]] = defaultdict(list)
            for c in valid_all:
                groups[c["result_signature"]].append(c)
            group_items = sorted(groups.items(), key=lambda kv: (-len(kv[1]), kv[0]))
            # To keep paid judge calls bounded, tournament over top result groups.
            selected_groups = group_items[: args.max_tournament_groups]
            reps_t = []
            for gi, (sig, cs) in enumerate(selected_groups):
                rng = random.Random(index * 71 + gi * 13 + len(cs))
                rep = rng.choice(cs)
                reps_t.append({**rep, "group_index": gi, "group_size": len(cs)})
            # If more groups than cap, retain larger groups preferentially; cap is reported.
            groups_summary = [
                {"representative": x["candidate_id"], "group_size": x["group_size"], "members": [m["candidate_id"] for m in groups[x["result_signature"]]], "in_tournament": True}
                for x in reps_t
            ] + [
                {"representative": cs[0]["candidate_id"], "group_size": len(cs), "members": [m["candidate_id"] for m in cs], "in_tournament": False}
                for sig, cs in group_items[args.max_tournament_groups:]
            ]
            wins = {r["candidate_id"]: 0 for r in reps_t}
            comparisons = []
            pairs = [(i, j) for i in range(len(reps_t)) for j in range(i + 1, len(reps_t))]
            # Deterministic random pair order and side order.
            rng_pair = random.Random(index * 9973 + 2026)
            rng_pair.shuffle(pairs)
            selector_model = GPT_MODEL if args.selector_model == "gpt" else GEMINI_MODEL
            # Compact selector schema: all fields plus cell rows already in LightSchema; cap for prompt cost.
            # Paper uses LightSchema + matched contents; we keep full LightSchema.
            for i, j in pairs:
                a, b = reps_t[i], reps_t[j]
                swap = rng_pair.random() < 0.5
                c1, c2 = (b, a) if swap else (a, b)
                def cand_view(c: dict[str, Any]) -> dict[str, Any]:
                    ex = c.get("execution") or {}
                    return {
                        "sql": c["sql"],
                        "execution": {
                            "ok": True,
                            "columns": ex.get("columns") or [],
                            "row_count": ex.get("row_count"),
                            "truncated": bool(ex.get("truncated")),
                            "rows_preview": (ex.get("rows") or [])[:20],
                        },
                    }
                messages = [
                    {"role": "system", "content": SELECTOR_SYSTEM},
                    {
                        "role": "user",
                        "content": (
                            f"# Database Schema (LightSchema)\n{light_schema}\n\n"
                            f"# Matched contents\n{cells_text}\n\n# Evidence\n{q.get('evidence') or ''}\n"
                            f"# Question\n{q['question']}\n\n"
                            f"# Candidate 1\n{json.dumps(cand_view(c1), ensure_ascii=False)}\n\n"
                            f"# Candidate 2\n{json.dumps(cand_view(c2), ensure_ascii=False)}\n\n"
                            "Which candidate better answers the question? Return JSON winner=1 or2."
                        ),
                    },
                ]
                raw_sel = or_complete(selector_model, messages, 0.0, 1024)
                sel_obj = V2.parse_json_object(raw_sel)
                winner_label = None
                if isinstance(sel_obj, dict) and str(sel_obj.get("winner")) in {"1", "2"}:
                    winner_label = int(sel_obj["winner"])
                else:
                    m = re.search(r"\\boxed\s*\{\s*([12])\s*\}|winner\D*([12])", raw_sel, re.I)
                    if m:
                        winner_label = int(m.group(1) or m.group(2))
                if winner_label == 1:
                    winner = c1
                elif winner_label == 2:
                    winner = c2
                else:
                    warnings.append("selector_parse_failed_fallback_first")
                    winner = c1
                wins[winner["candidate_id"]] += 1
                comparisons.append({
                    "candidate1": c1["candidate_id"], "candidate2": c2["candidate_id"],
                    "winner": winner["candidate_id"], "raw": raw_sel[:1200],
                })
            if reps_t:
                chosen = max(reps_t, key=lambda r: (wins[r["candidate_id"]], r["group_size"], -r["group_index"]))
                selected_sql = chosen["sql"]
                selected_id = chosen["candidate_id"]
                tournament = {"scores": wins, "group_count": len(group_items), "included_groups": len(reps_t), "comparisons": comparisons, "winner": selected_id}
            else:
                chosen = valid_all[0]
                selected_sql = chosen["sql"]
                selected_id = chosen["candidate_id"]
                tournament = {"scores": {}, "group_count": len(group_items), "included_groups": 0, "comparisons": [], "winner": selected_id}
        except Exception as exc:  # noqa: BLE001
            error = f"{type(exc).__name__}: {str(exc)[:700]}"
            selected_sql = str(old.get("selected_sql") or old.get("sql") or "")
            selected_id = ""

        # Compact candidate representation for evaluation/report.
        clean_candidates = []
        for c in refined or candidates:
            ex = c.get("execution") or {}
            clean_candidates.append({
                "candidate_id": c.get("candidate_id"),
                "family": c.get("family"),
                "model": c.get("model"),
                "prompt_style": c.get("prompt_style"),
                "temperature": c.get("temperature"),
                "source_candidate": c.get("source_candidate"),
                "sql": c.get("sql"),
                "execution": {
                    "ok": bool(c.get("execution_ok")),
                    "columns": ex.get("columns") or [],
                    "row_count": ex.get("row_count"),
                    "truncated": bool(ex.get("truncated")),
                    "sample_rows": (ex.get("rows") or [])[:12],
                    "error": c.get("execution_error") or "",
                },
                "fixer_attempts": c.get("fixer_attempts") or [],
                "result_signature": (c.get("result_signature") or "")[:100],
            })
        elapsed_total = time.time() - started
        return {
            "index": index,
            "status": "ok" if not error else "agentar_demo_failed",
            "prior_selected_sql": str(old.get("selected_sql") or old.get("sql") or ""),
            "selected_sql": selected_sql,
            "selected_candidate_id": selected_id,
            "selected": "agentar_tournament_candidate" if not error else "agentar_failed_kept_old",
            "agent": {
                "version": "agentar_scale_demo_v1",
                "n_turns": len(call_log),
                "n_queries": 0,
                "n_candidates": len(clean_candidates),
                "final_changed_from_first": False,
                "finish_mode": "pairwise_tournament" if not error else "failed",
                "candidates": clean_candidates,
                "task_understanding": understanding,
                "retrieved_examples": [{"question": x[0], "sql": x[1]} for x in examples],
                "matched_cells": cells,
                "groups": groups_summary,
                "tournament": tournament,
                "calls": call_log,
                "usage": usage,
                "warnings": warnings,
                "error": error,
            },
            "telemetry": {"api_calls": len(call_log)},
            "secs": round(elapsed_total, 2),
        }

    with ThreadPoolExecutor(max_workers=args.workers) as pool:
        futures = {pool.submit(solve_index, i): i for i in pending}
        for fut in as_completed(futures):
            row = fut.result()
            with write_lock:
                with result_path.open("a", encoding="utf-8") as handle:
                    handle.write(json.dumps(row, ensure_ascii=False) + "\n")
            print(
                row["index"], row["status"],
                f"calls={row['agent'].get('n_turns')}",
                f"cands={row['agent'].get('n_candidates')}",
                f"winner={row.get('selected_candidate_id')}",
                f"secs={row['secs']}",
                f"gpt=${(row['agent'].get('usage') or {}).get(GPT_MODEL, {}).get('cost_usd', 0):.4f}",
                f"gem=${(row['agent'].get('usage') or {}).get(GEMINI_MODEL, {}).get('cost_usd', 0):.4f}",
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
