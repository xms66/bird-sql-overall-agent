#!/usr/bin/env python3
"""AskData-style minimal text-to-SQL agent (research implementation).

Faithful adaptation of the main BIRD submission method in
"Automatic Metadata Extraction for Text-to-SQL" (AskData):

1. Database profile metadata:
   Uses the existing M-Schema profiling metadata as fused field profiles
   (description + observed statistics/domains), deriving short/minimal,
   observed/maximal and full representations for every field.
2. AskData schema linking:
   Generates SQL under five schema/profile variants:
     focused-minimal, focused-maximal, full-minimal, full-maximal, focused-full.
   Extracts referenced fields and string literals from every SQL. If a literal
   does not occur in a referenced field but is found in other field value
   indexes, augments the schema and asks the LLM to revise the SQL (<=2 retries).
   The union of referenced fields across variants is the linked schema.
3. Train example retrieval:
   Masks literals/numbers, retrieves the 8 most similar BIRD train questions by
   TF-IDF cosine similarity and includes their SQL as few-shot examples.
4. Final generation:
   Generates 3 candidates over the linked schema with randomized field order.
5. Validation/correction:
   Uses sqlglot + read-only execution; flags likely bad SQL constructions
   (nullable ascending/min order, nested min/max subquery, string concatenation
   in projection) and asks for corrections up to 3 retries.
6. Majority voting:
   Executes candidates, converts results to sets, chooses an agreed result or
   (for no majority) a deterministic random candidate as in the paper.

No gold SQL/results are read during generation.
"""

from __future__ import annotations

import argparse
import json
import math
import os
import random
import re
import sys
import threading
import time
from collections import Counter
from concurrent.futures import ThreadPoolExecutor, as_completed
from pathlib import Path
from typing import Any

import sqlglot
from sqlglot import exp

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from keen_overall_v2_4 import agent as A  # noqa: E402
from keen_overall_v2_7 import candidate_forge as CF  # noqa: E402
from keen_overall_v2_7 import execution_repair as ER  # noqa: E402
from keen_overall_v2_7.answer_first_v271 import execute_full  # noqa: E402


STOPWORDS = {
    "a", "an", "the", "and", "or", "of", "in", "on", "at", "to", "for", "from",
    "by", "with", "is", "are", "was", "were", "be", "been", "being", "what",
    "which", "who", "whom", "whose", "how", "many", "much", "that", "this",
    "these", "those", "there", "their", "its", "it", "as", "do", "does", "did",
    "has", "have", "had", "can", "could", "should", "would", "will", "than",
    "then", "please", "state", "give", "list", "show", "provide", "indicate",
    "value", "values", "number", "name", "refers", "refer", "where", "when",
}


SQL_GEN_SYSTEM = """You are a SQLite text-to-SQL expert.
Use the Question, Evidence, database metadata, and optional retrieved examples.
Generate one correct read-only SQLite SELECT/WITH query. Column/table names in
metadata are authoritative; observed value/profile descriptions are database
evidence. Follow the exact wording and hints in Question/Evidence. Do not invent
tables or columns. Return strict JSON only: {"sql":"complete SQL","reason":"short"}."""


LITERAL_REVISE_SYSTEM = """You are revising a SQLite query during AskData schema linking.
A literal used by the query was not found in any field the query references, but
the database value index found fields whose stored values contain that literal.
Use the augmented field metadata below and decide whether the SQL should use one
of those fields instead for the matching predicate or join. Preserve the
question's intent and otherwise keep the query valid. If the original field is
already correct despite the value-index observation, you may keep the SQL.
Return strict JSON only: {"sql":"complete SQL","reason":"short"}."""


CORRECTION_SYSTEM = """You are repairing a SQLite query flagged by AskData validation.
You receive the Question, Evidence, the current SQL, execution/static issues, and
relevant metadata. Return a corrected complete read-only SQLite query.
Fix concrete syntax/execution errors and the flagged bad constructions while
preserving the intended result semantics. Return strict JSON only:
{"sql":"complete corrected SQL","reason":"what was fixed"}."""


def tokenize(text: str) -> set[str]:
    return {
        t for t in re.findall(r"[a-z_][a-z0-9_]+", (text or "").lower())
        if len(t) >= 3 and t not in STOPWORDS
    }


def mask_question_for_retrieval(text: str) -> str:
    s = re.sub(r"'([^']|'')*'", " <value> ", text or "")
    s = re.sub(r'"([^"]|"")*"', " <value> ", s)
    s = re.sub(r"\b\d+(?:[./:-]\d+)*\b", " <value> ", s)
    return s


def parse_catalog(schema_text: str) -> dict[str, Any]:
    """Parse M-Schema into field profiles with minimal/maximal/full views."""
    fields: list[dict[str, Any]] = []
    table_rows: dict[str, int] = {}
    current_table = ""
    current: dict[str, Any] | None = None

    def finish() -> None:
        nonlocal current
        if current is not None:
            current["description"] = " ".join(current.pop("_desc")).strip()
            current["observed"] = " ".join(current.pop("_obs")).strip()
            current["raw"] = "\n".join(current.pop("_raw")).strip()
            current["short"] = make_short(current)
            current["minimal"] = (
                f"{current['table']}.{current['name']} ({current['type']}): "
                + (current["short"] or current["name"])
            )
            current["maximal"] = (
                f"{current['table']}.{current['name']} ({current['type']}) [observed]: "
                + current["observed"][:900]
            )
            current["full_profile"] = (
                f"{current['table']}.{current['name']} ({current['type']}): "
                + (current["description"] or current["name"])
                + ("\n    " + current["observed"] if current["observed"] else "")
            )
            fields.append(current)
            current = None

    for raw_line in (schema_text or "").splitlines():
        line = raw_line.rstrip()
        th = re.match(r"^# Table:\s*([^\s|]+)\s*\|\s*Rows:\s*([\d,]+)", line)
        if th:
            finish()
            current_table = th.group(1).strip()
            table_rows[current_table] = int(th.group(2).replace(",", ""))
            continue
        cm = re.match(r"^\s{2}(.+?):(TEXT|INTEGER|REAL|DATE)(.*)$", line)
        if cm and current_table:
            finish()
            tail = cm.group(3)
            current = {
                "table": current_table,
                "name": cm.group(1).strip().strip("`\"[]"),
                "type": cm.group(2),
                "nullable": "Nullable" in tail and "Not Null" not in tail,
                "pk": bool(re.search(r"\bPK\b", tail)),
                "_desc": [],
                "_obs": [],
                "_raw": [line],
            }
            continue
        if current is not None:
            dm = re.match(r"^\s+\[Description\]\s*(.*)$", line)
            if dm:
                current["_desc"].append(dm.group(1).strip())
            om = re.match(r"^\s+\[Observed\]\s*(.*)$", line)
            if om:
                current["_obs"].append(om.group(1).strip())
            if line.strip():
                current["_raw"].append(line)
    finish()
    by_table: dict[str, list[dict[str, Any]]] = {}
    for f in fields:
        f["id"] = f"{f['table']}.{f['name']}".lower()
        f["tokens"] = tokenize(f["name"].replace("_", " ") + " " + f["description"])
        f["values"] = extract_field_values(f)
        by_table.setdefault(f["table"], []).append(f)
    return {"fields": fields, "by_table": by_table, "table_rows": table_rows}


def extract_field_values(field: dict[str, Any]) -> set[str]:
    text = field.get("description", "") + " " + field.get("observed", "")
    vals: set[str] = set()
    # Domain/Top/Examples plus quoted literals mentioned in descriptions.
    for m in re.finditer(r"(Domain|Top|Examples)=(\[[^\]]*\])", text):
        for val in re.findall(r"'((?:''|[^'])*)'", m.group(2)):
            v = val.replace("''", "'").strip().lower()
            if v:
                vals.add(v)
        for val in re.findall(r"(?<!['\w])-?\d+(?:\.\d+)?(?![\w'])", m.group(2)):
            vals.add(val.lower())
    for val in re.findall(r"'((?:''|[^'])*)'", text):
        v = val.replace("''", "'").strip().lower()
        if 0 < len(v) <= 80:
            vals.add(v)
    return vals


def make_short(field: dict[str, Any]) -> str:
    desc = (field.get("description") or "").strip()
    # Compact to the first value_note section/first 220 chars.
    desc = re.sub(r"\s+", " ", desc)[:240]
    observed = field.get("observed") or ""
    snippets = []
    for pat in (r"Domain=(\[[^\]]*\])", r"Top=(\[[^\]]*\])"):
        m = re.search(pat, observed)
        if m:
            snippets.append(m.group(1)[:180])
            break
    rng = re.search(r"\bMin=([^;]+).*?\bMax=([^;]+)", observed)
    if rng:
        snippets.append(f"range {rng.group(1).strip()}..{rng.group(2).strip()}")
    if snippets:
        desc = (desc + " Observed " + "; ".join(snippets)).strip()
    return desc[:430]


def catalog_context_fields(catalog: dict[str, Any]) -> list[str]:
    return [f["full_profile"] for f in catalog["fields"]]


class TrainRetriever:
    def __init__(self, rows: list[dict[str, Any]], k: int = 8):
        self.k = k
        self.docs: list[tuple[str, str, str]] = []
        self.tokens: list[set[str]] = []
        df: Counter[str] = Counter()
        for r in rows:
            q = str(r.get("question") or "")
            masked = mask_question_for_retrieval(q)
            toks = tokenize(masked)
            self.docs.append((q, masked, str(r.get("SQL") or "")))
            self.tokens.append(toks)
            df.update(toks)
        n = max(1, len(rows))
        self.idf = {t: math.log((n + 1) / (c + 1)) + 1.0 for t, c in df.items()}
        self.norms = [
            math.sqrt(sum(self.idf.get(t, 1.0) ** 2 for t in toks)) or 1.0
            for toks in self.tokens
        ]

    def retrieve(self, question: str) -> list[tuple[str, str]]:
        if self.k <= 0 or not self.docs:
            return []
        qt = tokenize(mask_question_for_retrieval(question))
        qnorm = math.sqrt(sum(self.idf.get(t, 1.0) ** 2 for t in qt)) or 1.0
        scored: list[tuple[float, int]] = []
        for idx, toks in enumerate(self.tokens):
            inter = qt & toks
            if not inter:
                continue
            score = sum(self.idf.get(t, 1.0) for t in inter) / (qnorm * self.norms[idx])
            scored.append((score, idx))
        scored.sort(reverse=True)
        return [
            (self.docs[idx][0], self.docs[idx][2])
            for _, idx in scored[: self.k]
        ]


def format_fewshot(examples: list[tuple[str, str]]) -> str:
    if not examples:
        return ""
    parts = ["Retrieved training examples from other databases (structural guidance only):"]
    for i, (q, sql) in enumerate(examples, 1):
        parts.append(f"{i}. Q: {q}\n   SQL: {sql}")
    return "\n".join(parts)


def focused_fields(catalog: dict[str, Any], question: str, evidence: str, max_fields: int = 36) -> list[dict[str, Any]]:
    ql = (question + " " + evidence).lower()
    qt = tokenize(ql)
    scored: list[tuple[int, str, dict[str, Any]]] = []
    for f in catalog["fields"]:
        score = len(qt & f["tokens"]) * 2
        if f["table"].lower() in ql:
            score += 1
        literal_hit = False
        for val in f["values"]:
            if len(val) >= 2 and val in ql:
                score += 7
                literal_hit = True
                break
        if score > 0:
            scored.append((score + (3 if literal_hit else 0), f["id"], f))
    scored.sort(key=lambda x: (-x[0], x[1]))
    chosen = [x[2] for x in scored[:max_fields]]
    if not chosen:
        chosen = catalog["fields"][:max_fields]
    return chosen


def schema_minimal(fields: list[dict[str, Any]]) -> str:
    return "\n".join(f["minimal"] for f in fields)


def schema_maximal(fields: list[dict[str, Any]]) -> str:
    return "\n".join(f["maximal"] for f in fields)


def schema_full(fields: list[dict[str, Any]]) -> str:
    return "\n".join(f["full_profile"] for f in fields)


def analyze_sql(sql: str, catalog: dict[str, Any]) -> dict[str, Any]:
    try:
        ast = sqlglot.parse_one(sql, read="sqlite")
    except Exception as exc:  # noqa: BLE001
        return {"syntax_ok": False, "error": f"{type(exc).__name__}: {str(exc)[:240]}", "fields": set(), "literals": set(), "ast": None}
    alias_map: dict[str, str] = {}
    table_set: set[str] = set()
    for table in ast.find_all(exp.Table):
        tn = table.name.lower()
        table_set.add(tn)
        alias_map[(table.alias or table.name).lower()] = tn
        alias_map[tn] = tn
    cols_by_table = {
        t.lower(): {f["name"].lower() for f in fs}
        for t, fs in catalog["by_table"].items()
    }
    fields: set[str] = set()
    for col in ast.find_all(exp.Column):
        cn = col.name.lower()
        qual = (col.table or "").lower()
        if qual and qual in alias_map:
            tn = alias_map[qual]
            if cn in cols_by_table.get(tn, set()):
                fields.add(f"{tn}.{cn}")
        else:
            for tn in table_set:
                if cn in cols_by_table.get(tn, set()):
                    fields.add(f"{tn}.{cn}")
    literals: set[str] = set()
    for lit in ast.find_all(exp.Literal):
        if lit.is_string:
            val = str(lit.this)
            if val:
                literals.add(val)
    return {"syntax_ok": True, "error": "", "fields": fields, "literals": literals, "ast": ast}


def literal_fields(catalog: dict[str, Any], literal: str) -> list[dict[str, Any]]:
    needle = literal.strip().lower()
    if not needle:
        return []
    return [f for f in catalog["fields"] if needle in f["values"]]


def static_issues(sql: str, analysis: dict[str, Any], catalog: dict[str, Any]) -> list[str]:
    if not analysis.get("syntax_ok"):
        return []
    issues: list[str] = []
    ast = analysis["ast"]
    # Projection string concatenation.
    concat_types = tuple(t for t in (getattr(exp, "DPipe", None), getattr(exp, "Concat", None)) if t is not None)
    if concat_types:
        projections = []
        if isinstance(ast, exp.Select):
            projections = list(ast.expressions)
        for proj in projections:
            if any(isinstance(node, concat_types) for node in proj.walk()):
                if any(isinstance(node, exp.Column) for node in proj.walk()):
                    issues.append("string_concatenation_in_projection: return requested fields separately unless the question explicitly asks for concatenation")
                    break
    lower = sql.lower()
    if re.search(r"(?:=|<>|!=|>|<|in)\s*\(\s*select\s+(?:min|max)\s*\(", lower):
        issues.append("nested_min_max_subquery: consider ORDER BY ... LIMIT 1/ALL unless all tied rows are explicitly required")
    # Nullable ASC order / MIN(column) without NOT NULL guard.
    fields_by_id = {f["id"]: f for f in catalog["fields"]}
    guard_text = lower.replace(" ", "")
    for ordered in ast.find_all(exp.Ordered):
        desc = ordered.args.get("desc")
        if desc:
            continue
        expr = ordered.this
        if isinstance(expr, exp.Column):
            f = None
            for fid in analysis.get("fields", set()):
                if fid.endswith("." + expr.name.lower()):
                    f = fields_by_id.get(fid)
                    break
            if f and f.get("nullable"):
                if f"{expr.name.lower()}isnotnull" not in guard_text:
                    issues.append(f"nullable_ascending_order: {f['id']} may put NULL first; add an explicit NOT NULL guard if NULLs should be excluded")
                    break
    for agg in ast.find_all(exp.Min):
        if isinstance(agg.this, exp.Column):
            for fid in analysis.get("fields", set()):
                if fid.endswith("." + agg.this.name.lower()):
                    f = fields_by_id.get(fid)
                    if f and f.get("nullable") and f"{agg.this.name.lower()}isnotnull" not in guard_text:
                        issues.append(f"nullable_min: MIN({f['id']}) ignores NULLs but SQLite ordering may not; add NOT NULL guard if required")
                    break
    return issues


def result_signature(execution: dict[str, Any]) -> str | None:
    if not execution.get("ok"):
        return None
    rows = execution.get("rows") or []
    vals = sorted(json.dumps(list(r), ensure_ascii=False, sort_keys=True) for r in rows)
    # Return actual set-like content for voting.
    return "\n".join(set(vals))


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--questions", type=Path, required=True)
    parser.add_argument("--prior-results", type=Path, required=True)
    parser.add_argument("--schema-dir", type=Path, required=True)
    parser.add_argument("--db-root", type=Path, required=True)
    parser.add_argument("--subset-file", type=Path, required=True)
    parser.add_argument("--train-questions", type=Path, default=Path("/data/keenSQL/dataset/all_dataset/train.json"))
    parser.add_argument("--out", type=Path, required=True)
    parser.add_argument("--workers", type=int, default=4)
    parser.add_argument("--fewshot-k", type=int, default=8)
    parser.add_argument("--focused-fields", type=int, default=36)
    parser.add_argument("--literal-retries", type=int, default=2)
    parser.add_argument("--correction-retries", type=int, default=3)
    parser.add_argument("--candidates", type=int, default=3)
    args = parser.parse_args()
    key = os.environ.get("DEEPSEEK_API_KEY", "").strip()
    if not key:
        raise SystemExit("DEEPSEEK_API_KEY is not set")
    questions = {int(q["question_id"]): q for q in json.loads(args.questions.read_text(encoding="utf-8"))}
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
    retriever = TrainRetriever(json.loads(args.train_questions.read_text(encoding="utf-8")), args.fewshot_k)
    write_lock = threading.Lock()
    print(f"askdata_minimal: wanted={len(wanted)} cached={len(wanted)-len(pending)} pending={len(pending)} fewshot_k={args.fewshot_k}", flush=True)

    def call_json(messages: list[dict[str, str]]) -> tuple[dict[str, Any] | None, str, dict[str, Any]]:
        total = A.new_telemetry()
        raw = ""
        obj: dict[str, Any] | None = None
        for attempt in range(3):
            try:
                obj, raw, _, one = ER.complete_json(llm, messages)
                for k, v in one.items():
                    if isinstance(v, (int, float)):
                        total[k] = total.get(k, 0) + v
                if obj is not None:
                    return obj, raw, total
            except Exception:
                if attempt == 2:
                    raise
            if attempt < 2:
                time.sleep(1.5 * (attempt + 1))
        return obj, raw, total

    def generate_sql(
        question: str,
        evidence: str,
        schema_context: str,
        examples_text: str,
        variant: str,
    ) -> tuple[str, str, dict[str, Any]]:
        user = (
            f"Question:\n{question}\n\nEvidence:\n{evidence}\n\n"
            f"Metadata variant: {variant}\n{schema_context}"
            + (f"\n\n{examples_text}" if examples_text else "")
        )
        obj, raw, tele = call_json(
            [{"role": "system", "content": SQL_GEN_SYSTEM}, {"role": "user", "content": user}]
        )
        sql = str((obj or {}).get("sql") or (obj or {}).get("query") or "").strip()
        return sql, raw, tele

    def solve_index(index: int) -> dict[str, Any]:
        started = time.time()
        q = questions[index]
        old = prior[index]
        db_id = str(q["db_id"])
        db_file = args.db_root / db_id / f"{db_id}.sqlite"
        schema_text = (args.schema_dir / f"{db_id}.txt").read_text(encoding="utf-8")
        catalog = parse_catalog(schema_text)
        # Persist the derived AskData profile catalog for audit/reuse.
        cache_dir = args.out / "profile_catalog"
        cache_dir.mkdir(exist_ok=True)
        (cache_dir / f"{db_id}.json").write_text(
            json.dumps({"fields": [{k: f[k] for k in ("table","name","type","minimal","maximal","full_profile")} for f in catalog["fields"]]}, ensure_ascii=False),
            encoding="utf-8",
        )
        telemetry = A.new_telemetry()
        calls: list[dict[str, Any]] = []
        warnings: list[str] = []
        examples = retriever.retrieve(q["question"])
        examples_text = format_fewshot(examples)
        focused = focused_fields(catalog, q["question"], q.get("evidence") or "", args.focused_fields)
        fields_by_id = {f["id"]: f for f in catalog["fields"]}
        variants = [
            ("focused_minimal", focused, schema_minimal(focused)),
            ("focused_maximal", focused, schema_maximal(focused)),
            ("full_minimal", catalog["fields"], schema_minimal(catalog["fields"])),
            ("full_maximal", catalog["fields"], schema_maximal(catalog["fields"])),
            ("focused_full", focused, schema_full(focused)),
        ]
        linking_results: list[dict[str, Any]] = []
        linked_ids: set[str] = set()
        error = ""
        candidates: list[dict[str, Any]] = []
        selected_sql = str(old.get("selected_sql") or old.get("sql") or "")
        selected_id = ""
        try:
            # 1) Five AskData schema/profile variants -> SQL -> literal-based revisions.
            for vname, vfields, vschema in variants:
                t0 = time.time()
                sql, raw, tele = generate_sql(q["question"], q.get("evidence") or "", vschema, examples_text, vname)
                for k, v in tele.items():
                    if isinstance(v, (int, float)):
                        telemetry[k] = telemetry.get(k, 0) + v
                calls.append({"stage": f"linking_{vname}", "variant": vname, "sql": sql, "raw": raw[:4000], "secs": round(time.time()-t0, 2)})
                if not sql:
                    warnings.append(f"empty_sql_{vname}")
                    continue
                current_fields = list(vfields)
                current_schema = vschema
                for lr in range(args.literal_retries + 1):
                    analysis = analyze_sql(sql, catalog)
                    if not analysis["syntax_ok"]:
                        break
                    referenced = analysis["fields"]
                    missing_suggestions: dict[str, list[dict[str, Any]]] = {}
                    for lit in analysis["literals"]:
                        fl = literal_fields(catalog, lit)
                        if fl and not (referenced & {f["id"] for f in fl}):
                            missing_suggestions[lit] = fl
                    if not missing_suggestions or lr >= args.literal_retries:
                        break
                    # Augment schema with fields containing missing literals.
                    aug_ids = {f["id"] for f in current_fields}
                    add_fields = []
                    for fl in missing_suggestions.values():
                        for f in fl:
                            if f["id"] not in aug_ids:
                                add_fields.append(f); aug_ids.add(f["id"])
                    current_fields = current_fields + add_fields
                    current_schema = schema_full(current_fields)
                    suggestion_text = "\n".join(
                        f"- Literal '{lit}' appears in: " + ", ".join(f["id"] for f in fl[:8])
                        for lit, fl in missing_suggestions.items()
                    )
                    prompt = (
                        f"Question:\n{q['question']}\n\nEvidence:\n{q.get('evidence') or ''}\n\n"
                        f"Original SQL:\n{sql}\n\n"
                        f"Literal-value index findings:\n{suggestion_text}\n\n"
                        f"Augmented linked-field metadata:\n{current_schema}"
                    )
                    robj, rraw, rtele = call_json(
                        [{"role": "system", "content": LITERAL_REVISE_SYSTEM}, {"role": "user", "content": prompt}]
                    )
                    for k, v in rtele.items():
                        if isinstance(v, (int, float)):
                            telemetry[k] = telemetry.get(k, 0) + v
                    new_sql = str((robj or {}).get("sql") or "").strip()
                    calls.append({"stage": f"literal_revision_{vname}_{lr+1}", "variant": vname, "sql": new_sql, "raw": rraw[:4000], "suggestions": suggestion_text})
                    if not new_sql or new_sql == sql:
                        break
                    sql = new_sql
                analysis = analyze_sql(sql, catalog)
                linked_ids.update(analysis.get("fields", set()))
                linking_results.append({
                    "variant": vname, "sql": sql, "referenced_fields": sorted(analysis.get("fields", set())),
                    "literals": sorted(analysis.get("literals", set())), "syntax_ok": analysis.get("syntax_ok", False),
                })
            # AskData returns fields referenced by the variant queries; fall back to focused if empty.
            linked_fields = [fields_by_id[i] for i in sorted(linked_ids) if i in fields_by_id]
            if not linked_fields:
                linked_fields = focused
                warnings.append("linked_fields_empty_fallback_focused")
            # Keep recall high as AskData recommends: if too narrow, add focused fields.
            if len(linked_fields) < 10:
                have = {f["id"] for f in linked_fields}
                linked_fields += [f for f in focused if f["id"] not in have]
            linked_schema_base = schema_full(linked_fields)

            # 2) Generate final candidates over linked schema with randomized field order.
            final_raw: list[dict[str, Any]] = []
            for ci in range(args.candidates):
                rng = random.Random(index * 1009 + ci * 97 + 17)
                shuffled = list(linked_fields)
                rng.shuffle(shuffled)
                ctx = schema_full(shuffled)
                t0 = time.time()
                sql, raw, tele = generate_sql(
                    q["question"], q.get("evidence") or "", ctx,
                    examples_text, f"linked_full_candidate_{ci+1}_randomized_fields"
                )
                for k, v in tele.items():
                    if isinstance(v, (int, float)):
                        telemetry[k] = telemetry.get(k, 0) + v
                calls.append({"stage": f"final_candidate_{ci+1}", "sql": sql, "raw": raw[:4000], "secs": round(time.time()-t0,2)})
                if not sql:
                    warnings.append(f"final_empty_sql_candidate_{ci+1}")
                    continue
                # AskData validation/correction up to3 retries.
                current_sql = sql
                attempt_log = []
                for retry in range(args.correction_retries + 1):
                    analysis = analyze_sql(current_sql, catalog)
                    execution = execute_full(current_sql, db_file, db_id, max_rows=5000, max_output_chars=10_000_000)
                    issues: list[str] = []
                    if not analysis["syntax_ok"]:
                        issues.append("sqlglot_parse_error: " + str(analysis.get("error") or ""))
                    if not execution.get("ok"):
                        issues.append("execution_error: " + str(execution.get("error") or ""))
                    if analysis["syntax_ok"] and execution.get("ok"):
                        issues.extend(static_issues(current_sql, analysis, catalog))
                    attempt_log.append({"retry": retry, "sql": current_sql, "issues": issues, "execution_ok": execution.get("ok"), "error": execution.get("error")})
                    if not issues:
                        break
                    if retry >= args.correction_retries:
                        warnings.append(f"candidate_{ci+1}_unresolved_issues")
                        break
                    prompt = (
                        f"Question:\n{q['question']}\n\nEvidence:\n{q.get('evidence') or ''}\n\n"
                        f"Current SQL:\n{current_sql}\n\nValidation issues:\n- " + "\n- ".join(issues)
                        + f"\n\nRelevant metadata:\n{ctx}"
                    )
                    obj, craw, ctele = call_json(
                        [{"role": "system", "content": CORRECTION_SYSTEM}, {"role": "user", "content": prompt}]
                    )
                    for k, v in ctele.items():
                        if isinstance(v, (int, float)):
                            telemetry[k] = telemetry.get(k, 0) + v
                    corrected = str((obj or {}).get("sql") or "").strip()
                    calls.append({"stage": f"correction_candidate_{ci+1}_retry_{retry+1}", "issues": issues, "sql": corrected, "raw": craw[:4000]})
                    if not corrected or corrected == current_sql:
                        warnings.append(f"candidate_{ci+1}_correction_no_change")
                        break
                    current_sql = corrected
                final_exec = execute_full(current_sql, db_file, db_id, max_rows=5000, max_output_chars=10_000_000)
                cid = f"C{len(final_raw)+1}"
                final_raw.append({
                    "candidate_id": cid,
                    "sql": current_sql,
                    "execution": final_exec,
                    "correction_attempts": attempt_log,
                    "initial_sql": sql,
                })

            # 3) AskData majority vote over result sets; deterministic random on no majority.
            for c in final_raw:
                c["result_signature"] = result_signature(c["execution"])
                c["ok"] = bool(c["execution"].get("ok"))
            candidates = final_raw
            valid = [c for c in candidates if c["ok"]]
            if not valid:
                raise RuntimeError("no_executable_final_candidate")
            sig_counts = Counter(c["result_signature"] for c in valid)
            majority_sig, count = sig_counts.most_common(1)[0]
            if count >= 2:
                chosen = next(c for c in valid if c["result_signature"] == majority_sig)
                vote_mode = f"majority_{count}_of_{len(valid)}"
            else:
                chosen = random.Random(index + 20261230).choice(valid)
                vote_mode = f"no_majority_random_of_{len(valid)}"
            selected_sql = chosen["sql"]
            selected_id = chosen["candidate_id"]
        except Exception as exc:  # noqa: BLE001
            error = f"{type(exc).__name__}: {str(exc)[:500]}"

        # Strip huge row arrays before serialization; keep summaries/previews.
        clean_candidates = []
        for c in candidates:
            ex = c.get("execution") or {}
            clean_candidates.append({
                "candidate_id": c.get("candidate_id"),
                "sql": c.get("sql"),
                "ok": c.get("ok"),
                "result_signature": (c.get("result_signature") or "")[:100],
                "execution": {
                    "ok": bool(ex.get("ok")), "columns": ex.get("columns") or [],
                    "row_count": ex.get("row_count"), "truncated": ex.get("truncated"),
                    "sample_rows": (ex.get("rows") or [])[:15], "error": ex.get("error") or "",
                },
                "initial_sql": c.get("initial_sql"),
                "correction_attempts": c.get("correction_attempts") or [],
            })
        return {
            "index": index,
            "status": "ok" if not error else "askdata_failed",
            "prior_selected_sql": str(old.get("selected_sql") or old.get("sql") or ""),
            "selected_sql": selected_sql,
            "selected_candidate_id": selected_id,
            "selected": "askdata_vote_candidate" if not error else "askdata_failed_kept_old",
            "agent": {
                "version": "askdata_minimal_v1",
                "n_turns": len(calls),
                "n_queries": 0,
                "n_candidates": len(clean_candidates),
                "final_changed_from_first": bool(
                    clean_candidates
                    and str(selected_sql or "").strip().rstrip(";")
                    != str(clean_candidates[0].get("sql") or "").strip().rstrip(";")
                ),
                "finish_mode": vote_mode if not error else "failed",
                "candidates": clean_candidates,
                "vote_mode": vote_mode if not error else "failed",
                "fewshot_questions": [x[0] for x in examples],
                "focused_fields": [f["id"] for f in focused],
                "linked_fields": [f["id"] for f in linked_fields] if "linked_fields" in locals() else [],
                "linked_schema_chars": len(linked_schema_base) if "linked_schema_base" in locals() else 0,
                "schema_linking": linking_results,
                "calls": calls,
                "warnings": warnings,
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
            print(
                row["index"], row["status"],
                f"few={len(row['agent'].get('fewshot_questions') or [])}",
                f"linked={len(row['agent'].get('linked_fields') or [])}",
                f"cands={row['agent'].get('n_candidates')}",
                f"vote={row['agent'].get('vote_mode')}",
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
