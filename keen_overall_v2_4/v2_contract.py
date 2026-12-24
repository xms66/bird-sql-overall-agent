"""Gold-free plan, answer-contract, and verification helpers for keen_overall_v2.2.

These helpers do not replace the original tool-using agent. They add:
1. a structured pre-SQL plan;
2. a compact answer contract derived from the question and Evidence;
3. deterministic in-loop verification facts and evidence probes;
4. an optional legacy post-hoc auditor for ablation.
"""

from __future__ import annotations

import json
import re
from typing import Any, Optional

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
in db_probes and list the assumption in hypotheses_to_verify instead of presenting it as fact.
For every aggregated or counted question, state the counted unit, its key, the
denominator, and whether joining child rows can multiply that entity. Use a canonical entity key
only when the question says different/distinct entities or explicitly treats printings/reprints as
one; otherwise preserve the requested row/printing grain. For every known/missing/
recorded/valid phrase, state which observed values (NULL, zero, negative, empty string, placeholder)
mean missing and which are genuine values. Resolve output identity explicitly: a named entity asks
for its human-readable name unless an identifier is requested; IDs are for joining and tie-breaks.
Return one strict JSON object with these keys:
{
  "entities": ["..."],
  "filters": ["..."],
  "joins": ["..."],
  "aggregation_and_grain": ["..."],
  "grain_and_distinct": ["counted entity/key, denominator, join fan-out and DISTINCT decision"],
  "missing_and_conditional_logic": ["NULL/zero/empty/placeholder meaning and CASE/threshold boundaries"],
  "output_columns": ["..."],
  "order_and_tiebreak": ["..."],
  "null_and_format": ["..."],
  "ambiguities": ["..."],
  "hypotheses_to_verify": ["assumptions that need database evidence"],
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
            r"\b(for each|for every|one row per|a row per|broken down by|"
            r"grouped by|give (?:me )?each|give each|show each|list (?:them )?all|"
            r"list all|return all|give me all|several .*?tie|if .*?tie|"
            r"no ranking needed|one line for|of each|"
            r"(?:list|give|return|show|provide)\s+(?:me\s+)?(?:the\s+)?(?:top\s+)?"
            r"(?:\d+|one|two|three|four|five|six|seven|eight|nine|ten|"
            r"eleven|twelve|twenty|hundred)|"
            r"(?:list|give|return|show|provide|get).*?\bevery\b)\b",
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
        re.search(
            r"\b(known|valid|non-zero|non null|non-null|missing|"
            r"unrecorded|not recorded|unknown|no recorded|not actually recorded|"
            r"actually measured|actually on record|no [a-z_]+(?: [a-z_]+){0,2} listed)\b",
            ql,
        )
    )
    activity_measure_check = bool(
        re.search(r"\b(bought|purchased|used|consumed|consumption|active)\b", ql)
    )
    content_existence_check = bool(
        re.search(
            r"\b(translation|translated|rules? text|name rendered|full name|"
            r"description|written|recorded value|text value|publisher name|"
            r"real publishing compan|real compan|specific (?:account|bank|identifier|code|number)|"
            r"counter-?account|recipient (?:bank|account))\b",
            ql,
        )
    )
    identifier_existence_check = bool(
        re.search(
            r"\b(specific (?:account|bank|identifier|code|number)|counter-?account|"
            r"recipient (?:bank|account)|valid identifier)\b",
            ql,
        )
    )
    explicit_distinct_unit = bool(
        re.search(
            r"\b(different|distinct|all of (?:its|their) printings|"
            r"printings?/reprints?|reprints? (?:count|are).*same|"
            r"one and (?:the )?same (?:card|entity|person))\b",
            ql,
        )
    )
    per_entity_report_check = bool(
        re.search(
            r"\b(for each|for every|every client|every member|every event|"
            r"per client|per member|per event|per person|non-borrower)\b",
            ql,
        )
    )
    stored_total_check = bool(
        re.search(r"\btotal number of\b|\bhow many .* in (?:that|those) (?:set|sets)\b", ql)
    )
    preserve_recorded_format = bool(
        re.search(
            r"\b(without rounding|exactly as (?:it )?appears|as recorded|"
            r"recorded form|do not round|no rounding|original type|"
            r"case-sensitive|exact spelling)\b",
            ql,
        )
    )
    conditional_logic_check = bool(
        re.search(
            r"\b(not|except|excluding|strictly|exactly|tie|ties|"
            r"at least|at most|more than|less than|below|above|between)\b",
            ql,
        )
    )
    counted_noun_match = re.search(
        r"\b(?:how many|number of|count of)\s+(?:different\s+|distinct\s+)?"
        r"([a-z][a-z_-]{1,30})\b",
        ql,
    )
    counted_noun = counted_noun_match.group(1) if counted_noun_match else ""
    exclusive_quantifier_check = bool(
        re.search(
            r"\b(only (?:by|with|from|in)|no other|at least one .* (?:has|holds)|"
            r"not (?:published|owned|located|produced|assigned) by)\b",
            ql,
        )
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
        "content_existence_check": content_existence_check,
        "identifier_existence_check": identifier_existence_check,
        "explicit_distinct_unit": explicit_distinct_unit,
        "per_entity_report_check": per_entity_report_check,
        "stored_total_check": stored_total_check,
        "preserve_recorded_format": preserve_recorded_format,
        "conditional_logic_check": conditional_logic_check,
        "counted_noun": counted_noun,
        "exclusive_quantifier_check": exclusive_quantifier_check,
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
    elif contract["cardinality"] == "multi":
        lines.append(
            "- Return every matching group/entity/tied winner requested. Do not collapse to "
            "one scalar row or LIMIT 1; if the question says ties are each listed, an arbitrary "
            "single winner violates the contract."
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
            "- For known/missing/recorded/on-file semantics, do not equate presence automatically "
            "with IS NOT NULL or COUNT(column). Inspect NULL, zero, negative, empty-string and "
            "placeholder values. Empty text is not a recorded occurrence; zero/negative may be a "
            "missing sentinel. Exclude or include them only when observed data semantics support it."
        )
    if contract.get("activity_measure_check"):
        lines.append(
            "- When the question describes an activity (bought/used/active/consumed) and a numeric "
            "measure could encode no activity as zero or negative, inspect the column distribution "
            "with sqlite_peek or a small zero/negative count query; add a positive-activity "
            "predicate only when the observed values and column description support that interpretation."
        )
    if contract.get("content_existence_check"):
        lines.append(
            "- When the question asks whether a translation, rules text, name, description or "
            "other textual content exists, a language/foreign-data row alone is not sufficient. "
            "Inspect the requested text column and exclude NULL/empty/placeholder content when "
            "SQLite treats an empty string as present. This is content semantics, not an arbitrary "
            "extra NULL filter, and this specific rule overrides the generic avoid-unstated-NULL guidance."
        )
    if contract.get("identifier_existence_check"):
        lines.append(
            "- A predicate that identifies a specific partner account, recipient bank, code or "
            "number requires a real non-placeholder identifier. Inspect NULL, empty and zero/"
            "negative encodings and exclude values that cannot identify the requested entity."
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
    lines.append(
        "- When the question asks for a named entity (person, card, school, district, company, "
        "category, etc.) and does not request an identifier, return the human-readable name. "
        "Use IDs for joining, deduplication and deterministic tie-breaks."
    )
    if contract.get("explicit_distinct_unit"):
        lines.append(
            "- The question explicitly asks for different/distinct entities or says printings/"
            "reprints are one card. Use the canonical entity key (COUNT DISTINCT) and state which "
            "printings or child rows collapse into that unit."
        )
    if contract.get("counted_noun"):
        noun = contract["counted_noun"]
        lines.append(
            f"- The measure noun is explicitly '{noun}'. Verify that COUNT/SUM is over "
            f"'{noun}' at the canonical grain named by the question, not over a related entity "
            "or joined child rows."
        )
    if contract.get("exclusive_quantifier_check"):
        lines.append(
            "- This question contains exclusive/universal wording (only/no other/not). If it asks "
            "that all held items belong only to a group, use EXISTS for membership AND NOT EXISTS "
            "for exclusion of outsiders; a plain membership EXISTS is insufficient."
        )
    if contract.get("per_entity_report_check"):
        lines.append(
            "- In this per-entity report, an entity with no child rows normally has count=0 and "
            "total=0 (and the category assigned by the question), not SQL NULL; use LEFT JOIN with "
            "COALESCE unless the question explicitly asks for NULL."
        )
    if contract.get("preserve_recorded_format"):
        lines.append(
            "- Preserve the stored type/format of returned descriptive fields. Do not cast a "
            "stored text year/code to integer solely for ordering when the requested output is its "
            "recorded text form."
        )
    if contract.get("stored_total_check"):
        lines.append(
            "- The question explicitly requests a total count/size. If the owning entity exposes "
            "a stored total/size measure, verify whether it is authoritative instead of recounting "
            "child rows that may omit tokens or unlisted items."
        )
    if contract.get("conditional_logic_check") or contract.get("known_value_check"):
        lines.append(
            "- For conditional counts or comparisons, verify which side of each strict/inclusive "
            "threshold and which NULL/unknown values belong in each CASE branch. A negated predicate "
            "(<> / NOT IN) excludes NULL in SQL; decide explicitly whether that is intended."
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
    "grain_and_distinct",
    "missing_and_conditional_logic",
    "output_columns",
    "order_and_tiebreak",
    "null_and_format",
    "ambiguities",
    "hypotheses_to_verify",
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
        "and sample rows. Treat plan statements as hypotheses unless confirmed by database observations. "
        "Audit it against the Answer Contract and plan. A deterministic verifier will run before "
        "final_answer; if it finds an objective contract, plan, grain, or empty-result conflict, "
        "you will receive a V2 VERIFICATION FEEDBACK observation and may continue the same trajectory "
        "to repair it. Prefer a verified query over multiple unverified attempts."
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
        # A ROW_NUMBER ranking with an explicit secondary key is a valid
        # deterministic tie-break even when the outer query pivots the ranked
        # rows into one output row (and therefore has LIMIT 3 or no LIMIT 1).
        window_rank = bool(
            re.search(r"\brow_number\s*\(\s*\)\s+over\s*\(", sql_l)
            and _order_key_count(sql) >= 2
        )
        if not window_rank and (
            not re.search(r"\blimit\s+1\b", sql_l) or _order_key_count(sql) < 2
        ):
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


# --------------------------------------------------------------------------- v2.1
# Deterministic in-loop verifier helpers. These functions only report objective
# facts and evidence probes; they never rewrite SQL or read gold.


def schema_metadata(schema_text: str) -> dict[str, Any]:
    """Parse compact column-type/PK/FK metadata from M-Schema text."""
    meta: dict[str, Any] = {"tables": {}, "fks": []}
    chunks = re.split(r"(?=^# Table: )", schema_text or "", flags=re.M)
    for chunk in chunks:
        match = re.match(r"# Table:\s*([^\s|]+)", chunk)
        if not match:
            continue
        table = match.group(1).strip("`\"[]")
        pk_match = re.search(r"\[Table Summary\][^\n]*\bPK=([^;\n]+)", chunk)
        pks = []
        if pk_match:
            pks = [
                item.strip().strip("`\"[]")
                for item in pk_match.group(1).split(",")
                if item.strip()
            ]
        columns: set[str] = set()
        types: dict[str, str] = {}
        for line in chunk.splitlines():
            col_match = re.match(r"^  ([^:\n]+):\s*([A-Za-z0-9_]+)", line)
            if col_match:
                column = col_match.group(1).strip("`\"[]")
                columns.add(column)
                types[column.lower()] = col_match.group(2).upper()
        meta["tables"][table] = {"pk": pks, "columns": columns, "types": types}

    if "[Foreign Keys]" in (schema_text or ""):
        fk_section = (schema_text or "").split("[Foreign Keys]", 1)[1]
        for line in fk_section.splitlines():
            fk_match = re.match(
                r"^\s*([^\s.]+)\.([^\s=]+)\s*=\s*([^\s.]+)\.([^\s]+)",
                line,
            )
            if not fk_match:
                continue
            left_t, left_c, right_t, right_c = fk_match.groups()
            if left_t in meta["tables"] and right_t in meta["tables"]:
                meta["fks"].append(
                    {
                        "left_table": left_t,
                        "left_column": left_c.strip("`\"[]"),
                        "right_table": right_t,
                        "right_column": right_c.strip("`\"[]"),
                    }
                )
    return meta


def plan_literal_mismatches(
    plan: dict[str, Any] | None,
    sql: str,
) -> list[dict[str, Any]]:
    """Find quoted filter literals in the plan that do not appear in final SQL."""
    issues: list[dict[str, Any]] = []
    if not plan:
        return issues
    sql_l = (sql or "").lower()

    def singleton_word(word: str) -> str:
        word = word.lower()
        if word.endswith("ies") and len(word) > 3:
            return word[:-3] + "y"
        if word.endswith("s") and not word.endswith("ss") and len(word) > 3:
            return word[:-1]
        return word

    def normalized_text(text: str) -> str:
        return " ".join(singleton_word(token) for token in text.split())

    def literal_present(value: str) -> bool:
        value_l = value.strip().lower()
        if not value_l:
            return True
        if value_l in sql_l:
            return True
        if value_l.isdigit():
            stripped = value_l.lstrip("0") or "0"
            if re.search(rf"(?<!\d){re.escape(stripped)}(?!\d)", sql_l):
                return True
        sql_tokens = re.findall(r"[a-z0-9]+", sql_l)
        sql_norm = " ".join(singleton_word(token) for token in sql_tokens)
        value_norm = normalized_text(value_l)
        if value_norm and value_norm in sql_norm:
            return True
        return False

    for filter_text in plan.get("filters") or []:
        if not isinstance(filter_text, str):
            continue
        if not re.search(r"(?:=|\blike\b|\bilike\b|\bin\b)", filter_text, re.I):
            continue
        if re.search(
            r"\b(verify|confirm\w*|until|probe|likely|optional(?:ly)?|if|unless|"
            r"candidate|may|might|alternative|whether|do not add|treat|"
            r"interpret|consider|restrict|keep only|exclude|check|recommend|"
            r"only as)\b",
            filter_text,
            re.I,
        ):
            continue
        values = [
            value.strip()
            for value in re.findall(r"['\"]([^'\"]{1,120})['\"]", filter_text)
            if value.strip() and value.strip().lower() not in {"null", "none", "true", "false"}
        ]
        if not values:
            continue
        if any(literal_present(value) for value in values):
            continue
        issues.append(
            {
                "code": "plan_literal_missing",
                "values": values[:4],
                "filter": filter_text[:220],
                "message": (
                    "Plan filter references literal(s) "
                    + ", ".join(repr(value) for value in values[:4])
                    + " but final SQL does not contain them."
                ),
            }
        )
        if len(issues) >= 3:
            break
    return issues


def _sql_table_map(tree) -> tuple[list[str], dict[str, str]]:
    cte_names = {cte.alias_or_name for cte in tree.find_all(exp.CTE)}
    table_names: list[str] = []
    alias_to_table: dict[str, str] = {}
    for table in tree.find_all(exp.Table):
        name = table.name
        if not name or name in cte_names:
            continue
        if name not in table_names:
            table_names.append(name)
        alias = (table.alias_or_name or name).lower()
        alias_to_table[alias] = name
        alias_to_table[name.lower()] = name
    return table_names, alias_to_table


def join_amplification_probes(
    sql: str,
    schema_text: str,
) -> list[dict[str, Any]]:
    """Build read-only count probes for simple aggregate JOIN queries.

    Returns a pair of probe queries when a simple SELECT has:
    - at least one JOIN;
    - at least one non-DISTINCT aggregate;
    - a simple base table with a single PK.
    The caller executes the probes and compares joined rows vs distinct entities.
    """
    if not _HAS_SQLGLOT or not sql:
        return []
    try:
        tree = sqlglot.parse_one(sql, read="sqlite")
        if not isinstance(tree, exp.Select):
            return []
        if tree.args.get("with_") or tree.args.get("having"):
            return []
        joins = tree.args.get("joins") or []
        if not joins or len(joins) > 4:
            return []
        aggregates = list(tree.find_all(exp.AggFunc))
        if not aggregates:
            return []
        # Fan-out matters for AVG (which silently double-counts entities) and
        # raw COUNT(*). SUM(column)/COUNT(column) over a deliberately joined
        # child relation can be correct and produced false positives in
        # calibration, so do not use those as feedback signals.
        risky_aggregates = [
            agg
            for agg in aggregates
            if isinstance(agg, exp.Avg)
            or (
                isinstance(agg, exp.Count)
                and isinstance(agg.this, exp.Star)
            )
        ]
        if not risky_aggregates:
            return []
        from_clause = tree.args.get("from_")
        if not from_clause or not isinstance(from_clause.this, exp.Table):
            return []
        base_table = from_clause.this.name
        base_alias = from_clause.this.alias_or_name or base_table
        meta = schema_metadata(schema_text)
        table_meta = meta["tables"].get(base_table)
        if not table_meta or len(table_meta.get("pk") or []) != 1:
            return []
        pk = table_meta["pk"][0]

        joined = tree.copy()
        for key in ("group", "having", "order", "limit", "offset", "distinct"):
            if key in joined.args:
                joined.set(key, None)
        joined.set(
            "expressions",
            [exp.alias_(exp.Count(this=exp.Star()), "_joined_rows")],
        )
        entities = joined.copy()
        entities.set(
            "expressions",
            [
                exp.alias_(
                    exp.Count(
                        this=exp.Distinct(
                            expressions=[exp.column(pk, table=base_alias)]
                        )
                    ),
                    "_entity_rows",
                )
            ],
        )
        return [
            {
                "base_table": base_table,
                "base_alias": base_alias,
                "pk": pk,
                "joined_sql": joined.sql(dialect="sqlite"),
                "entity_sql": entities.sql(dialect="sqlite"),
            }
        ]
    except Exception:
        return []


def numeric_value_profile_probes(
    sql: str,
    schema_text: str,
    contract: dict[str, Any],
) -> list[dict[str, Any]]:
    """Profile NULL/zero/negative/positive counts for IS NOT NULL columns."""
    if not _HAS_SQLGLOT or not (
        contract.get("known_value_check") or contract.get("activity_measure_check")
    ):
        return []
    try:
        tree = sqlglot.parse_one(sql, read="sqlite")
        _, alias_map = _sql_table_map(tree)
        meta = schema_metadata(schema_text)
        targets: list[tuple[str, str]] = []
        for node in tree.walk():
            if not (
                isinstance(node, exp.Not)
                and isinstance(node.this, exp.Is)
                and isinstance(node.this.expression, exp.Null)
            ):
                continue
            column = node.this.this
            if not isinstance(column, exp.Column):
                continue
            table = alias_map.get((column.table or "").lower())
            if not table:
                matches = [
                    name
                    for name, info in meta["tables"].items()
                    if column.name in info["columns"]
                ]
                if len(matches) == 1:
                    table = matches[0]
            normalized_types = meta["tables"].get(table, {}).get("types") or {}
            column_type = normalized_types.get(column.name.lower(), "")
            is_numeric = any(
                token in column_type
                for token in ("INT", "REAL", "NUM", "FLOAT", "DOUBLE", "DECIMAL")
            )
            if table and is_numeric and (table, column.name) not in targets:
                targets.append((table, column.name))
            if len(targets) >= 2:
                break

        probes = []
        for table, column in targets:
            q_col = '"' + column.replace('"', '""') + '"'
            q_table = '"' + table.replace('"', '""') + '"'
            probe_sql = (
                "SELECT COUNT(*) AS total, "
                f"SUM(CASE WHEN {q_col} IS NULL THEN 1 ELSE 0 END) AS n_null, "
                f"SUM(CASE WHEN {q_col} = 0 THEN 1 ELSE 0 END) AS n_zero, "
                f"SUM(CASE WHEN {q_col} < 0 THEN 1 ELSE 0 END) AS n_neg, "
                f"SUM(CASE WHEN {q_col} > 0 THEN 1 ELSE 0 END) AS n_pos "
                f"FROM {q_table}"
            )
            probes.append(
                {
                    "table": table,
                    "column": column,
                    "sql": probe_sql,
                }
            )
        return probes
    except Exception:
        return []


def context_value_profile_probes(
    sql: str,
    schema_text: str,
    max_columns: int = 6,
) -> list[dict[str, Any]]:
    """Profile physical columns referenced by SQL for missing-value encodings.

    This is a v2.2 P1 probe. It reports counts; it does not decide that a value is
    invalid or rewrite SQL. The caller turns only high-risk conflicts into feedback.
    """
    if not _HAS_SQLGLOT or not sql:
        return []
    try:
        tree = sqlglot.parse_one(sql, read="sqlite")
        _, alias_map = _sql_table_map(tree)
        meta = schema_metadata(schema_text)
        targets: list[tuple[str, str, str]] = []
        for node in tree.find_all(exp.Column):
            column = node.name
            if not column or column == "*":
                continue
            table = alias_map.get((node.table or "").lower())
            if not table:
                matches = [
                    name
                    for name, info in meta["tables"].items()
                    if column in info["columns"]
                ]
                if len(matches) == 1:
                    table = matches[0]
            if not table:
                continue
            column_type = (meta["tables"].get(table, {}).get("types") or {}).get(
                column.lower(), ""
            )
            key = (table, column, column_type)
            if all((t, c) != (table, column) for t, c, _ in targets):
                targets.append(key)
            if len(targets) >= max_columns:
                break

        probes: list[dict[str, Any]] = []
        for table, column, column_type in targets:
            qcol = '"' + column.replace('"', '""') + '"'
            qtable = '"' + table.replace('"', '""') + '"'
            text_col = f"CAST({qcol} AS TEXT)"
            numeric_like = (
                f"{text_col} NOT GLOB '*[A-Za-z]*' AND {text_col} GLOB '*[0-9]*'"
            )
            probe_sql = (
                "SELECT COUNT(*) AS total, "
                f"SUM(CASE WHEN {qcol} IS NULL THEN 1 ELSE 0 END) AS n_null, "
                f"SUM(CASE WHEN {qcol} IS NOT NULL AND TRIM({text_col}) = '' "
                "THEN 1 ELSE 0 END) AS n_empty, "
                f"SUM(CASE WHEN {qcol} IS NOT NULL AND {numeric_like} "
                f"AND CAST({qcol} AS REAL) = 0 THEN 1 ELSE 0 END) AS n_num_zero, "
                f"SUM(CASE WHEN {qcol} IS NOT NULL AND {numeric_like} "
                f"AND CAST({qcol} AS REAL) < 0 THEN 1 ELSE 0 END) AS n_num_neg, "
                f"SUM(CASE WHEN {qcol} IS NOT NULL AND {numeric_like} "
                f"AND CAST({qcol} AS REAL) > 0 THEN 1 ELSE 0 END) AS n_num_pos, "
                f"SUM(CASE WHEN {qcol} IS NOT NULL AND UPPER(TRIM({text_col})) IN "
                "('-','N/A','NA','NULL','UNKNOWN','NONE','?') THEN 1 ELSE 0 END) "
                "AS n_placeholder, "
                f"COUNT(DISTINCT {qcol}) AS n_distinct "
                f"FROM {qtable}"
            )
            probes.append(
                {
                    "table": table,
                    "column": column,
                    "declared_type": column_type,
                    "sql": probe_sql,
                }
            )
        return probes
    except Exception:
        return []


def zero_cluster_probe(
    schema_text: str,
    table: str,
    target_column: str,
) -> Optional[dict[str, Any]]:
    """Test whether zero in target_column co-occurs with zero sibling measurements."""
    meta = schema_metadata(schema_text)
    info = meta["tables"].get(table) or {}
    types = info.get("types") or {}
    siblings = []
    for column, declared in types.items():
        if column == target_column.lower():
            continue
        if column == "id" or column.endswith("_id") or column.endswith("id"):
            continue
        if any(
            token in declared
            for token in ("INT", "REAL", "NUM", "FLOAT", "DOUBLE", "DECIMAL")
        ):
            siblings.append(column)
        if len(siblings) >= 3:
            break
    if not siblings:
        return None
    qtable = '"' + table.replace('"', '""') + '"'
    qtarget = '"' + target_column.replace('"', '""') + '"'
    sibling_refs = ['"' + name.replace('"', '""') + '"' for name in siblings]
    any_zero = " OR ".join(f"{name} = 0" for name in sibling_refs)
    sql = (
        "SELECT COUNT(*) AS total, "
        f"SUM(CASE WHEN {qtarget} = 0 THEN 1 ELSE 0 END) AS target_zero, "
        f"SUM(CASE WHEN {qtarget} = 0 AND ({any_zero}) THEN 1 ELSE 0 END) "
        "AS zero_with_sibling_zero, "
        f"SUM(CASE WHEN {qtarget} <> 0 AND ({any_zero}) THEN 1 ELSE 0 END) "
        "AS nonzero_with_sibling_zero "
        f"FROM {qtable}"
    )
    return {"table": table, "column": target_column, "siblings": siblings, "sql": sql}


def empty_result_probes(
    sql: str,
    max_conditions: int = 4,
) -> list[dict[str, Any]]:
    """Build count probes that remove or isolate each top-level WHERE conjunct."""
    if not _HAS_SQLGLOT or not sql:
        return []
    try:
        tree = sqlglot.parse_one(sql, read="sqlite")
        if not isinstance(tree, exp.Select):
            return []
        if tree.args.get("with_") or tree.args.get("having"):
            return []
        where = tree.args.get("where")
        if not where or where.this is None:
            return []

        def flatten_and(expr):
            if isinstance(expr, exp.And):
                return flatten_and(expr.this) + flatten_and(expr.expression)
            return [expr]

        conditions = flatten_and(where.this)
        if not conditions or len(conditions) > max_conditions:
            return []

        def build_count(predicate):
            probe = tree.copy()
            for key in ("group", "having", "order", "limit", "offset", "distinct"):
                if key in probe.args:
                    probe.set(key, None)
            probe.set(
                "expressions",
                [exp.alias_(exp.Count(this=exp.Star()), "_rows")],
            )
            if predicate is None:
                probe.set("where", None)
            else:
                probe.set("where", exp.Where(this=predicate.copy()))
            return probe.sql(dialect="sqlite")

        probes = []
        for index, condition in enumerate(conditions):
            remaining = [
                item.copy() for i, item in enumerate(conditions) if i != index
            ]
            combined = None
            for item in remaining:
                combined = item if combined is None else exp.And(
                    this=combined, expression=item
                )
            probes.append(
                {
                    "condition": condition.sql(dialect="sqlite")[:240],
                    "drop_sql": build_count(combined),
                    "only_sql": build_count(condition),
                }
            )
        return probes
    except Exception:
        return []


def schema_join_notes(sql: str, schema_text: str) -> list[str]:
    """Return soft facts about declared FK bridges that are present but not used."""
    if not _HAS_SQLGLOT or not sql:
        return []
    try:
        tree = sqlglot.parse_one(sql, read="sqlite")
        tables, _ = _sql_table_map(tree)
        if len(tables) < 2 or len(tables) > 6:
            return []
        meta = schema_metadata(schema_text)
        adjacency: dict[str, set[str]] = {}
        for fk in meta["fks"]:
            a, b = fk["left_table"], fk["right_table"]
            adjacency.setdefault(a, set()).add(b)
            adjacency.setdefault(b, set()).add(a)
        table_set = set(tables)
        notes: list[str] = []
        for i, left in enumerate(tables):
            for right in tables[i + 1:]:
                if right in adjacency.get(left, set()):
                    continue
                bridges = sorted(
                    (adjacency.get(left, set()) & adjacency.get(right, set()))
                    - {left, right}
                    - table_set
                )
                if bridges:
                    notes.append(
                        f"Schema declares no direct FK {left}–{right}, but bridge table(s) "
                        f"{', '.join(bridges[:2])} connect them; verify the join path."
                    )
                if len(notes) >= 2:
                    return notes
        return notes
    except Exception:
        return []
