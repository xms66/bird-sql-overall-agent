"""Gold-free plan, answer-contract, and risk-audit helpers for keen_overall_v2.

These helpers do not replace the original tool-using agent. They only add:
1. a structured pre-SQL plan;
2. a compact answer contract derived from the question and Evidence;
3. deterministic risk detection and an independent auditor for high-risk SQL.
"""

from __future__ import annotations

import json
import re
from typing import Any

try:
    import sqlglot
    from sqlglot import exp

    _HAS_SQLGLOT = True
except Exception:  # pragma: no cover
    sqlglot = None
    exp = None
    _HAS_SQLGLOT = False


PLANNER_SYSTEM = """You are a database-question planner for SQLite BIRD questions.
Use only the question, Evidence, Answer Contract, and supplied M-Schema. Do not write SQL.
Use exact schema names. If a name or value is uncertain, put a concrete read-only probe request
in db_probes instead of inventing it.
Return one strict JSON object with these keys:
{
  "entities": ["..."],
  "filters": ["..."],
  "joins": ["..."],
  "aggregation_and_grain": ["..."],
  "output_columns": ["..."],
  "order_and_tiebreak": ["..."],
  "null_and_format": ["..."],
  "ambiguities": ["..."],
  "db_probes": ["..."],
  "plan_summary": "one concise paragraph"
}"""


AUDITOR_SYSTEM = """You are an independent, conservative SQL auditor for BIRD SQLite questions.
You see the question, Evidence, Answer Contract, structured plan, one candidate SQL, its execution
summary, and schema sections relevant to that SQL. Gold is never available.

Default to KEEP. Replace the candidate only for a concrete, material error that violates the
question, Evidence, or Answer Contract. Do not rewrite for style or mere preference. If the question
or Evidence is genuinely ambiguous and no clear correction exists, KEEP.

Check in this order:
1. exact requested output columns and their order/meaning;
2. row cardinality and aggregation grain;
3. filters and Evidence predicates;
4. joins and bridge/entity tables;
5. DISTINCT/grain and duplicate multiplication, especially averages/means over named
   entities joined to one-to-many tables;
6. NULL handling;
7. string/value matching, including first-name prefix conventions;
8. ordering, LIMIT, and deterministic tie-break;
9. yes/no or other requested output format.

Return one strict JSON object:
{
  "decision": "keep" or "replace",
  "confidence": 0.0 to 1.0,
  "issues": ["specific material issues, empty if keep"],
  "checks": {"columns": "...", "cardinality": "...", "filters": "...", "joins": "...", "grain": "...", "nulls": "...", "format": "...", "ordering": "..."},
  "revised_sql": "one complete executable SQLite SELECT/WITH, or null",
  "reason": "concise explanation"
}"""


def parse_json_object(text: str) -> dict[str, Any] | None:
    """Extract the first JSON object from a model response."""
    raw = (text or "").strip()
    raw = re.sub(r"^```(?:json)?\s*|\s*```$", "", raw, flags=re.I | re.S).strip()
    try:
        value = json.loads(raw)
        if isinstance(value, dict):
            return value
    except Exception:
        pass
    decoder = json.JSONDecoder()
    for index, char in enumerate(raw):
        if char != "{":
            continue
        try:
            value, _ = decoder.raw_decode(raw[index:])
            if isinstance(value, dict):
                return value
        except Exception:
            continue
    return None


def _word_count(text: str) -> int:
    return len(re.findall(r"[A-Za-z0-9_'-]+", text or ""))


def build_answer_contract(question: str, evidence: str) -> dict[str, Any]:
    ql = (question or "").lower()
    el = (evidence or "").lower()

    scalar = bool(
        re.search(
            r"\b(how many|how much|percentage|percent|proportion|share|rate|"
            r"average|mean|total number|number of)\b",
            ql,
        )
    )
    superlative = bool(
        re.search(
            r"\b(the most|the highest|the lowest|the least|the largest|"
            r"the smallest|the top|top [0-9]+)\b",
            ql,
        )
    )
    list_all = bool(
        re.search(
            r"\b(list out all|list all|list (?:them )?all|return all|give me all|show all)\b",
            ql,
        )
    )
    multi_output = bool(
        re.search(
            r"\b(for each|list (?:them )?all|list all|return all|give me all|"
            r"several .*?tie|if .*?tie|no ranking needed)\b",
            ql,
        )
    )
    singular_attribute = bool(
        re.search(r"\bwhat (?:was|is) (?:its|the [a-z_ ]+?)\b", ql)
    )
    if multi_output or (list_all and not superlative):
        cardinality = "multi"
    elif scalar:
        cardinality = "scalar"
    elif superlative or (singular_attribute and not list_all):
        cardinality = "one"
    elif list_all:
        cardinality = "multi"
    else:
        cardinality = "unknown"

    yes_no_output = bool(
        re.search(
            r"\b(state if|state whether|indicate if|indicate whether|"
            r"report if|report whether)\b",
            ql,
        )
    )
    null_filter_explicit = bool(
        re.search(r"\b(null|non-null|not null|missing|present|existing|valid)\b", ql + " " + el)
    )
    aggregate_language = bool(
        re.search(
            r"\b(how many|how much|number of|count|percentage|percent|proportion|"
            r"share|rate|average|mean|sum|total|maximum|minimum|highest|lowest|"
            r"most|least|top)\b",
            ql,
        )
    )
    explicit_row_grain = bool(
        re.search(
            r"\b(per appearance|per match|per event|per record|per row|each appearance|"
            r"each match|each time|records?|rows?|tests?|measurements?|results?)\b",
            ql,
        )
    )
    entity_grain_hint = aggregate_language and not explicit_row_grain

    one_line_output = bool(
        re.search(r"\b(?:as\s+)?one[ -]line|single line\b", ql)
    )
    known_value_check = bool(
        re.search(r"\b(known|valid|positive|non-zero|non null|non-null)\b", ql)
    )
    activity_measure_check = bool(
        re.search(r"\b(bought|purchased|used|consumed|consumption|active)\b", ql)
    )

    first_name_prefix = None
    match = re.search(
        r"\bfirst names? (?:is|are|=)\s+[\"']?([a-zA-Z][a-zA-Z'-]*)",
        question or "",
        flags=re.I,
    )
    if match:
        literal = match.group(1)
        if not (literal.lower() in el and re.search(r"(=|like|ilike)", el)):
            first_name_prefix = literal

    return {
        "cardinality": cardinality,
        "single_row_required": cardinality in {"scalar", "one"},
        "yes_no_output": yes_no_output,
        "null_filter_explicit": null_filter_explicit,
        "avoid_unstated_null_filter": not null_filter_explicit,
        "deterministic_tiebreak": bool(cardinality == "one" and superlative),
        "entity_grain_hint": entity_grain_hint,
        "first_name_prefix": first_name_prefix,
        "one_line_output": one_line_output,
        "known_value_check": known_value_check,
        "activity_measure_check": activity_measure_check,
    }


def contract_text(contract: dict[str, Any]) -> str:
    lines = [
        f"- Output cardinality: {contract['cardinality']}; "
        f"exactly_one_row={contract['single_row_required']}.",
    ]
    if contract["single_row_required"]:
        lines.append(
            "- Return exactly one row. For a top-ranked/extreme entity, use an aggregate or "
            "ORDER BY + LIMIT 1 and add a deterministic tie-break on a unique key."
        )
    if contract["yes_no_output"]:
        lines.append(
            "- A yes/no sub-question must output lowercase 'yes' or 'no' (CASE), not 0/1."
        )
    if contract["avoid_unstated_null_filter"]:
        lines.append(
            "- Do not add IS NOT NULL or another filter not stated by the question or Evidence; "
            "keep SQLite's native NULL behavior."
        )
    if contract["entity_grain_hint"]:
        lines.append(
            "- When an aggregate or count is over named entities and a one-to-many table is "
            "joined, do not let repeated child rows change the entity-level result. Preserve "
            "entity grain with DISTINCT entity IDs or a grouped entity subquery unless the "
            "question/Evidence explicitly asks per appearance, match, event, record, test, "
            "measurement, row, or result."
        )
    if contract["first_name_prefix"]:
        literal = contract["first_name_prefix"]
        lines.append(
            f"- The first-name literal '{literal}' maps to a full-name column. Prefer a leading "
            f"prefix like '{literal}%' unless Evidence specifies an exact token boundary."
        )
    if contract.get("one_line_output"):
        lines.append(
            "- The question asks for one line of output. Flatten embedded newlines in returned "
            "text values (for example REPLACE(text, CHAR(10), ' ')) without changing their content."
        )
    if contract.get("known_value_check"):
        lines.append(
            "- For a 'known/valid/non-null' numeric value, do not equate it automatically with "
            "IS NOT NULL. Inspect the actual distribution with sqlite_peek/distinct or zero-count "
            "queries; exclude zero/negative sentinel values only when observed data semantics support it."
        )
    if contract.get("activity_measure_check"):
        lines.append(
            "- When the question describes an activity (bought/used/active/consumed) and a numeric "
            "measure could encode no activity as zero or negative, inspect the column distribution "
            "with sqlite_peek or a small zero/negative count query; add a positive-activity "
            "predicate only when the observed values and column description support that interpretation."
        )
    lines.append(
        "- When a predicate may be encoded by a low-cardinality column domain (for example "
        "OWNER/DISPONENT, PROMO, SEX), inspect the actual values with sqlite_peek or a small "
        "distinct query before choosing an indirect multi-join interpretation."
    )
    lines.append(
        "- Return every column/measure explicitly requested, in the order requested, with no "
        "unrequested extra columns."
    )
    return "\n".join(lines)


def plan_request_messages(
    question: str,
    evidence: str,
    schema_text: str,
    contract: dict[str, Any],
) -> list[dict[str, str]]:
    user = (
        f"Question:\n{question}\n\n"
        f"Evidence:\n{evidence or ''}\n\n"
        f"Answer Contract:\n{contract_text(contract)}\n\n"
        f"M-Schema:\n{schema_text}\n\n"
        "Return the structured plan JSON only."
    )
    return [
        {"role": "system", "content": PLANNER_SYSTEM},
        {"role": "user", "content": user},
    ]


def _sanitize(value: Any, *, depth: int = 0) -> Any:
    if depth > 3:
        return str(value)[:200]
    if isinstance(value, dict):
        return {
            str(key)[:80]: _sanitize(val, depth=depth + 1)
            for key, val in list(value.items())[:20]
        }
    if isinstance(value, (list, tuple)):
        return [_sanitize(item, depth=depth + 1) for item in list(value)[:12]]
    if value is None or isinstance(value, (bool, int, float)):
        return value
    return str(value)[:400]


PLAN_KEYS = (
    "entities",
    "filters",
    "joins",
    "aggregation_and_grain",
    "output_columns",
    "order_and_tiebreak",
    "null_and_format",
    "ambiguities",
    "db_probes",
    "plan_summary",
)


def normalize_plan(obj: dict[str, Any] | None) -> dict[str, Any] | None:
    if not obj:
        return None
    plan = {key: _sanitize(obj.get(key, [] if key != "plan_summary" else "")) for key in PLAN_KEYS}
    if not plan.get("plan_summary") and not any(
        plan.get(key) for key in PLAN_KEYS if key != "plan_summary"
    ):
        return None
    return plan


def prompt_appendix(
    contract: dict[str, Any],
    plan: dict[str, Any] | None,
) -> str:
    parts = [
        "=== V2 ANSWER CONTRACT ===",
        contract_text(contract),
        "=== V2 PLAN (verify with database tools; update if observed data contradicts it) ===",
    ]
    if plan:
        parts.append(json.dumps(plan, ensure_ascii=False, indent=1))
    else:
        parts.append("No structured plan available; create one mentally before SQL and verify all assumptions.")
    parts.append(
        "=== V2 EXECUTION RULES ===\n"
        "Before final_answer, execute the final SQL with sqlite_query and inspect columns, row count, "
        "and sample rows. Audit it against the Answer Contract and plan. Prefer a verified query "
        "over multiple unverified attempts."
    )
    return "\n\n".join(parts)


def relevant_schema(schema_text: str, sql: str, max_chars: int = 20000) -> str:
    """Return schema blocks for tables referenced by the candidate SQL."""
    tables: set[str] = set()
    if _HAS_SQLGLOT and sql:
        try:
            tree = sqlglot.parse_one(sql, read="sqlite")
            tables = {
                table.name
                for table in tree.find_all(exp.Table)
                if table.name
            }
        except Exception:
            tables = set()
    if not tables:
        tables = {
            match.group(1).strip("`\"[]")
            for match in re.finditer(
                r"\b(?:from|join)\s+[`\"\[]?([A-Za-z_][A-Za-z0-9_]*)",
                sql or "",
                flags=re.I,
            )
        }
    chunks = re.split(r"(?=^# Table: )", schema_text or "", flags=re.M)
    header = chunks[0] if chunks else ""
    selected = []
    for chunk in chunks[1:]:
        match = re.match(r"# Table:\s*([^\s|]+)", chunk)
        if match and match.group(1) in tables:
            selected.append(chunk.rstrip())
    if not selected:
        result = schema_text or ""
    else:
        result = "\n\n".join([header.rstrip()] + selected)
        if "[Foreign Keys]" in (schema_text or ""):
            fk_section = schema_text.split("[Foreign Keys]", 1)[1]
            result += f"\n\n[Foreign Keys]\n{fk_section.strip()}"
    if len(result) > max_chars:
        result = result[:max_chars] + "\n[relevant schema truncated]"
    return result


def execution_payload(observation: str) -> dict[str, Any]:
    try:
        payload = json.loads(observation)
    except Exception:
        return {"ok": False, "columns": [], "rows": [], "row_count": None, "error": str(observation)[:500]}
    if isinstance(payload, dict) and payload.get("error"):
        return {
            "ok": False,
            "columns": [],
            "rows": [],
            "row_count": None,
            "error": json.dumps(payload.get("error"), ensure_ascii=False)[:800],
        }
    if not isinstance(payload, dict):
        return {"ok": False, "columns": [], "rows": [], "row_count": None, "error": "non_object_payload"}
    rows = payload.get("rows") or []
    return {
        "ok": True,
        "columns": payload.get("columns") or [],
        "rows": rows,
        "row_count": payload.get("row_count", len(rows)),
        "truncated": bool(payload.get("truncated")),
        "error": "",
    }


def _order_key_count(sql: str) -> int:
    match = re.search(
        r"\border\s+by\s+(.+?)(?:\blimit\b|\boffset\b|$)",
        sql or "",
        flags=re.I | re.S,
    )
    if not match:
        return 0
    clause = match.group(1)
    return len([part for part in re.split(r",(?![^()]*\))", clause) if part.strip()])


def contract_violations(
    contract: dict[str, Any],
    sql: str,
    execution: dict[str, Any],
    source: str,
) -> list[str]:
    sql_l = (sql or "").lower()
    flags: list[str] = []
    if source in {"placeholder", "last_query"}:
        flags.append("fallback_source")
    if source == "fallback":
        flags.append("fallback_source")
    if not execution.get("ok"):
        flags.append("sql_execution_error")
    if execution.get("ok") and execution.get("row_count") == 0:
        flags.append("empty_result")
    if contract["single_row_required"] and (
        not execution.get("ok") or execution.get("row_count") != 1
    ):
        flags.append("single_row_contract_violation")
    if contract["yes_no_output"]:
        has_yes_no = False
        for row in (execution.get("rows") or [])[:20]:
            for value in row:
                if str(value).strip().lower() in {"yes", "no"}:
                    has_yes_no = True
                    break
            if has_yes_no:
                break
        if not has_yes_no:
            flags.append("yes_no_format_violation")
    if contract["avoid_unstated_null_filter"] and re.search(
        r"\bis\s+not\s+null\b", sql_l
    ):
        flags.append("unstated_null_filter")
    if contract["deterministic_tiebreak"] and re.search(r"\bgroup\s+by\b", sql_l):
        if not re.search(r"\blimit\s+1\b", sql_l) or _order_key_count(sql) < 2:
            flags.append("deterministic_tiebreak_missing")
    if contract.get("one_line_output"):
        has_newline = any(
            "\n" in str(value) or "\r" in str(value)
            for row in (execution.get("rows") or [])
            for value in row
        )
        if has_newline:
            flags.append("one_line_format_violation")
    return list(dict.fromkeys(flags))


def risk_flags(
    question: str,
    evidence: str,
    contract: dict[str, Any],
    sql: str,
    execution: dict[str, Any],
    source: str,
) -> list[str]:
    flags = contract_violations(contract, sql, execution, source)
    sql_l = (sql or "").lower()
    ql = (question or "").lower()
    el = (evidence or "").lower()
    if (
        contract["entity_grain_hint"]
        and re.search(r"\bjoin\b", sql_l)
        and "distinct" not in sql_l
    ):
        flags.append("entity_grain_distinct_check")
    if source != "final_verified":
        flags.append("source_not_final_verified")
    if re.search(
        r"\b(how many|how much|count|percentage|percent|ratio|rate|average|mean|"
        r"highest|lowest|most|least|maximum|minimum|total|distinct|each|per|top)\b",
        ql,
    ):
        flags.append("aggregation_or_ranking")
    if re.search(r"\b(if|whether|percentage|percent|ratio|rate|round|format)\b", ql) or re.search(
        r"\b(sum|divide|case when|percentage|max|min|average)\b", el
    ):
        flags.append("format_or_formula_sensitive")
    if re.search(r"\b(not|without|except|excluding|never|only)\b", ql):
        flags.append("negation_or_exclusion")
    if _word_count(question) > 55 or _word_count(evidence) > 25:
        flags.append("long_specification")
    if re.search(r"\b(first names?|same|tie|equal|or|either)\b", ql):
        flags.append("ambiguity_sensitive")
    if contract.get("known_value_check"):
        flags.append("numeric_known_value_check")
    if contract.get("activity_measure_check"):
        flags.append("activity_measure_value_check")
    return list(dict.fromkeys(flags))


def audit_request_messages(
    question: str,
    evidence: str,
    schema_text: str,
    contract: dict[str, Any],
    plan: dict[str, Any] | None,
    sql: str,
    execution: dict[str, Any],
    flags: list[str],
) -> list[dict[str, str]]:
    excerpt = {
        "ok": execution.get("ok"),
        "columns": execution.get("columns"),
        "row_count": execution.get("row_count"),
        "truncated": execution.get("truncated"),
        "sample_rows": [
            list(row) for row in (execution.get("rows") or [])[:10]
        ],
        "error": execution.get("error", ""),
    }
    user = (
        f"Question:\n{question}\n\n"
        f"Evidence:\n{evidence or ''}\n\n"
        f"Answer Contract:\n{contract_text(contract)}\n\n"
        f"V2 Plan:\n{json.dumps(plan, ensure_ascii=False, indent=1) if plan else '(none)'}\n\n"
        f"Candidate SQL:\n{sql or '(empty)'}\n\n"
        f"Execution summary:\n{json.dumps(excerpt, ensure_ascii=False, indent=1)}\n\n"
        f"Deterministic risk flags:\n{json.dumps(flags, ensure_ascii=False)}\n\n"
        f"Relevant M-Schema sections:\n{relevant_schema(schema_text, sql)}\n\n"
        "Audit the candidate. Keep it unless a concrete material correction is justified. "
        "Return the strict JSON audit object only."
    )
    return [
        {"role": "system", "content": AUDITOR_SYSTEM},
        {"role": "user", "content": user},
    ]


def normalize_audit(obj: dict[str, Any] | None) -> dict[str, Any] | None:
    if not obj:
        return None
    decision = str(obj.get("decision") or "keep").strip().lower()
    if decision not in {"keep", "replace"}:
        decision = "keep"
    try:
        confidence = float(obj.get("confidence") or 0.0)
    except Exception:
        confidence = 0.0
    confidence = max(0.0, min(1.0, confidence))
    issues = obj.get("issues") or []
    if isinstance(issues, str):
        issues = [issues]
    issues = [str(item)[:300] for item in issues[:8]]
    revised = obj.get("revised_sql")
    if revised is not None:
        revised = str(revised).strip()
        revised = re.sub(
            r"^```(?:sql)?\s*|\s*```$",
            "",
            revised,
            flags=re.I | re.S,
        ).strip()
        if not revised:
            revised = None
    return {
        "decision": decision,
        "confidence": confidence,
        "issues": issues,
        "checks": _sanitize(obj.get("checks") or {}),
        "revised_sql": revised,
        "reason": str(obj.get("reason") or "")[:1000],
    }
