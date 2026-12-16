#!/usr/bin/env python3
"""Schema Router v2 experiment for the 10 BIRD Dev error cases.

Prototype optimizations:
1. ambiguity-aware Router output;
2. minimal + expanded filtered schemas;
3. draft-SQL reverse schema linking;
4. deterministic FK bridge closure;
5. generic question/schema synonym candidate expansion.

The script never provides gold SQL to any Router, generator, or judge.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import sqlite3
import urllib.request
from collections import deque
from concurrent.futures import ThreadPoolExecutor, as_completed
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import sqlglot
from openai import OpenAI
from sqlglot import exp


DEFAULT_INDICES = [130, 349, 602, 1061, 1113, 1243, 1287, 259, 81, 908]
PACKAGE_DIR = Path(__file__).resolve().parent

STOPWORDS = {
    "a", "an", "and", "are", "as", "at", "be", "by", "did", "do", "does",
    "for", "from", "has", "have", "how", "in", "is", "it", "its", "list",
    "many", "most", "name", "of", "on", "or", "please", "provide", "state",
    "tell", "that", "the", "their", "them", "there", "this", "to", "was",
    "what", "when", "where", "which", "who", "with", "all", "each", "more",
    "than", "under", "over", "into", "out", "for", "per", "also", "still",
    "only", "other", "others", "one", "three", "top", "first", "last",
    "value", "values", "id", "ids",
}

ROUTER_SYSTEM = """You are a conservative but ambiguity-aware Schema Router for BIRD Text-to-SQL.
Use the supplied question, Evidence, and Full M-Schema only. Never use gold SQL.
Select required tables/columns, and explicitly retain competing columns or tables when
two schema elements could represent the same business concept.
Return strict JSON only with:
{
  "intent": "...",
  "required_tables": ["exact table names"],
  "required_columns": ["exact table.column strings"],
  "ambiguity_candidates": [
    {"concept": "...", "candidates": ["exact table.column strings"], "reason": "..."}
  ],
  "confidence": 0.0
}
Include key columns needed for the declared join path. Do not invent fields."""

SQL_SYSTEM = """You are a Text-to-SQL expert. Use only the supplied SQLite schema.
Return exactly one complete executable SELECT or WITH statement.
No markdown fences and no explanation.
Choose exact tables and columns that answer every part of the question."""

JUDGE_SYSTEM = """You are an impartial SQL adjudicator.
Select exactly one candidate that best answers the question under the Evidence and schema.
Agent identities are hidden. Prefer SQL semantics and execution results that satisfy the question.
Return strict JSON only with keys selected_candidate_id, reason, confidence."""


@dataclass
class ColumnInfo:
    name: str
    declaration: str
    description: str
    observed: str
    lines: list[str]


@dataclass
class TableInfo:
    name: str
    header: str
    summary: str
    pk: list[str]
    columns: dict[str, ColumnInfo]
    lines: list[str]


@dataclass
class SchemaInfo:
    text: str
    db_id: str
    tables: dict[str, TableInfo]
    fks: list[dict[str, Any]]


def parse_schema(text: str) -> SchemaInfo:
    db_id_match = re.search(r"【DB_ID】\s*([^\n]+)", text)
    db_id = db_id_match.group(1).strip() if db_id_match else "unknown"
    tables: dict[str, TableInfo] = {}
    chunks = re.split(r"(?=^# Table: )", text, flags=re.M)
    for chunk in chunks:
        header_match = re.match(r"^# Table: ([^ |]+)", chunk)
        if not header_match:
            continue
        name = header_match.group(1)
        lines = chunk.rstrip().splitlines()
        summary = next((line.strip() for line in lines if "[Table Summary]" in line), "")
        pk_match = re.search(r"PK=([^;]+)", summary)
        pk = [
            item.strip()
            for item in (pk_match.group(1).split(",") if pk_match else [])
            if item.strip() and item.strip() != "None"
        ]
        columns: dict[str, ColumnInfo] = {}
        inside = False
        current_name: str | None = None
        current_lines: list[str] = []
        for line in lines:
            if not inside:
                if line.strip() == "[":
                    inside = True
                continue
            if line.strip() == "]":
                if current_name:
                    columns[current_name] = make_column_info(current_name, current_lines)
                break
            match = re.match(r"^  ([^ ].*?):", line)
            if match:
                if current_name:
                    columns[current_name] = make_column_info(current_name, current_lines)
                current_name = match.group(1)
                current_lines = [line]
            elif current_name:
                current_lines.append(line)
        tables[name] = TableInfo(
            name=name,
            header=header_match.group(0),
            summary=summary,
            pk=pk,
            columns=columns,
            lines=lines,
        )

    fks: list[dict[str, Any]] = []
    if "[Foreign Keys]" in text:
        section = text.split("[Foreign Keys]", 1)[1].strip()
        for entry in re.split(r"(?=^[^\s\[]+\.\S+ = )", section, flags=re.M):
            lines = entry.rstrip().splitlines()
            if not lines:
                continue
            match = re.match(r"^([^.]+)\.([^ ]+) = ([^.]+)\.(\S+)", lines[0])
            if not match:
                continue
            fks.append(
                {
                    "left_table": match.group(1),
                    "left_column": match.group(2),
                    "right_table": match.group(3),
                    "right_column": match.group(4),
                    "lines": lines,
                }
            )
    return SchemaInfo(text=text, db_id=db_id, tables=tables, fks=fks)


def make_column_info(name: str, lines: list[str]) -> ColumnInfo:
    description = ""
    observed = ""
    for line in lines[1:]:
        stripped = line.strip()
        if stripped.startswith("[Description]"):
            description = stripped[len("[Description]"):].strip()
        elif stripped.startswith("[Observed]"):
            observed = stripped[len("[Observed]"):].strip()
    return ColumnInfo(
        name=name,
        declaration=lines[0],
        description=description,
        observed=observed,
        lines=lines,
    )


def _split_identifier(value: str) -> list[str]:
    value = re.sub(r"([a-z0-9])([A-Z])", r"\1 \2", value)
    return re.findall(r"[a-z0-9]+", value.lower())


def normalize_token(token: str) -> str:
    token = token.lower()
    if len(token) > 3 and token.endswith("ies"):
        return token[:-3] + "y"
    if len(token) > 3 and token.endswith("s") and not token.endswith("ss"):
        return token[:-1]
    return token


def tokens(value: str) -> set[str]:
    return {
        normalize_token(token)
        for token in _split_identifier(value)
        if len(token) > 1 and token not in STOPWORDS
    }


def schema_tables_text(schema: SchemaInfo, table: str) -> str:
    info = schema.tables[table]
    bits = [table, info.summary]
    for col in info.columns.values():
        bits.extend([col.name, col.description, col.observed])
    return " ".join(bits)


def generic_synonym_expansion(
    schema: SchemaInfo,
    question: str,
    evidence: str,
    required_tables: set[str],
) -> tuple[set[str], set[tuple[str, str]], list[dict[str, Any]]]:
    query_tokens = tokens(question + " " + evidence)
    required_table_tokens = {
        token
        for table in required_tables
        for token in tokens(table)
    }
    candidate_tables: set[str] = set()
    candidate_columns: set[tuple[str, str]] = set()
    ambiguity_groups: list[dict[str, Any]] = []

    # Exact question/table-name matching is high precision.
    for table, info in schema.tables.items():
        table_tokens = tokens(table)
        overlap = query_tokens & table_tokens
        if overlap and table not in required_tables:
            candidate_tables.add(table)
            if len(info.columns) <= 12:
                candidate_columns.update((table, col) for col in info.columns)
            else:
                for col, cinfo in info.columns.items():
                    ctokens = tokens(col)
                    if query_tokens & (ctokens | tokens(cinfo.description)) or col in info.pk:
                        candidate_columns.add((table, col))

    # Column-name and description lexical matching.
    by_token: dict[str, list[tuple[str, str, int]]] = {}
    for table, info in schema.tables.items():
        for col, cinfo in info.columns.items():
            col_tokens = tokens(col)
            desc_tokens = tokens(cinfo.description)
            for token in query_tokens:
                if token in required_table_tokens:
                    continue
                score = 0
                if token in col_tokens:
                    score += 4
                if token in desc_tokens:
                    score += 2
                if score:
                    by_token.setdefault(token, []).append((table, col, score))

    for token, matches in by_token.items():
        # Add high-signal columns to the expanded schema.
        unique: dict[tuple[str, str], int] = {}
        for table, col, score in matches:
            unique[(table, col)] = max(unique.get((table, col), 0), score)
        ranked = sorted(unique.items(), key=lambda pair: (-pair[1], pair[0]))[:8]
        for (table, col), _ in ranked:
            candidate_columns.add((table, col))

        # Retain collisions as explicit ambiguities instead of choosing one.
        if len(unique) >= 2 and token not in required_table_tokens:
            ambiguity_groups.append(
                {
                    "concept": token,
                    "candidates": [f"{t}.{c}" for (t, c), _ in ranked[:6]],
                    "reason": "Question token matches multiple schema columns.",
                }
            )

    # Cap lexical groups to avoid turning Expanded into Full.
    ambiguity_groups = ambiguity_groups[:4]
    return candidate_tables, candidate_columns, ambiguity_groups


def fk_closure(schema: SchemaInfo, tables: set[str], max_hops: int = 3) -> tuple[set[str], set[tuple[str, str]]]:
    graph: dict[str, dict[str, list[dict[str, Any]]]] = {}
    for fk in schema.fks:
        a, b = fk["left_table"], fk["right_table"]
        if a not in schema.tables or b not in schema.tables:
            continue
        graph.setdefault(a, {}).setdefault(b, []).append(fk)
        graph.setdefault(b, {}).setdefault(a, []).append(fk)

    additions: set[str] = set()
    columns: set[tuple[str, str]] = set()
    selected = sorted(tables)

    def shortest(start: str, goal: str) -> list[dict[str, Any]] | None:
        queue: deque[tuple[str, list[dict[str, Any]]]] = deque([(start, [])])
        seen = {start}
        while queue:
            node, path = queue.popleft()
            if node == goal:
                return path
            if len(path) >= max_hops:
                continue
            for nxt, edges in graph.get(node, {}).items():
                if nxt in seen:
                    continue
                seen.add(nxt)
                queue.append((nxt, path + [edges[0]]))
        return None

    for index, left in enumerate(selected):
        for right in selected[index + 1:]:
            path = shortest(left, right)
            if not path:
                continue
            for edge in path:
                additions.add(edge["left_table"])
                additions.add(edge["right_table"])
                columns.add((edge["left_table"], edge["left_column"]))
                columns.add((edge["right_table"], edge["right_column"]))
    return additions, columns


def normalize_router_output(obj: dict[str, Any], schema: SchemaInfo) -> dict[str, Any]:
    req_tables: list[str] = []
    raw_tables = obj.get("required_tables", obj.get("selected_tables", []))
    if isinstance(raw_tables, list):
        for table in raw_tables:
            if isinstance(table, dict):
                table = table.get("table")
            if table in schema.tables and table not in req_tables:
                req_tables.append(table)

    req_columns: set[tuple[str, str]] = set()
    raw_columns = obj.get("required_columns", obj.get("selected_columns", []))
    if isinstance(raw_columns, dict):
        for table, cols in raw_columns.items():
            if table in schema.tables and isinstance(cols, list):
                for col in cols:
                    if isinstance(col, str) and col in schema.tables[table].columns:
                        req_columns.add((table, col))
    elif isinstance(raw_columns, list):
        for item in raw_columns:
            if isinstance(item, str) and "." in item:
                table, col = item.split(".", 1)
                if table in schema.tables and col in schema.tables[table].columns:
                    req_columns.add((table, col))
            elif isinstance(item, dict):
                table = item.get("table")
                cols = item.get("columns", [])
                if table in schema.tables and isinstance(cols, list):
                    for col in cols:
                        if isinstance(col, str) and col in schema.tables[table].columns:
                            req_columns.add((table, col))

    ambiguities: list[dict[str, Any]] = []
    for group in obj.get("ambiguity_candidates", []):
        if not isinstance(group, dict):
            continue
        candidates: list[str] = []
        for item in group.get("candidates", []):
            if not isinstance(item, str) or "." not in item:
                continue
            table, col = item.split(".", 1)
            if table in schema.tables and col in schema.tables[table].columns:
                candidates.append(f"{table}.{col}")
        if candidates:
            ambiguities.append(
                {
                    "concept": str(group.get("concept", "")),
                    "candidates": list(dict.fromkeys(candidates)),
                    "reason": str(group.get("reason", "")),
                }
            )

    return {
        "intent": str(obj.get("intent", "")),
        "required_tables": req_tables,
        "required_columns": sorted(f"{t}.{c}" for t, c in req_columns),
        "ambiguity_candidates": ambiguities,
        "confidence": float(obj.get("confidence", 0.0) or 0.0),
    }


def close_required_keys(
    schema: SchemaInfo,
    tables: set[str],
    columns: set[tuple[str, str]],
) -> set[tuple[str, str]]:
    out = set(columns)
    selected = set(tables)
    changed = True
    while changed:
        changed = False
        for table in list(selected):
            for pk in schema.tables[table].pk:
                if (table, pk) not in out:
                    out.add((table, pk))
                    changed = True
        for fk in schema.fks:
            a, ac = fk["left_table"], fk["left_column"]
            b, bc = fk["right_table"], fk["right_column"]
            if a in selected and b in selected:
                for pair in [(a, ac), (b, bc)]:
                    if pair not in out:
                        out.add(pair)
                        changed = True
    return {
        (t, c)
        for t, c in out
        if t in schema.tables and c in schema.tables[t].columns
    }


def render_filtered(
    schema: SchemaInfo,
    tables: set[str],
    columns: set[tuple[str, str]],
    label: str,
) -> str:
    columns = close_required_keys(schema, tables, columns)
    parts = [
        f"【DB_ID】 {schema.db_id}",
        "【Dialect】 SQLite",
        f"【{label} Schema Summary】",
        f"  Selected tables: {', '.join(sorted(tables))}",
        f"  Omitted tables: {', '.join(sorted(set(schema.tables) - tables))}",
        "  PK/FK columns were completed deterministically.",
    ]
    for table in sorted(tables):
        info = schema.tables[table]
        parts.append(f"# Table: {table}")
        parts.append(info.summary)
        parts.append("[")
        for col in info.columns.values():
            if (table, col.name) in columns:
                parts.extend(col.lines)
        parts.append("]")
    fk_lines: list[str] = []
    for fk in schema.fks:
        if fk["left_table"] in tables and fk["right_table"] in tables:
            fk_lines.extend(fk["lines"])
    if fk_lines:
        parts.append("[Foreign Keys]\n" + "\n".join(fk_lines))
    return "\n\n".join(parts)


def reverse_link(sql: str, schema: SchemaInfo, tables: set[str]) -> tuple[set[str], set[tuple[str, str]]]:
    if not sql.strip():
        return set(), set()
    try:
        tree = sqlglot.parse_one(sql, read="sqlite")
    except Exception:
        return set(), set()

    cte_names = {cte.alias_or_name for cte in tree.find_all(exp.CTE)}
    alias_to_table: dict[str, str] = {}
    ref_tables: set[str] = set()
    for table in tree.find_all(exp.Table):
        name = table.name
        if name in cte_names or name not in schema.tables:
            continue
        ref_tables.add(name)
        alias_to_table[(table.alias_or_name or name).lower()] = name
        alias_to_table[name.lower()] = name

    ref_columns: set[tuple[str, str]] = set()
    for column in tree.find_all(exp.Column):
        col_name = column.name
        qualifier = column.table.lower() if column.table else ""
        target = alias_to_table.get(qualifier) if qualifier else None
        if target:
            for actual in schema.tables[target].columns:
                if actual.lower() == col_name.lower():
                    ref_columns.add((target, actual))
        else:
            for table in tables | ref_tables:
                for actual in schema.tables[table].columns:
                    if actual.lower() == col_name.lower():
                        ref_columns.add((table, actual))
    return ref_tables, ref_columns


def clean_sql(text: str) -> str:
    text = (text or "").strip()
    text = re.sub(r"^```(?:sql)?\s*", "", text, flags=re.I | re.S)
    text = re.sub(r"\s*```$", "", text, flags=re.S)
    text = text.strip().rstrip(";").strip()
    return text + ";" if text else ""


def parse_json_object(text: str) -> dict[str, Any]:
    text = (text or "").strip()
    text = re.sub(r"^```(?:json)?\s*|\s*```$", "", text, flags=re.S).strip()
    try:
        value = json.loads(text)
        if isinstance(value, dict):
            return value
    except Exception:
        pass
    for index, char in enumerate(text):
        if char == "{":
            try:
                value, _ = json.JSONDecoder().raw_decode(text[index:])
                if isinstance(value, dict):
                    return value
            except Exception:
                continue
    raise ValueError("No JSON object in response")


def execute_sql(sql: str, db_path: Path) -> dict[str, Any]:
    if not sql:
        return {"ok": False, "columns": [], "rows": [], "row_count": None, "error": "no_sql"}
    con = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True)
    try:
        cursor = con.execute(sql)
        columns = [item[0] for item in cursor.description] if cursor.description else []
        rows = cursor.fetchall()
        return {
            "ok": True,
            "columns": columns,
            "rows": rows,
            "row_count": len(rows),
        }
    except Exception as exc:
        return {
            "ok": False,
            "columns": [],
            "rows": [],
            "row_count": None,
            "error": f"{type(exc).__name__}: {exc}",
        }
    finally:
        con.close()


def result_signature(result: dict[str, Any]) -> str | None:
    if not result.get("ok"):
        return None
    normalized = sorted(
        (tuple(row) for row in result.get("rows", [])),
        key=repr,
    )
    return hashlib.sha256(repr(normalized).encode()).hexdigest()[:16]


def same_result(left: dict[str, Any], right: dict[str, Any]) -> bool:
    if not left.get("ok") or not right.get("ok"):
        return False
    return set(map(tuple, left.get("rows", []))) == set(map(tuple, right.get("rows", [])))


class Experiment:
    def __init__(self, dev_path: Path, mschema_root: Path, db_root: Path) -> None:
        self.questions = json.loads(dev_path.read_text(encoding="utf-8"))
        self.mschema_root = mschema_root
        self.db_root = db_root
        self.openrouter = OpenAI(
            base_url="https://openrouter.ai/api/v1",
            api_key=os.environ["OPENROUTER_API_KEY"],
            timeout=600,
            max_retries=3,
        )
        self.deepseek_key = os.environ.get("DEEPSEEK_API_KEY", "")

    def opus(self, system: str, user: str, max_tokens: int) -> tuple[str, dict[str, Any]]:
        response = self.openrouter.chat.completions.create(
            model="anthropic/claude-opus-5.5",
            messages=[{"role": "system", "content": system}, {"role": "user", "content": user}],
            max_tokens=max_tokens,
            extra_body={
                "provider": {"order": ["anthropic", "google-vertex"], "allow_fallbacks": False},
                "usage": {"include": True},
            },
        )
        usage = response.usage.model_dump() if hasattr(response.usage, "model_dump") else dict(response.usage)
        return response.choices[0].message.content or "", usage

    def deepseek(self, system: str, user: str, max_tokens: int) -> tuple[str, dict[str, Any]]:
        body = {
            "model": "deepseek-flash",
            "max_tokens": max_tokens,
            "system": system,
            "messages": [{"role": "user", "content": user}],
        }
        request = urllib.request.Request(
            "https://api.deepseek.com/anthropic/v1/messages",
            data=json.dumps(body).encode(),
            headers={
                "x-api-key": self.deepseek_key,
                "anthropic-version": "2023-06-01",
                "content-type": "application/json",
            },
        )
        with urllib.request.urlopen(request, timeout=600) as response:
            data = json.loads(response.read().decode())
        text = "\n".join(
            item.get("text", "")
            for item in data.get("content", [])
            if item.get("type") == "text"
        )
        return text, data.get("usage", {})

    def generate(self, model: str, question: dict[str, Any], schema_text: str) -> tuple[str, dict[str, Any]]:
        user = (
            f"Question:\n{question['question']}\n\n"
            f"Evidence:\n{question.get('evidence') or ''}\n\n"
            f"Schema:\n{schema_text}"
        )
        last_error = ""
        for _ in range(2):
            try:
                text, usage = (
                    self.opus(SQL_SYSTEM, user, 1400)
                    if model == "opus"
                    else self.deepseek(SQL_SYSTEM, user, 1800)
                )
                sql = clean_sql(text)
                if sql:
                    return sql, usage
                last_error = "empty_sql"
            except Exception as exc:
                last_error = f"{type(exc).__name__}: {exc}"
        return "", {"retry_error": last_error}

    def run_question(self, index: int) -> dict[str, Any]:
        question = self.questions[index]
        db_id = question["db_id"]
        full_text = (self.mschema_root / f"{db_id}.txt").read_text(encoding="utf-8")
        schema = parse_schema(full_text)
        db_path = self.db_root / db_id / f"{db_id}.sqlite"

        router_user = (
            f"Question:\n{question['question']}\n\n"
            f"Evidence:\n{question.get('evidence') or ''}\n\n"
            f"Full M-Schema:\n{full_text}"
        )
        router_raw, router_usage = self.opus(ROUTER_SYSTEM, router_user, 2600)
        router_obj = parse_json_object(router_raw)
        router = normalize_router_output(router_obj, schema)

        required_tables = set(router["required_tables"])
        required_columns = {
            tuple(item.split(".", 1))
            for item in router["required_columns"]
        }
        required_columns = close_required_keys(schema, required_tables, required_columns)

        ambiguity_tables: set[str] = set()
        ambiguity_columns: set[tuple[str, str]] = set()
        for group in router["ambiguity_candidates"]:
            for item in group["candidates"]:
                table, col = item.split(".", 1)
                ambiguity_tables.add(table)
                ambiguity_columns.add((table, col))

        lex_tables, lex_columns, lexical_ambiguities = generic_synonym_expansion(
            schema,
            question["question"],
            question.get("evidence") or "",
            required_tables,
        )
        pre_tables = required_tables | ambiguity_tables | lex_tables
        pre_columns = required_columns | ambiguity_columns | lex_columns
        bridge_tables, bridge_columns = fk_closure(schema, pre_tables)
        pre_tables |= bridge_tables
        pre_columns |= bridge_columns
        pre_columns = close_required_keys(schema, pre_tables, pre_columns)

        expanded_pre = render_filtered(schema, pre_tables, pre_columns, "Expanded Pre")
        draft_sql, draft_usage = self.generate("opus", question, expanded_pre)
        reverse_tables, reverse_columns = reverse_link(draft_sql, schema, pre_tables)
        expanded_tables = pre_tables | reverse_tables
        expanded_columns = pre_columns | reverse_columns
        more_bridges, more_bridge_columns = fk_closure(schema, expanded_tables)
        expanded_tables |= more_bridges
        expanded_columns |= more_bridge_columns
        expanded_columns = close_required_keys(schema, expanded_tables, expanded_columns)

        expanded_schema = render_filtered(
            schema, expanded_tables, expanded_columns, "Expanded"
        )
        minimal_bridges, minimal_bridge_columns = fk_closure(schema, required_tables)
        minimal_tables = required_tables | minimal_bridges
        minimal_columns = required_columns | minimal_bridge_columns
        minimal_columns = close_required_keys(schema, minimal_tables, minimal_columns)
        minimal_schema = render_filtered(
            schema, minimal_tables, minimal_columns, "Minimal"
        )

        generation_jobs = [
            ("A", "opus", "expanded", draft_sql, draft_usage),
        ]
        with ThreadPoolExecutor(max_workers=3) as pool:
            futures = {
                pool.submit(self.generate, "opus", question, minimal_schema): ("B", "opus", "minimal"),
                pool.submit(self.generate, "deepseek", question, expanded_schema): ("C", "deepseek", "expanded"),
                pool.submit(self.generate, "deepseek", question, minimal_schema): ("D", "deepseek", "minimal"),
            }
            for future in as_completed(futures):
                cid, model, mode = futures[future]
                sql, usage = future.result()
                generation_jobs.append((cid, model, mode, sql, usage))
        generation_jobs.sort(key=lambda item: item[0])

        candidates: list[dict[str, Any]] = []
        for cid, model, mode, sql, usage in generation_jobs:
            execution = execute_sql(sql, db_path)
            candidates.append(
                {
                    "candidate_id": cid,
                    "model": model,
                    "schema_mode": mode,
                    "sql": sql,
                    "usage": usage,
                    "execution": execution,
                    "result_signature": result_signature(execution),
                }
            )

        gold = execute_sql(question["SQL"], db_path)
        any_correct = [c["candidate_id"] for c in candidates if same_result(c["execution"], gold)]

        blind = []
        for candidate in candidates:
            execution = candidate["execution"]
            blind.append(
                {
                    "candidate_id": candidate["candidate_id"],
                    "sql": candidate["sql"],
                    "execution": {
                        "ok": execution.get("ok"),
                        "columns": execution.get("columns"),
                        "row_count": execution.get("row_count"),
                        "sample_rows": [list(row) for row in (execution.get("rows") or [])[:20]],
                        "sample_truncated": bool((execution.get("row_count") or 0) > 20),
                        "error": execution.get("error", ""),
                        "result_signature": candidate["result_signature"],
                    },
                }
            )
        judge_user = (
            f"Question:\n{question['question']}\n\n"
            f"Evidence:\n{question.get('evidence') or ''}\n\n"
            f"Full M-Schema:\n{full_text}\n\n"
            f"Candidates:\n{json.dumps(blind, ensure_ascii=False, indent=2)}"
        )
        judge_raw, judge_usage = self.opus(JUDGE_SYSTEM, judge_user, 2400)
        try:
            judge = parse_json_object(judge_raw)
            judge_parse_ok = True
        except Exception as exc:
            judge = {
                "selected_candidate_id": None,
                "reason": "parse_error",
                "error": str(exc),
            }
            judge_parse_ok = False
        chosen = next(
            (
                candidate
                for candidate in candidates
                if candidate["candidate_id"] == judge.get("selected_candidate_id")
            ),
            None,
        )
        return {
            "index": index,
            "db_id": db_id,
            "difficulty": question.get("difficulty"),
            "question": question["question"],
            "evidence": question.get("evidence") or "",
            "router": router,
            "router_usage": router_usage,
            "lexical_ambiguities": lexical_ambiguities,
            "required_tables": sorted(required_tables),
            "required_columns": sorted(f"{t}.{c}" for t, c in required_columns),
            "ambiguity_tables": sorted(ambiguity_tables),
            "ambiguity_columns": sorted(f"{t}.{c}" for t, c in ambiguity_columns),
            "lexical_tables": sorted(lex_tables),
            "lexical_columns": sorted(f"{t}.{c}" for t, c in lex_columns),
            "fk_bridge_tables": sorted(bridge_tables),
            "fk_bridge_columns": sorted(f"{t}.{c}" for t, c in bridge_columns),
            "reverse_tables": sorted(reverse_tables),
            "reverse_columns": sorted(f"{t}.{c}" for t, c in reverse_columns),
            "minimal_tables": sorted(minimal_tables),
            "minimal_columns": sorted(f"{t}.{c}" for t, c in minimal_columns),
            "expanded_tables": sorted(expanded_tables),
            "expanded_columns": sorted(f"{t}.{c}" for t, c in expanded_columns),
            "full_chars": len(full_text),
            "minimal_chars": len(minimal_schema),
            "expanded_pre_chars": len(expanded_pre),
            "expanded_chars": len(expanded_schema),
            "candidates": candidates,
            "unique_result_signatures": len(
                {c["result_signature"] for c in candidates if c["result_signature"]}
            ),
            "any_correct": any_correct,
            "gold_execution": gold,
            "judge": judge,
            "judge_parse_ok": judge_parse_ok,
            "judge_usage": judge_usage,
            "judge_choice": None
            if chosen is None
            else {
                "id": chosen["candidate_id"],
                "model": chosen["model"],
                "schema_mode": chosen["schema_mode"],
                "sql": chosen["sql"],
                "matches_gold": same_result(chosen["execution"], gold),
            },
        }

    def run(self, indices: list[int], output: Path, workers: int) -> list[dict[str, Any]]:
        output.parent.mkdir(parents=True, exist_ok=True)
        output.write_text("", encoding="utf-8")
        records: list[dict[str, Any]] = []
        with ThreadPoolExecutor(max_workers=workers) as pool:
            futures = {pool.submit(self.run_question, index): index for index in indices}
            for future in as_completed(futures):
                index = futures[future]
                try:
                    record = future.result()
                except Exception as exc:
                    record = {
                        "index": index,
                        "error": f"{type(exc).__name__}: {exc}",
                    }
                records.append(record)
                with output.open("a", encoding="utf-8") as stream:
                    stream.write(json.dumps(record, ensure_ascii=False, default=str) + "\n")
        records.sort(key=lambda item: indices.index(item["index"]))
        return records


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--indices", default=",".join(map(str, DEFAULT_INDICES)))
    parser.add_argument(
        "--output",
        default=str(PACKAGE_DIR / "runs" / "schema_router_v2_results.jsonl"),
    )
    parser.add_argument("--workers", type=int, default=2)
    parser.add_argument(
        "--dev",
        default=os.environ.get(
            "BIRD_DEV_PATH", str(PACKAGE_DIR / "data" / "dev.json")
        ),
    )
    parser.add_argument(
        "--mschema-root",
        default=os.environ.get(
            "BIRD_MSCHEMA_ROOT", str(PACKAGE_DIR / "data" / "mschema")
        ),
    )
    parser.add_argument(
        "--db-root",
        default=os.environ.get(
            "BIRD_DB_ROOT", str(PACKAGE_DIR / "data" / "databases")
        ),
    )
    args = parser.parse_args()
    indices = [int(item) for item in args.indices.split(",") if item.strip()]
    experiment = Experiment(
        dev_path=Path(args.dev),
        mschema_root=Path(args.mschema_root),
        db_root=Path(args.db_root),
    )
    records = experiment.run(indices, Path(args.output), args.workers)
    for record in records:
        if "error" in record:
            print(json.dumps({"index": record["index"], "error": record["error"]}, ensure_ascii=False))
            continue
        print(
            json.dumps(
                {
                    "index": record["index"],
                    "db": record["db_id"],
                    "router_required": record["required_tables"],
                    "ambiguity": record["router"].get("ambiguity_candidates", []),
                    "lexical_ambiguity_count": len(record["lexical_ambiguities"]),
                    "fk_bridges": record["fk_bridge_tables"],
                    "reverse_tables": record["reverse_tables"],
                    "minimal_tables": record["minimal_tables"],
                    "expanded_tables": record["expanded_tables"],
                    "chars": {
                        "full": record["full_chars"],
                        "minimal": record["minimal_chars"],
                        "expanded": record["expanded_chars"],
                    },
                    "signatures": record["unique_result_signatures"],
                    "any_correct": record["any_correct"],
                    "judge_parse_ok": record["judge_parse_ok"],
                    "judge_choice": record["judge_choice"],
                },
                ensure_ascii=False,
            )
        )
    valid = [record for record in records if "error" not in record]
    print(
        json.dumps(
            {
                "total": len(valid),
                "any_candidate_correct": sum(bool(item["any_correct"]) for item in valid),
                "judge_correct": sum(
                    bool(item["judge_choice"] and item["judge_choice"]["matches_gold"])
                    for item in valid
                ),
                "judge_parse_ok": sum(bool(item["judge_parse_ok"]) for item in valid),
            },
            ensure_ascii=False,
        )
    )


if __name__ == "__main__":
    main()
