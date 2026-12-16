#!/usr/bin/env python3
"""Schema Router v4: answer contracts, constraint repair, and stable adjudication.

Builds on Schema Router v3 while remaining Opus-only and gold-free during
inference. The new layers target failure modes that are not Schema-Router
problems:

1. Answer contract inference:
   - scalar/single-row cardinality;
   - yes/no output format;
   - no unstated IS NOT NULL filters;
   - deterministic tie-breaking for grouped top-1 questions;
   - first-name prefix matching against a full-name column;
   - entity-level distinct semantics for counts/proportions of named entities.
2. Value-pattern hypotheses for literal-name ambiguity.
3. Deterministic NULL-filter variants and Opus contract-repair candidates.
4. Judge-facing diagnostics and result-cluster deduplication.
5. A fixed adjudication rubric that does not depend on hidden gold.
"""

from __future__ import annotations

import argparse
import importlib.util
import json
import os
import re
import sys
from concurrent.futures import ThreadPoolExecutor, as_completed
from pathlib import Path
from typing import Any


MAX_REPAIR_ATTEMPTS_PER_QUESTION = 2
PACKAGE_DIR = Path(__file__).resolve().parent


def load_module(name: str, path: Path):
    spec = importlib.util.spec_from_file_location(name, path)
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    spec.loader.exec_module(module)
    return module


def normalized_sql(sql: str) -> str:
    return re.sub(r"\s+", " ", sql or "").strip().rstrip(";").lower()


def singular_word(token: str) -> str:
    token = token.lower()
    if len(token) > 3:
        if token.endswith("ies"):
            return token[:-3] + "y"
        if token.endswith(("ses", "xes", "zes", "ches", "shes")):
            return token[:-2]
        if token.endswith("s") and not token.endswith("ss"):
            return token[:-1]
    return token


def find_entity_table(
    question: str,
    required_tables: set[str],
) -> str | None:
    """Find the required table whose entity name appears earliest in question."""
    words = re.findall(r"[a-z0-9]+", question.lower())
    singular_words = [singular_word(word) for word in words]
    best: tuple[int, str] | None = None
    for table in sorted(required_tables):
        table_words = [
            singular_word(token)
            for token in re.findall(
                r"[a-z0-9]+",
                re.sub(r"([a-z0-9])([A-Z])", r"\1 \2", table).lower(),
            )
        ]
        if not table_words:
            continue
        for idx, word in enumerate(singular_words):
            if word in table_words:
                item = (idx, table)
                if best is None or item < best:
                    best = item
                break
    return None if best is None else best[1]


def find_count_entity_table(
    question: str,
    required_tables: set[str],
) -> str | None:
    """Resolve the entity being counted, not a table mentioned later in scope.

    For example, "How many elements are there for single bond molecules?"
    counts elements, not bonds. If the word after "how many" is a pronoun
    (e.g. "how many of them"), fall back to the subject before "how many".
    """
    ql = question.lower()
    match = re.search(
        r"\bhow many\s+(?:of\s+(?:the\s+)?)?([a-z0-9]+)",
        ql,
    )
    if not match:
        return None

    noun = singular_word(match.group(1))
    pronouns = {"them", "these", "those", "it", "they", "people", "ones"}

    def table_for_noun(value: str) -> str | None:
        for table in sorted(required_tables):
            table_words = {
                singular_word(token)
                for token in re.findall(
                    r"[a-z0-9]+",
                    re.sub(
                        r"([a-z0-9])([A-Z])",
                        r"\1 \2",
                        table,
                    ).lower(),
                )
            }
            if value in table_words:
                return table
        return None

    direct = table_for_noun(noun)
    if direct:
        return direct
    if noun not in pronouns:
        return None
    prefix = ql[: match.start()]
    return find_entity_table(prefix, required_tables)


def build_answer_contract(
    question: str,
    evidence: str,
    required_tables: set[str],
) -> dict[str, Any]:
    """Infer a gold-free answer contract from question and Evidence wording."""
    ql = question.lower()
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
    list_all = bool(re.search(r"\b(list out all|list all|all |each )\b", ql))
    singular_attribute = bool(
        re.search(r"\bwhat (?:was|is) (?:its|the [a-z_ ]+?)\b", ql)
    )

    if scalar:
        cardinality = "scalar"
    elif superlative or (singular_attribute and not list_all):
        cardinality = "one"
    elif list_all:
        cardinality = "multi"
    else:
        cardinality = "unknown"
    single_row_required = cardinality in {"scalar", "one"}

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
    avoid_unstated_null_filter = not null_filter_explicit

    deterministic_tiebreak = bool(single_row_required and superlative)

    row_unit_mentioned = bool(
        re.search(r"\b(records?|rows?|tests?|measurements?|events?|results?)\b", ql)
    )
    proportion_question = bool(
        re.search(r"\b(percentage|percent|proportion|share|rate)\b", ql)
    )
    count_question = bool(re.search(r"\b(how many|count|number of)\b", ql))
    entity_grain: dict[str, Any] | None = None
    if not row_unit_mentioned:
        if proportion_question:
            entity_table = find_entity_table(question, required_tables)
            entity_grain = {"table": entity_table, "mode": "proportion_distinct"}
        elif count_question:
            entity_table = find_count_entity_table(question, required_tables)
            entity_grain = {"table": entity_table, "mode": "count_distinct"}
        if entity_grain and not entity_grain.get("table"):
            entity_grain = None

    first_name_prefix = None
    match = re.search(
        r"\bfirst names? (?:is|are|=)\s+[\"']?([a-zA-Z][a-zA-Z'-]*)",
        question,
        flags=re.I,
    )
    if match:
        literal = match.group(1)
        # Explicit Evidence predicates override the prefix convention.
        if not (
            literal.lower() in el
            and re.search(r"(=|like|ilike)", el)
        ):
            first_name_prefix = literal

    return {
        "cardinality": cardinality,
        "single_row_required": single_row_required,
        "yes_no_output": yes_no_output,
        "null_filter_explicit": null_filter_explicit,
        "avoid_unstated_null_filter": avoid_unstated_null_filter,
        "deterministic_tiebreak": deterministic_tiebreak,
        "entity_grain": entity_grain,
        "first_name_prefix": first_name_prefix,
        "explicit_formula_in_evidence": bool(
            re.search(r"\b(sum|divide|case when|percentage)\b", el)
        ),
    }


def contract_text(contract: dict[str, Any]) -> str:
    lines = [
        f"- Answer cardinality: {contract['cardinality']}.",
        f"- Exactly one row required: {contract['single_row_required']}.",
        f"- Yes/no wording requested: {contract['yes_no_output']}.",
        f"- Avoid unstated NULL filters: {contract['avoid_unstated_null_filter']}.",
        f"- Deterministic tie-break required: {contract['deterministic_tiebreak']}.",
    ]
    if contract["single_row_required"]:
        lines.append(
            "- Return exactly one row. For a top-ranked or extreme-value entity, "
            "use an appropriate aggregate/ORDER BY/LIMIT 1 and a deterministic "
            "secondary tie-break on a unique key."
        )
    if contract["yes_no_output"]:
        lines.append(
            "- The yes/no sub-question must output lowercase 'yes' or 'no' using "
            "a CASE expression, not 0/1 or a raw flag."
        )
    if contract["avoid_unstated_null_filter"]:
        lines.append(
            "- Do not add IS NOT NULL or other filters not stated by the question "
            "or Evidence. Preserve SQLite's native NULL ordering."
        )
    entity_grain = contract.get("entity_grain")
    if entity_grain:
        lines.append(
            f"- The question's unit is the entity table {entity_grain['table']}. "
            "Use DISTINCT on its primary/entity ID when joining a one-to-many "
            "table, so joined rows do not multiply the entity count or ratio."
        )
    literal = contract.get("first_name_prefix")
    if literal:
        lines.append(
            f"- The first-name literal is '{literal}' and the schema only has a "
            f"full-name column. Use a leading prefix match LIKE '{literal}%' "
            "unless Evidence explicitly gives an equality/token-boundary rule."
        )
    lines.append(
        "- Return every measure/column explicitly requested by the question, "
        "in the order in which the question requests them."
    )
    return "\n".join(lines)


def infer_literal_hypotheses(
    schema,
    expanded_tables: set[str],
    required_tables: set[str],
    contract: dict[str, Any],
) -> list[dict[str, Any]]:
    literal = contract.get("first_name_prefix")
    if not literal:
        return []

    candidates: list[tuple[float, str]] = []
    literal_lower = literal.lower()
    for table in expanded_tables:
        info = schema.tables[table]
        for column, column_info in info.columns.items():
            col_l = column.lower()
            desc_l = column_info.description.lower()
            if "name" not in col_l and "name" not in desc_l:
                continue
            score = 0.0
            if "name" in col_l:
                score += 3.0
            if table in required_tables:
                score += 1.0
            if "full" in desc_l or "player" in desc_l or "person" in desc_l:
                score += 0.5
            if literal_lower in desc_l:
                score += 2.0
            candidates.append((score, f"{table}.{column}"))
    if not candidates:
        return []
    candidates.sort(key=lambda item: (-item[0], item[1]))
    target = candidates[0][1]
    return [
        {
            "kind": "value_pattern",
            "concept": "first_name_prefix_match",
            "candidate": target,
            "literal": literal,
            "rule": (
                f"You MUST match the first-name literal '{literal}' as a leading "
                f"prefix on {target}, using a pattern equivalent to "
                f"LIKE '{literal}%'. Do not add a required trailing space."
            ),
        },
        {
            "kind": "value_pattern",
            "concept": "first_name_token_boundary",
            "candidate": target,
            "literal": literal,
            "rule": (
                f"You MUST match the first-name literal '{literal}' only as a "
                f"complete leading token on {target}, using a pattern equivalent "
                f"to ({target} LIKE '{literal} %' OR {target} = '{literal}')."
            ),
        },
    ]


def extract_domain_values(observed: str) -> list[str]:
    """Extract observed low-cardinality domain values from M-Schema text."""
    match = re.search(r"Domain=\[(.*?)\]", observed or "")
    if not match:
        return []
    raw = match.group(1)
    quoted = re.findall(r"'([^']*)'|\"([^\"]*)\"", raw)
    if quoted:
        return [
            first if first else second
            for first, second in quoted
            if (first or second)
        ]
    return [
        item.strip().strip("'\"")
        for item in raw.split(",")
        if item.strip()
    ]


def infer_domain_hypotheses(
    r2,
    schema,
    question: str,
    expanded_tables: set[str],
    expanded_columns: set[tuple[str, str]],
    required_tables: set[str],
) -> list[dict[str, Any]]:
    """Find categorical Schema columns whose observed domain directly encodes
    a predicate word in the question.

    This is independent of Router recall. Example: question token "own" maps
    to observed domain values OWNER/DISPONENT in disp.type.
    """
    stopwords = set(r2.STOPWORDS)
    q_tokens = {
        token
        for token in re.findall(
            r"[a-z0-9]+",
            re.sub(r"([a-z0-9])([A-Z])", r"\1 \2", question).lower(),
        )
        if len(token) >= 3 and not token.isdigit() and token not in stopwords
    }
    generic_terms: set[str] = set()
    for table in required_tables:
        generic_terms |= {
            singular_word(token)
            for token in re.findall(
                r"[a-z0-9]+",
                re.sub(r"([a-z0-9])([A-Z])", r"\1 \2", table).lower(),
            )
        }
    specific_q = {
        singular_word(token): token
        for token in q_tokens
        if singular_word(token) not in generic_terms
    }
    if not specific_q:
        return []

    matches: list[dict[str, Any]] = []
    ql = question.lower()
    for table in sorted(expanded_tables):
        if table not in schema.tables:
            continue
        for column, column_info in schema.tables[table].columns.items():
            if (table, column) not in expanded_columns:
                continue
            values = extract_domain_values(column_info.observed)
            if not values or len(values) > 12:
                continue
            for value in values:
                value_tokens = {
                    singular_word(token)
                    for token in re.findall(r"[a-z0-9]+", value.lower())
                    if len(token) >= 2 and token not in stopwords
                }
                for q_singular, q_raw in specific_q.items():
                    for value_token in value_tokens:
                        score = 0.0
                        if q_singular == value_token:
                            score = 3.0
                        elif (
                            len(q_singular) >= 3
                            and len(value_token) >= 3
                            and (
                                value_token.startswith(q_singular)
                                or q_singular.startswith(value_token)
                            )
                            and abs(len(value_token) - len(q_singular)) <= 3
                        ):
                            score = 2.0
                        if score <= 0.0:
                            continue
                        negated = bool(
                            re.search(
                                rf"\b(?:not|never|no|without)\b.{{0,30}}\b{re.escape(q_raw)}\b",
                                ql,
                            )
                        )
                        matches.append(
                            {
                                "score": score,
                                "table": table,
                                "column": column,
                                "column_ref": f"{table}.{column}",
                                "question_token": q_raw,
                                "matched_value": value,
                                "all_values": values,
                                "negated": negated,
                            }
                        )

    matches.sort(
        key=lambda item: (
            -item["score"],
            0 if item["table"] in required_tables else 1,
            item["column_ref"],
        )
    )
    hypotheses: list[dict[str, Any]] = []
    seen_columns: set[str] = set()
    for match in matches:
        if match["column_ref"] in seen_columns:
            continue
        seen_columns.add(match["column_ref"])
        operator = "!=" if match["negated"] else "="
        value = match["matched_value"]
        rule = (
            f"You MUST use {match['column_ref']} as the direct categorical "
            f"encoding for the question predicate '{match['question_token']}'. "
            f"Its observed domain is {match['all_values']}. Represent the "
            f"{'negated ' if match['negated'] else ''}predicate with "
            f"{match['column_ref']} {operator} '{value}' instead of replacing "
            "this categorical semantics with only a multi-table absence check."
        )
        hypotheses.append(
            {
                "kind": "domain_value",
                "concept": "categorical_domain_match",
                "candidate": match["column_ref"],
                "question_token": match["question_token"],
                "domain_values": match["all_values"],
                "matched_value": value,
                "negated": match["negated"],
                "rule": rule,
            }
        )
        if len(hypotheses) >= 2:
            break
    return hypotheses


def merge_forced_hypotheses(
    base_forced: list[dict[str, Any]],
    literal_forced: list[dict[str, Any]],
    max_hypotheses: int = 6,
) -> list[dict[str, Any]]:
    bridges = [item for item in base_forced if item.get("kind") == "bridge"]
    others = [item for item in base_forced if item.get("kind") != "bridge"]
    merged: list[dict[str, Any]] = []
    seen: set[tuple[str, str]] = set()
    for item in bridges + literal_forced + others:
        key = (str(item.get("kind")), str(item.get("candidate")))
        if key in seen:
            continue
        seen.add(key)
        merged.append(item)
        if len(merged) >= max_hypotheses:
            break
    return merged


def make_sql_system(base_system: str, forced: bool = False) -> str:
    forced_rule = (
        "Follow the forced semantic hypothesis literally; do not silently "
        "replace its designated column, pattern, or join path.\n"
        if forced
        else ""
    )
    return (
        base_system
        + "\n"
        + forced_rule
        + "Follow the supplied Answer Contract. Do not add filters that the "
        "question or Evidence did not require. For singular top-rank questions, "
        "return exactly one row with deterministic ordering. For yes/no "
        "questions, output lowercase 'yes' or 'no'. For proportions or counts "
        "of named entities joined to one-to-many tables, preserve entity grain "
        "with DISTINCT entity IDs. Include every requested measure and output "
        "column.\n"
    )


def make_standard_prompt(
    question: dict[str, Any],
    schema_text: str,
    contract: dict[str, Any],
) -> str:
    return (
        f"Question:\n{question['question']}\n\n"
        f"Evidence:\n{question.get('evidence') or ''}\n\n"
        f"Schema:\n{schema_text}\n\n"
        f"ANSWER CONTRACT:\n{contract_text(contract)}"
    )


def make_forced_prompt_v4(
    question: dict[str, Any],
    schema_text: str,
    contract: dict[str, Any],
    hypothesis: dict[str, Any],
) -> str:
    return (
        f"Question:\n{question['question']}\n\n"
        f"Evidence:\n{question.get('evidence') or ''}\n\n"
        f"Schema:\n{schema_text}\n\n"
        f"ANSWER CONTRACT:\n{contract_text(contract)}\n\n"
        f"FORCED HYPOTHESIS:\n"
        f"Type: {hypothesis['kind']}\n"
        f"Concept: {hypothesis['concept']}\n"
        f"Candidate: {hypothesis['candidate']}\n"
        f"Rule: {hypothesis['rule']}\n"
        "You may add required columns/tables for a complete query, but the "
        "designated candidate/path must govern the interpretation."
    )


def remove_unstated_is_not_null(r2, sql: str) -> str | None:
    """Remove top-level AND conjuncts of the form `<expr> IS NOT NULL`."""
    if not sql or not re.search(r"\bis\s+not\s+null\b", sql, flags=re.I):
        return None
    try:
        tree = r2.sqlglot.parse_one(sql, read="sqlite")
    except Exception:
        return None

    exp = r2.sqlglot.exp
    changed = False

    def is_not_null(node) -> bool:
        return (
            isinstance(node, exp.Not)
            and isinstance(node.this, exp.Is)
            and isinstance(node.this.expression, exp.Null)
        )

    def strip(node):
        nonlocal changed
        if isinstance(node, exp.And):
            left = strip(node.this)
            right = strip(node.expression)
            if left is None and right is None:
                return None
            if left is None:
                return right
            if right is None:
                return left
            node.set("this", left)
            node.set("expression", right)
            return node
        if is_not_null(node):
            changed = True
            return None
        return node

    for where in list(tree.find_all(exp.Where)):
        new_expr = strip(where.this)
        if new_expr is None:
            where.set("this", exp.true())
        elif new_expr is not where.this:
            where.set("this", new_expr)

    if not changed:
        return None
    result = tree.sql(dialect="sqlite")
    return r2.clean_sql(result)


def order_by_expression_count(r2, sql: str) -> int:
    try:
        tree = r2.sqlglot.parse_one(sql, read="sqlite")
    except Exception:
        return 0
    order = tree.args.get("order")
    if not order:
        return 0
    return len(order.expressions or [])


def diagnose_candidate(
    r2,
    candidate: dict[str, Any],
    contract: dict[str, Any],
) -> dict[str, Any]:
    sql = candidate.get("sql") or ""
    execution = candidate.get("execution") or {}
    ok = bool(execution.get("ok"))
    row_count = execution.get("row_count")
    sql_lower = sql.lower()

    cardinality_ok = True
    cardinality_overproduction = False
    if contract["single_row_required"]:
        cardinality_ok = bool(ok and row_count == 1)
        cardinality_overproduction = bool(ok and row_count is not None and row_count > 1)

    yes_no_ok = True
    if contract["yes_no_output"]:
        yes_no_ok = False
        if ok:
            for row in execution.get("rows") or []:
                for value in row:
                    if str(value).strip().lower() in {"yes", "no"}:
                        yes_no_ok = True
                        break
                if yes_no_ok:
                    break

    unstated_null_filter = bool(
        contract["avoid_unstated_null_filter"]
        and re.search(r"\bis\s+not\s+null\b", sql_lower)
    )
    has_group_by = bool(re.search(r"\bgroup\s+by\b", sql_lower))
    has_limit_one = bool(re.search(r"\blimit\s+1\b", sql_lower))
    order_keys = order_by_expression_count(r2, sql)

    deterministic_tiebreak_ok = True
    if contract["deterministic_tiebreak"] and has_group_by:
        deterministic_tiebreak_ok = bool(has_limit_one and order_keys >= 2)

    violations: list[str] = []
    if cardinality_overproduction:
        violations.append("cardinality_overproduction")
    elif contract["single_row_required"] and ok and row_count != 1:
        violations.append("cardinality_not_one")
    if not yes_no_ok:
        violations.append("yes_no_output_missing")
    if unstated_null_filter:
        violations.append("unstated_null_filter")
    if not deterministic_tiebreak_ok:
        violations.append("deterministic_tiebreak_missing")
    if not ok:
        violations.append("execution_error")

    return {
        "ok": ok,
        "row_count": row_count,
        "cardinality_ok": cardinality_ok,
        "cardinality_overproduction": cardinality_overproduction,
        "yes_no_ok": yes_no_ok,
        "unstated_null_filter": unstated_null_filter,
        "has_group_by": has_group_by,
        "has_limit_one": has_limit_one,
        "order_by_expression_count": order_keys,
        "deterministic_tiebreak_ok": deterministic_tiebreak_ok,
        "violations": violations,
        "violation_count": len(violations),
    }


def violation_count(candidate: dict[str, Any]) -> int:
    return int(candidate.get("diagnostics", {}).get("violation_count", 0))


def select_repair_targets(
    candidates: list[dict[str, Any]],
    contract: dict[str, Any],
) -> list[tuple[dict[str, Any], list[str]]]:
    """Select at most two high-value repair targets."""
    targets: list[tuple[dict[str, Any], list[str]]] = []
    seen_sql: set[str] = set()

    def repair_reasons(candidate: dict[str, Any]) -> list[str]:
        violations = candidate.get("diagnostics", {}).get("violations", [])
        return [
            item for item in violations if item != "execution_error"
        ]

    def add(candidate: dict[str, Any], reasons: list[str]) -> None:
        norm = normalized_sql(candidate.get("sql") or "")
        if not norm or norm in seen_sql:
            return
        seen_sql.add(norm)
        targets.append((candidate, reasons))

    # Card generation overproduction is always worth repairing because it
    # changes row semantics rather than just formatting.
    for candidate in candidates:
        diagnostics = candidate.get("diagnostics", {})
        if diagnostics.get("cardinality_overproduction"):
            add(candidate, repair_reasons(candidate))
            if len(targets) >= 2:
                return targets

    if contract["yes_no_output"] and not any(
        c.get("diagnostics", {}).get("yes_no_ok") for c in candidates
    ):
        ranked = sorted(
            candidates,
            key=lambda c: (
                violation_count(c),
                0 if c.get("tag") in {"expanded", "minimal"} else 1,
                c.get("candidate_id", ""),
            ),
        )
        for candidate in ranked:
            diagnostics = candidate.get("diagnostics", {})
            if not diagnostics.get("ok") or diagnostics.get("row_count") != 1:
                continue
            add(candidate, repair_reasons(candidate))
            if len(targets) >= 2:
                return targets

    if contract["deterministic_tiebreak"] and not any(
        c.get("diagnostics", {}).get("deterministic_tiebreak_ok")
        and c.get("diagnostics", {}).get("ok")
        for c in candidates
    ):
        ranked = sorted(
            candidates,
            key=lambda c: (
                violation_count(c),
                c.get("candidate_id", ""),
            ),
        )
        for candidate in ranked:
            diagnostics = candidate.get("diagnostics", {})
            if not diagnostics.get("ok") or diagnostics.get("row_count") != 1:
                continue
            add(candidate, repair_reasons(candidate))
            if len(targets) >= 2:
                return targets
    return targets[:MAX_REPAIR_ATTEMPTS_PER_QUESTION]


def make_repair_prompt(
    question: dict[str, Any],
    schema_text: str,
    contract: dict[str, Any],
    candidate: dict[str, Any],
    reasons: list[str],
) -> str:
    execution = candidate.get("execution") or {}
    sample_rows = [
        list(row) for row in (execution.get("rows") or [])[:5]
    ]
    return (
        f"Question:\n{question['question']}\n\n"
        f"Evidence:\n{question.get('evidence') or ''}\n\n"
        f"Schema:\n{schema_text}\n\n"
        f"ANSWER CONTRACT:\n{contract_text(contract)}\n\n"
        f"Original SQL:\n{candidate['sql']}\n\n"
        f"Execution diagnostics:\n"
        f"row_count={execution.get('row_count')}; "
        f"columns={execution.get('columns')}; "
        f"sample_rows={json.dumps(sample_rows, ensure_ascii=False)}\n"
        f"Violations to fix: {', '.join(reasons)}\n\n"
        "Repair the SQL while preserving its semantic interpretation. Fix all "
        "listed contract violations. For cardinality overproduction, add the "
        "needed grouping/aggregation, deterministic ORDER BY, and LIMIT 1 so "
        "exactly one row is returned. For missing yes/no output, convert the "
        "target condition to lowercase 'yes'/'no'. For missing tie-break, keep "
        "the primary ranking and add a deterministic unique-key secondary sort. "
        "Return exactly one complete executable SQLite SELECT or WITH statement."
    )


def choose_cluster_representative(
    candidates: list[dict[str, Any]],
) -> dict[str, Any]:
    tag_priority = {
        "expanded": 0,
        "minimal": 1,
        "contract_repair": 2,
        "null_contract_variant": 3,
        "forced": 4,
    }
    return min(
        candidates,
        key=lambda c: (
            violation_count(c),
            tag_priority.get(str(c.get("tag")), 9),
            str(c.get("candidate_id")),
        ),
    )


def build_result_clusters(
    candidates: list[dict[str, Any]],
) -> list[dict[str, Any]]:
    """Group candidates by execution result so judge sees each answer once."""
    valid = [
        candidate
        for candidate in candidates
        if candidate.get("execution", {}).get("ok")
        and candidate.get("result_signature")
    ]
    pool = valid if valid else candidates
    grouped: dict[str, list[dict[str, Any]]] = {}
    for candidate in pool:
        signature = candidate.get("result_signature")
        key = signature if signature else f"invalid:{candidate.get('candidate_id')}"
        grouped.setdefault(key, []).append(candidate)

    clusters: list[dict[str, Any]] = []
    for key, members in grouped.items():
        representative = choose_cluster_representative(members)
        clusters.append(
            {
                "cluster_signature": key,
                "representative": representative,
                "members": members,
            }
        )
    clusters.sort(
        key=lambda item: (
            violation_count(item["representative"]),
            item["representative"].get("candidate_id", ""),
        )
    )
    return clusters


JUDGE_SYSTEM_V4 = """You are an impartial BIRD SQL adjudicator.
Use only the question, Evidence, Full M-Schema, Answer Contract, and candidate
SQL/execution diagnostics. Never assume hidden gold.

Apply this decision order:
1. Follow the Answer Contract: row cardinality, requested output measures and
   columns, yes/no formatting, no unstated NULL filters, and deterministic
   tie-breaking.
2. Follow explicit Evidence predicates/formulas, with this exception: when the
   question asks for a proportion or count of a named entity and a row-level
   formula would multiply one-to-many joined rows, use entity-level DISTINCT
   semantics unless Evidence explicitly says rows/records/tests/events.
3. When the question refers to a canonical entity table, prefer joining through
   that entity/parent table along declared FKs. Unmatched child rows are not
   members of the named entity.
4. When a question supplies a first name and the schema has only a full-name
   column, prefer a leading-prefix match unless Evidence explicitly defines
   exact token boundaries.
5. Unless the question or Evidence requires non-null values, preserve SQLite's
   native NULL ordering; candidates with extra IS NOT NULL filters are penalized.
6. Prefer a direct schema mapping over an inferred business rule: when a
   column's name, description, or observed low-cardinality domain directly
   expresses the predicate in the question (for example OWNER/DISPONENT for
   "own", or isPromo for "promotional"), prefer that direct mapping over a
   multi-join absence interpretation unless explicit Evidence overrides it.
7. When a schema column description directly matches the question phrase,
   prefer it over a semantically similar column elsewhere.
8. Among candidates satisfying the same semantics, prefer the one with fewer
   unstated assumptions and violations.

Return strict JSON only with keys selected_candidate_id, reason, confidence."""


REPAIR_SYSTEM_V4 = """You are a SQL repair specialist for BIRD Text-to-SQL.
Use only the supplied question, Evidence, schema, contract, original SQL, and
execution diagnostics. Never assume hidden gold. Return exactly one complete
executable SQLite SELECT or WITH statement. No markdown, no explanation."""


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument(
        "--indices",
        default="130,349,602,1061,1113,1243,1287,259,81,908",
    )
    parser.add_argument(
        "--output",
        default=str(PACKAGE_DIR / "runs" / "schema_router_v4_results.jsonl"),
    )
    parser.add_argument("--workers", type=int, default=2)
    parser.add_argument(
        "--router-code",
        default=str(PACKAGE_DIR / "schema_router_v2_experiment.py"),
    )
    parser.add_argument(
        "--v3-code",
        default=str(PACKAGE_DIR / "schema_router_v3_opus_only.py"),
    )
    parser.add_argument(
        "--dev",
        default=os.environ.get(
            "BIRD_DEV_PATH", str(PACKAGE_DIR / "data" / "dev.json")
        ),
    )
    parser.add_argument(
        "--cleaned",
        default=os.environ.get(
            "BIRD_CLEANED_DEV_PATH",
            str(PACKAGE_DIR / "data" / "dev_20251106.json"),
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

    r2 = load_module("schema_router_v2", Path(args.router_code))
    r3 = load_module("schema_router_v3", Path(args.v3_code))
    indices = [int(item) for item in args.indices.split(",") if item.strip()]
    dev_path = Path(args.dev)
    cleaned_path = Path(args.cleaned)
    mschema_root = Path(args.mschema_root)
    db_root = Path(args.db_root)
    questions = json.loads(dev_path.read_text(encoding="utf-8"))
    cleaned = json.loads(cleaned_path.read_text(encoding="utf-8"))
    experiment = r2.Experiment(dev_path, mschema_root, db_root)
    output = Path(args.output)
    output.write_text("", encoding="utf-8")

    standard_system = make_sql_system(r2.SQL_SYSTEM, forced=False)
    forced_system = make_sql_system(
        r3.FORCED_SQL_SYSTEM, forced=True
    )

    def call_opus(
        system_prompt: str,
        user_prompt: str,
        max_tokens: int,
    ) -> tuple[str, dict[str, Any]]:
        response = experiment.openrouter.chat.completions.create(
            model="anthropic/claude-opus-5.5",
            messages=[
                {"role": "system", "content": system_prompt},
                {"role": "user", "content": user_prompt},
            ],
            max_tokens=max_tokens,
            temperature=0.0,
            extra_body={
                "provider": {
                    "order": ["anthropic", "google-vertex"],
                    "allow_fallbacks": False,
                },
                "usage": {"include": True},
            },
        )
        usage = (
            response.usage.model_dump()
            if hasattr(response.usage, "model_dump")
            else dict(response.usage)
        )
        return response.choices[0].message.content or "", usage

    def generate_one(
        system_prompt: str,
        user_prompt: str,
        max_tokens: int = 1900,
    ) -> tuple[str, dict[str, Any]]:
        last_error = ""
        for _ in range(2):
            try:
                raw, usage = call_opus(system_prompt, user_prompt, max_tokens)
                sql = r3.extract_sql_v3(r2, raw)
                if sql:
                    return sql, usage
                last_error = "empty_sql"
            except Exception as exc:
                last_error = f"{type(exc).__name__}: {exc}"[:300]
        return "", {"retry_error": last_error}

    def run_router(question: dict[str, Any], full_text: str, schema):
        last_error = ""
        usages = []
        for _ in range(3):
            try:
                raw, usage = call_opus(
                    r2.ROUTER_SYSTEM,
                    (
                        f"Question:\n{question['question']}\n\n"
                        f"Evidence:\n{question.get('evidence') or ''}\n\n"
                        f"Full M-Schema:\n{full_text}"
                    ),
                    2600,
                )
                usages.append(usage)
                obj = r2.parse_json_object(raw)
                return r2.normalize_router_output(obj, schema), usages
            except Exception as exc:
                last_error = f"{type(exc).__name__}: {exc}"[:300]
        raise RuntimeError(f"router_failed: {last_error}")

    def execute_candidate(
        candidate: dict[str, Any],
        db_path: Path,
        contract: dict[str, Any],
    ) -> dict[str, Any]:
        execution = r2.execute_sql(candidate.get("sql") or "", db_path)
        candidate = {
            **candidate,
            "execution": execution,
            "result_signature": r2.result_signature(execution),
        }
        candidate["diagnostics"] = diagnose_candidate(
            r2, candidate, contract
        )
        return candidate

    def run_index(index: int) -> dict[str, Any]:
        question = questions[index]
        db_id = question["db_id"]
        full_text = (mschema_root / f"{db_id}.txt").read_text(encoding="utf-8")
        schema = r2.parse_schema(full_text)
        db_path = db_root / db_id / f"{db_id}.sqlite"

        router, router_usages = run_router(question, full_text, schema)
        required_tables = set(router["required_tables"])
        required_columns = {
            tuple(item.split(".", 1)) for item in router["required_columns"]
        }
        required_columns = r2.close_required_keys(
            schema, required_tables, required_columns
        )
        minimal_bridges, minimal_bridge_columns = r2.fk_closure(
            schema, required_tables
        )
        minimal_tables = required_tables | minimal_bridges
        minimal_columns = r2.close_required_keys(
            schema,
            minimal_tables,
            required_columns | minimal_bridge_columns,
        )
        minimal_schema = r2.render_filtered(
            schema, minimal_tables, minimal_columns, "Minimal"
        )

        expansion = r3.expand_for_question_v3(
            r2,
            schema,
            question["question"],
            question.get("evidence") or "",
            required_tables,
            required_columns,
            router["ambiguity_candidates"],
        )
        expanded_tables = expansion["tables"]
        expanded_columns = expansion["columns"]
        expanded_schema = r2.render_filtered(
            schema, expanded_tables, expanded_columns, "Expanded"
        )

        contract = build_answer_contract(
            question["question"],
            question.get("evidence") or "",
            required_tables,
        )
        base_forced = r3.choose_forced_hypotheses(
            expansion["selected_ambiguity_groups"],
            expansion["bridge_paths"],
            expanded_tables,
            required_tables,
        )
        literal_forced = infer_literal_hypotheses(
            schema,
            expanded_tables,
            required_tables,
            contract,
        )
        domain_forced = infer_domain_hypotheses(
            r2,
            schema,
            question["question"],
            expanded_tables,
            expanded_columns,
            required_tables,
        )
        forced = merge_forced_hypotheses(
            base_forced,
            domain_forced + literal_forced,
        )

        jobs: list[dict[str, Any]] = [
            {
                "candidate_id": "A",
                "tag": "expanded",
                "system": standard_system,
                "prompt": make_standard_prompt(
                    question, expanded_schema, contract
                ),
                "hypothesis": None,
            }
        ]
        if (
            minimal_tables != expanded_tables
            or minimal_columns != expanded_columns
        ):
            jobs.append(
                {
                    "candidate_id": "B",
                    "tag": "minimal",
                    "system": standard_system,
                    "prompt": make_standard_prompt(
                        question, minimal_schema, contract
                    ),
                    "hypothesis": None,
                }
            )
        for number, hypothesis in enumerate(forced, start=1):
            jobs.append(
                {
                    "candidate_id": f"F{number}",
                    "tag": "forced",
                    "system": forced_system,
                    "prompt": make_forced_prompt_v4(
                        question,
                        expanded_schema,
                        contract,
                        hypothesis,
                    ),
                    "hypothesis": hypothesis,
                }
            )

        generated: dict[str, tuple[str, dict[str, Any]]] = {}
        with ThreadPoolExecutor(max_workers=min(4, len(jobs))) as pool:
            futures = {
                pool.submit(
                    generate_one,
                    job["system"],
                    job["prompt"],
                    1900,
                ): job
                for job in jobs
            }
            for future in as_completed(futures):
                job = futures[future]
                generated[job["candidate_id"]] = future.result()

        candidates: list[dict[str, Any]] = []
        for job in jobs:
            sql, usage = generated[job["candidate_id"]]
            candidate = {
                "candidate_id": job["candidate_id"],
                "tag": job["tag"],
                "model": "opus",
                "sql": sql,
                "usage": usage,
                "hypothesis": job["hypothesis"],
                "source_candidate_id": None,
                "repair_reasons": [],
            }
            candidates.append(execute_candidate(candidate, db_path, contract))

        # Deterministic conservative variants: remove unstated IS NOT NULL
        # filters so the judge can compare the benchmark-native NULL ordering.
        initial_count = len(candidates)
        existing_sql = {
            normalized_sql(c["sql"]) for c in candidates if c.get("sql")
        }
        null_variant_count = 0
        if contract["avoid_unstated_null_filter"]:
            for candidate in list(candidates):
                variant_sql = remove_unstated_is_not_null(
                    r2, candidate.get("sql") or ""
                )
                if not variant_sql:
                    continue
                norm = normalized_sql(variant_sql)
                if norm in existing_sql:
                    continue
                existing_sql.add(norm)
                null_variant_count += 1
                variant = {
                    "candidate_id": f"N{null_variant_count}",
                    "tag": "null_contract_variant",
                    "model": "deterministic",
                    "sql": variant_sql,
                    "usage": {},
                    "hypothesis": None,
                    "source_candidate_id": candidate["candidate_id"],
                    "repair_reasons": ["removed_unstated_is_not_null"],
                }
                candidates.append(
                    execute_candidate(variant, db_path, contract)
                )

        # Opus contract-repair pass for high-value violations.
        repair_targets = select_repair_targets(candidates, contract)
        repair_count = 0
        if repair_targets:
            repair_results: dict[str, tuple[str, dict[str, Any]]] = {}
            with ThreadPoolExecutor(
                max_workers=min(2, len(repair_targets))
            ) as pool:
                futures = {}
                for candidate, reasons in repair_targets:
                    prompt = make_repair_prompt(
                        question,
                        expanded_schema,
                        contract,
                        candidate,
                        reasons,
                    )
                    futures[
                        pool.submit(
                            generate_one,
                            REPAIR_SYSTEM_V4,
                            prompt,
                            1900,
                        )
                    ] = (candidate["candidate_id"], reasons)
                for future in as_completed(futures):
                    source_id, reasons = futures[future]
                    repair_results[source_id] = future.result()

            for candidate, reasons in repair_targets:
                sql, usage = repair_results[candidate["candidate_id"]]
                norm = normalized_sql(sql)
                if not sql or norm in existing_sql:
                    continue
                existing_sql.add(norm)
                repair_count += 1
                repaired = {
                    "candidate_id": f"R{repair_count}",
                    "tag": "contract_repair",
                    "model": "opus",
                    "sql": sql,
                    "usage": usage,
                    "hypothesis": None,
                    "source_candidate_id": candidate["candidate_id"],
                    "repair_reasons": reasons,
                }
                candidates.append(
                    execute_candidate(repaired, db_path, contract)
                )

        old_gold = r2.execute_sql(question["SQL"], db_path)
        cleaned_question = next(
            (
                item
                for item in cleaned
                if item.get("question") == question["question"]
                and item.get("db_id") == db_id
            ),
            None,
        )
        cleaned_gold = (
            r2.execute_sql(cleaned_question["SQL"], db_path)
            if cleaned_question
            else {
                "ok": False,
                "columns": [],
                "rows": [],
                "error": "missing_cleaned_gold",
            }
        )

        clusters = build_result_clusters(candidates)
        cluster_aliases: dict[str, str] = {}
        blind = []
        for number, cluster in enumerate(clusters, start=1):
            alias = f"C{number}"
            representative = cluster["representative"]
            cluster_aliases[alias] = representative["candidate_id"]
            execution = representative["execution"]
            blind.append(
                {
                    "candidate_id": alias,
                    "sql": representative["sql"],
                    "execution": {
                        "ok": execution.get("ok"),
                        "columns": execution.get("columns"),
                        "row_count": execution.get("row_count"),
                        "sample_rows": [
                            list(row)
                            for row in (execution.get("rows") or [])[:20]
                        ],
                        "sample_truncated": bool(
                            (execution.get("row_count") or 0) > 20
                        ),
                        "error": execution.get("error", ""),
                        "result_signature": representative[
                            "result_signature"
                        ],
                    },
                    "contract_diagnostics": representative["diagnostics"],
                    "member_candidates": [
                        member["candidate_id"]
                        for member in cluster["members"]
                    ],
                }
            )

        judge_user = (
            f"Question:\n{question['question']}\n\n"
            f"Evidence:\n{question.get('evidence') or ''}\n\n"
            f"Full M-Schema:\n{full_text}\n\n"
            f"ANSWER CONTRACT:\n{contract_text(contract)}\n\n"
            f"Result clusters (identical execution results are collapsed):\n"
            f"{json.dumps(blind, ensure_ascii=False, indent=2)}"
        )
        judge_raw, judge_usage = call_opus(
            JUDGE_SYSTEM_V4, judge_user, 2600
        )
        try:
            judge = r2.parse_json_object(judge_raw)
            judge_parse_ok = True
        except Exception as exc:
            judge = {
                "selected_candidate_id": None,
                "reason": "parse_error",
                "error": str(exc),
            }
            judge_parse_ok = False

        judge_alias = judge.get("selected_candidate_id")
        selected_internal_id = cluster_aliases.get(judge_alias)
        chosen = next(
            (
                candidate
                for candidate in candidates
                if candidate["candidate_id"] == selected_internal_id
            ),
            None,
        )

        cluster_gold_old = [
            cluster["representative"]["candidate_id"]
            for cluster in clusters
            if r2.same_result(cluster["representative"]["execution"], old_gold)
        ]
        cluster_gold_clean = [
            cluster["representative"]["candidate_id"]
            for cluster in clusters
            if r2.same_result(
                cluster["representative"]["execution"], cleaned_gold
            )
        ]

        return {
            "index": index,
            "db_id": db_id,
            "difficulty": question.get("difficulty"),
            "question": question["question"],
            "evidence": question.get("evidence") or "",
            "router": router,
            "router_usage": router_usages,
            "answer_contract": contract,
            "answer_contract_text": contract_text(contract),
            "expansion": {
                **expansion,
                "tables": sorted(expansion["tables"]),
                "columns": sorted(
                    f"{table}.{column}"
                    for table, column in expansion["columns"]
                ),
            },
            "minimal_tables": sorted(minimal_tables),
            "minimal_columns": sorted(
                f"{table}.{column}" for table, column in minimal_columns
            ),
            "expanded_tables": sorted(expanded_tables),
            "expanded_columns": sorted(
                f"{table}.{column}" for table, column in expanded_columns
            ),
            "full_chars": len(full_text),
            "minimal_chars": len(minimal_schema),
            "expanded_chars": len(expanded_schema),
            "forced_hypotheses": forced,
            "initial_candidate_count": initial_count,
            "null_variant_count": null_variant_count,
            "repair_count": repair_count,
            "candidates": candidates,
            "result_cluster_count": len(clusters),
            "unique_result_signatures": len(
                {
                    candidate["result_signature"]
                    for candidate in candidates
                    if candidate["result_signature"]
                }
            ),
            "old_any_correct": [
                candidate["candidate_id"]
                for candidate in candidates
                if r2.same_result(candidate["execution"], old_gold)
            ],
            "cleaned_any_correct": [
                candidate["candidate_id"]
                for candidate in candidates
                if r2.same_result(candidate["execution"], cleaned_gold)
            ],
            "old_cluster_correct": cluster_gold_old,
            "cleaned_cluster_correct": cluster_gold_clean,
            "judge": judge,
            "judge_cluster_aliases": cluster_aliases,
            "judge_parse_ok": judge_parse_ok,
            "judge_usage": judge_usage,
            "old_judge_correct": bool(
                chosen and r2.same_result(chosen["execution"], old_gold)
            ),
            "cleaned_judge_correct": bool(
                chosen and r2.same_result(chosen["execution"], cleaned_gold)
            ),
            "judge_choice": None
            if chosen is None
            else {
                "judge_alias": judge_alias,
                "candidate_id": chosen["candidate_id"],
                "tag": chosen["tag"],
                "sql": chosen["sql"],
                "source_candidate_id": chosen.get("source_candidate_id"),
                "repair_reasons": chosen.get("repair_reasons"),
                "hypothesis": chosen.get("hypothesis"),
                "diagnostics": chosen.get("diagnostics"),
            },
        }

    records = []
    with ThreadPoolExecutor(max_workers=args.workers) as pool:
        futures = {pool.submit(run_index, index): index for index in indices}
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
                stream.write(
                    json.dumps(record, ensure_ascii=False, default=str)
                    + "\n"
                )
            if "error" in record:
                print(
                    json.dumps(
                        {"index": index, "error": record["error"]},
                        ensure_ascii=False,
                    ),
                    flush=True,
                )
            else:
                print(
                    json.dumps(
                        {
                            "index": index,
                            "db": record["db_id"],
                            "contract": record["answer_contract"],
                            "expanded_chars": record["expanded_chars"],
                            "forced_count": len(record["forced_hypotheses"]),
                            "candidates": len(record["candidates"]),
                            "clusters": record["result_cluster_count"],
                            "null_variants": record["null_variant_count"],
                            "repairs": record["repair_count"],
                            "old_any": record["old_any_correct"],
                            "old_cluster_any": record["old_cluster_correct"],
                            "old_judge": record["old_judge_correct"],
                            "clean_any": record["cleaned_any_correct"],
                            "clean_cluster_any": record[
                                "cleaned_cluster_correct"
                            ],
                            "clean_judge": record["cleaned_judge_correct"],
                            "judge_choice": record["judge_choice"],
                        },
                        ensure_ascii=False,
                    ),
                    flush=True,
                )

    records.sort(key=lambda item: indices.index(item["index"]))
    valid = [record for record in records if "error" not in record]
    print(
        json.dumps(
            {
                "total": len(valid),
                "errors": len(records) - len(valid),
                "old_any": sum(
                    bool(record["old_any_correct"]) for record in valid
                ),
                "old_judge": sum(
                    bool(record["old_judge_correct"]) for record in valid
                ),
                "cleaned_any": sum(
                    bool(record["cleaned_any_correct"]) for record in valid
                ),
                "cleaned_judge": sum(
                    bool(record["cleaned_judge_correct"]) for record in valid
                ),
                "judge_parse_ok": sum(
                    bool(record["judge_parse_ok"]) for record in valid
                ),
            },
            ensure_ascii=False,
        ),
        flush=True,
    )


if __name__ == "__main__":
    main()
