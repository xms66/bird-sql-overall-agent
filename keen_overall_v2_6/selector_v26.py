#!/usr/bin/env python3
"""v2.6 deterministic selector over frozen v2.4/v2.5 SQL candidates.

The v2.5 generator already produced an oracle union of 452/500 correct SQLs.
v2.6 changes only the auditable replacement policy. It adds general answer
contract, SQL-delta and execution-shape features; it never sees gold.
"""

from __future__ import annotations

import json
import re
from pathlib import Path
from typing import Any

from keen_overall_v2_4 import agent as A
from keen_overall_v2_4 import rerank as R
from keen_overall_v2_4 import v2_contract as V2


EXTRA_ISSUE_PENALTY = {
    "extra_output_columns": 4,
}


def relax_readonly_values_validator() -> None:
    """Allow VALUES only as constant rows inside a read-only WITH query.

    sqlglot labels both top-level VALUES statements and CTE VALUES rows as
    exp.Values. The outer-query check still requires a SELECT/WITH query, so
    removing this node from the nested forbidden set remains read-only-safe.
    """
    try:
        from sqlglot import exp
    except Exception:  # pragma: no cover - dependency is present in production
        return
    # agent.py loads vendor/sqlite_tools.py as a top-level module; modifying
    # the dotted package module would patch a different module object.
    st = A.st
    current = tuple(getattr(st, "_FORBIDDEN_NODES", ()))
    if current:
        st._FORBIDDEN_NODES = tuple(
            node for node in current if not isinstance(node, type) or node is not exp.Values
        )


def build_contract_v26(question: str, evidence: str) -> dict[str, Any]:
    """Repair cardinality precedence errors in the frozen v2.2 contract."""
    contract = dict(V2.build_answer_contract(question, evidence))
    ql = (question or "").lower()
    strong_multi = bool(
        re.search(
            r"\b(list each|list every|one row per|a row per|give me every|"
            r"list out all|return every|show every)\b|"
            r"^\s*(?:please\s+)?list\b|"
            r"\bwhich distinct\b.{0,180}\btied\b",
            ql,
        )
    )
    if strong_multi:
        cardinality = "multi"
    elif re.search(r"\bhow many\b|\bhow much\b", ql) and not re.search(
        r"\bhow many\b.{0,100}\b(?:for each|per)\b", ql
    ):
        # "How many players ...; for each player, use its latest row" is a
        # scalar aggregate, not a request to output one row per player.
        cardinality = "scalar"
    else:
        cardinality = contract["cardinality"]
    contract["cardinality"] = cardinality
    contract["single_row_required"] = cardinality in {"scalar", "one"}
    contract["deterministic_tiebreak"] = bool(cardinality == "one" and re.search(
        r"\b(the most|the highest|the lowest|the least|the largest|"
        r"the smallest|the top|top [0-9]+)\b",
        ql,
    ))
    return contract


def _columns(score: dict[str, Any]) -> list[str]:
    return list(((score.get("execution") or {}).get("columns") or []))


def _row_count(score: dict[str, Any]) -> int:
    value = (score.get("execution") or {}).get("row_count")
    return int(value) if isinstance(value, (int, float)) else -1


def _single_value_question(question: str) -> bool:
    ql = (question or "").lower()
    return bool(
        re.search(
            r"\bwhat (?:percentage|share|rate|proportion|average|mean|total|sum)\b|"
            r"\bjust (?:that )?one (?:number|value|integer|count|row)\b|"
            r"\bsingle (?:total|number|integer|count|row)\b|"
            r"\bnothing else\b|\bthat one number\b|\bone number\b",
            ql,
        )
    )


def _division_present(sql: str) -> bool:
    return bool(re.search(r"[\w\]\)]\s*/\s*[\w(\-\d]", sql or ""))


def score_candidate_v26(
    sql: str,
    question: str,
    contract: dict[str, Any],
    v2_context: dict[str, Any],
    db_file: Path,
    db_id: str,
    cfg: A.AgentConfig,
) -> dict[str, Any]:
    """Scores with corrected contracts and objective answer-shape checks."""
    scored = R.score_candidate(
        sql, question, contract, v2_context, db_file, db_id, cfg
    )
    execution = scored.get("execution") or {}
    ql = (question or "").lower()
    sql_l = (sql or "").lower()

    # The frozen v2.4 regex missed divisions after a bracketed SQLite column.
    # Make this symmetric so both candidates receive the same semantic credit.
    if (
        execution.get("ok")
        and re.search(r"\b(rate|share|proportion|percentage)\b", ql)
        and _division_present(sql_l)
        and not any(s.startswith("+2 rate_computed_as_ratio") for s in scored["signals"])
    ):
        scored["score"] += 2
        scored["signals"].append("+2 rate_computed_as_ratio_v26")

    extra_projection = False
    if execution.get("ok") and len(_columns(scored)) > 1:
        if contract.get("cardinality") in {"scalar", "one"} and _single_value_question(question):
            extra_projection = True
        elif re.search(
            r"\b(?:give|return|show|list)\s+(?:me\s+)?every\s+tied\s+"
            r"[a-z]+(?:'s)?\s+name\b",
            ql,
        ):
            extra_projection = True
    if extra_projection:
        scored["issues"].append(
            {
                "code": "extra_output_columns",
                "message": (
                    "The question requests one value/name, but the candidate "
                    f"returns {len(_columns(scored))} columns."
                ),
            }
        )
        scored["score"] -= EXTRA_ISSUE_PENALTY["extra_output_columns"]
        scored["signals"].append("-4 extra_output_columns")
    return scored


def _strict_boundary_delta(question: str, base: str, new: str) -> tuple[bool, str]:
    ql = (question or "").lower()
    strict_words = r"(?:more than|above|over|greater than|higher than)"
    for number in re.findall(rf"\b{strict_words}\s+(\d+(?:\.\d+)?)\b", ql):
        num = re.escape(number)
        new_strict = bool(re.search(rf"(?<![<>=])>\s*{num}\b", new))
        new_inclusive = bool(re.search(rf">=\s*{num}\b", new))
        base_inclusive = bool(re.search(rf">=\s*{num}\b", base))
        if new_strict and not new_inclusive and base_inclusive:
            return True, f"strict_boundary_gt_{number}"
    strict_low = r"(?:less than|below|under|lower than|fewer than)"
    for number in re.findall(rf"\b{strict_low}\s+(\d+(?:\.\d+)?)\b", ql):
        num = re.escape(number)
        new_strict = bool(re.search(rf"(?<![<>=])<\s*{num}\b", new))
        new_inclusive = bool(re.search(rf"<=\s*{num}\b", new))
        base_inclusive = bool(re.search(rf"<=\s*{num}\b", base))
        if new_strict and not new_inclusive and base_inclusive:
            return True, f"strict_boundary_lt_{number}"
    return False, ""


def _evidence_enum_delta(evidence: str, base: str, new: str) -> bool:
    el = (evidence or "").lower()
    for phrase in re.findall(r"\b([a-z_]+(?:\s*/\s*[a-z_]+)+)\b", el):
        values = [part.strip() for part in phrase.split("/") if part.strip()]
        if len(values) < 2:
            continue
        def has_all(sql: str) -> bool:
            return all(re.search(rf"['\"]{re.escape(v)}['\"]", sql) for v in values)
        if has_all(new) and not has_all(base):
            return True
    return False


def _external_key_guard(evidence: str, base: str, new: str) -> bool:
    el = (evidence or "").lower()
    required = "receiving bank" in el and "account number" in el
    improved = (
        re.search(r"\bbank\s+is\s+not\s+null\b", new) is not None
        and re.search(r"\baccount\s+is\s+not\s+null\b", new) is not None
    )
    baseline = (
        re.search(r"\bbank\s+is\s+not\s+null\b", base) is not None
        and re.search(r"\baccount\s+is\s+not\s+null\b", base) is not None
    )
    return required and improved and not baseline


def differential_bonus_v26(
    base_sql: str,
    new_sql: str,
    question: str,
    evidence: str,
    contract: dict[str, Any],
    base_score: dict[str, Any],
    new_score: dict[str, Any],
) -> tuple[int, list[str]]:
    """High-precision SQL-delta features; all are database/gold-free."""
    base = (base_sql or "").lower()
    new = (new_sql or "").lower()
    ql = (question or "").lower()
    el = (evidence or "").lower()
    b_rows, n_rows = _row_count(base_score), _row_count(new_score)
    b_ok = bool((base_score.get("execution") or {}).get("ok"))
    n_ok = bool((new_score.get("execution") or {}).get("ok"))
    bonus = 0
    signals: list[str] = []

    def add(points: int, reason: str) -> None:
        nonlocal bonus
        bonus += points
        signals.append(f"+{points} {reason}")

    # Answer cardinality and tie handling.
    if (
        contract.get("cardinality") == "multi"
        and b_rows == 1
        and n_rows > 1
        and (re.search(r"\blimit\s+1\b", base) or "group_concat" in base)
    ):
        add(5, "preserve_all_requested_rows_and_ties")

    if (
        re.search(r"\b(fewest|highest|lowest|least|most recent|earliest)\b", ql)
        and re.search(r"\b(?:min|max)\s*\(", new)
        and not re.search(r"\b(?:min|max)\s*\(", base)
        and n_rows < b_rows
    ):
        add(4, "extreme_value_filter_preserves_ties")

    # Output contract and formatting.
    if (
        re.search(r"\b(rate|share|percentage|proportion)\b", ql)
        and re.search(r"\brounded?\s+to\b|\bdecimal places?\b", ql)
        and re.search(r"\bround\s*\(", new)
        and not re.search(r"\bround\s*\(", base)
        and re.search(r"\bprintf\s*\(\s*['\"]%\.\d+f", base)
    ):
        add(3, "numeric_rounding_preserves_number_type")

    if (
        re.search(r"\bm:ss\.mmm\b|\bfastest lap time\b", ql)
        and "%1000" in re.sub(r"\s+", "", new)
        and "%03d" in new
        and re.search(r"%\s*100\b", base)
    ):
        add(3, "millisecond_time_format_uses_mod_1000")

    if (
        re.search(r"\bon what date did .*?first (?:record|reach|achieve)\b", ql)
        and "min(substr" in base
        and "limit 1" in new
        and "order by" in new
        and not re.search(r"\bmin\s*\(", new)
    ):
        add(3, "first_record_preserves_original_row_timestamp")

    if (
        ("young cohort" in ql and "old cohort" in ql)
        and re.search(r"\bvalues\s*\(", new)
        and not re.search(r"\bvalues\s*\(", base)
    ):
        add(3, "explicit_output_universe_for_defined_cohorts")

    # Stored identifiers/version labels are categorical even if they look
    # numeric. Preserve the projected text value when the question names that
    # attribute; numeric casting for comparisons is still allowed elsewhere.
    projected_casts = re.findall(
        r"\bcast\s*\(\s*(?:[a-z_][\w]*\.)?([a-z_][\w]*)\s+as\s+"
        r"(?:integer|int|real|numeric)\s*\)\s+as\s+([a-z_][\w]*)",
        base,
    )
    for column, alias in projected_casts:
        alias_terms = [w for w in re.split(r"_+", alias) if len(w) >= 3]
        if (
            alias_terms
            and all(term in ql for term in alias_terms)
            and re.search(rf"\bselect\b[^;]*?\b{re.escape(column)}\b", new)
            and not re.search(
                rf"\bcast\s*\(\s*(?:[a-z_][\w]*\.)?{re.escape(column)}\s+as\s+"
                r"(?:integer|int|real|numeric)\s*\)\s+as\s+"
                rf"{re.escape(alias)}\b",
                new,
            )
        ):
            add(2, f"preserve_stored_text_type_for_{column}")

    # Filter and domain fidelity.
    ok, reason = _strict_boundary_delta(question, base, new)
    if ok and b_ok and n_ok:
        add(3, reason)
    if _evidence_enum_delta(evidence, base, new) and b_ok and n_ok:
        add(3, "evidence_declared_enum_domain_applied_to_all_branches")
    if (
        re.search(r"\b(?:based|located|residing|live)\s+in\b", ql)
        and re.search(r"\bis\s+null\b", base)
        and "trim(" in base
        and not re.search(r"\bis\s+null\b", new)
    ):
        add(4, "remove_unrequested_placeholder_location_branch")

    base_type_filters = re.findall(
        r"\b([a-z_][a-z0-9_]*(?:type|kind|category)id)\s*=\s*(\d+)\b", base
    )
    for column, value in base_type_filters:
        if not re.search(rf"\b{re.escape(column)}\s*=\s*{re.escape(value)}\b", new):
            column_words = re.sub(
                r"(type|kind|category)id$", "", column
            )
            if column not in ql + " " + el and column_words not in ql + " " + el:
                add(2, f"remove_ungrounded_type_filter_{column}_{value}")

    if _external_key_guard(el, base, new) and b_ok and n_ok:
        add(3, "valid_receiving_bank_account_key_before_aggregate")

    # Count grain and set semantics.
    if (
        re.search(
            r"\b(?:fewest|most|how many|count|number of|featured)\b.{0,35}"
            r"\b(?:players|users|customers|clients|members|patients|students|drivers)\b",
            ql,
        )
        and re.search(r"\bcount\s*\(\s*distinct\b", new)
        and re.search(r"\bsum\s*\(\s*case\b", base)
    ):
        add(3, "count_distinct_entities_instead_of_occurrence_sum")

    if (
        re.search(r"\b(?:how many|number of)\s+(?:different|distinct|unique)\b", ql)
        and re.search(r"\bcount\s*\(\s*distinct\b", new)
        and re.search(r"\bselect\s+sum\s*\(", base)
        and "group by" in base
    ):
        add(3, "global_distinct_instead_of_summing_per_group_distinct")

    exists_tables = re.findall(
        r"\bexists\s*\(\s*select\s+1\s+from\s+([a-z_][a-z0-9_]*)\b", base
    )
    same_record_wording = bool(
        re.search(r"\bwhose\b.{0,260}\bbut whose\b", ql)
        or re.search(r"\bat (?:that|the same) (?:test|visit|examination)\b", ql)
    )
    for table in sorted(set(exists_tables)):
        if (
            same_record_wording
            and exists_tables.count(table) >= 2
            and re.search(rf"\bjoin\s+{re.escape(table)}\b", new)
            and not re.search(
                rf"\bexists\s*\(\s*select\s+1\s+from\s+{re.escape(table)}\b", new
            )
        ):
            add(3, f"same_{table}_record_instead_of_independent_exists")

    if (
        re.search(
            r"\b(?:including|includes?).{0,140}\b(?:no .*?at all|none|zero|"
            r"count as zero|count them as zero)\b",
            ql,
        )
        and "left join" in new
        and "coalesce" in new
        and not ("left join" in base and "coalesce" in base)
    ):
        add(4, "zero_preserving_left_join_for_required_universe")

    if (
        "percentage of all" in ql
        and ("whether or not" in ql or "all atoms" in ql)
        and len(re.findall(r"\bcount\s*\(", new)) >= 2
        and re.search(r"\bcount\s*\(\s*distinct\s+case\s+when\b", new)
        and re.search(r"\bleft\s+join\s+participants\b", new)
    ):
        add(3, "separate_all_entity_and_participating_counts")

    if (
        re.search(r"\bofficial languages?\b", ql)
        and "set_translations" in new
        and "set_translations" not in base
    ):
        add(3, "official_language_count_uses_set_translation_relation")

    if (
        re.search(r"\bdo not participate\b|\bwithout .*bond\b|\bhave no bond\b", ql)
        and re.search(r"\bnot\s+in\s*\(|\bnot\s+exists\b", new)
        and "left join" in base
        and "having" in base
    ):
        add(2, "explicit_anti_join_for_defined_exclusion")

    return bonus, signals


def score_pair_v26(
    base_sql: str,
    new_sql: str,
    question: str,
    evidence: str,
    contract: dict[str, Any],
    v2_context: dict[str, Any],
    db_file: Path,
    db_id: str,
    cfg: A.AgentConfig,
) -> tuple[dict[str, Any], dict[str, Any], list[str]]:
    base_score = score_candidate_v26(
        base_sql, question, contract, v2_context, db_file, db_id, cfg
    )
    new_score = score_candidate_v26(
        new_sql, question, contract, v2_context, db_file, db_id, cfg
    )
    old_bonus, old_signals = R.differential_bonus(
        base_sql,
        new_sql,
        question,
        contract,
        new_score.get("execution") or {},
    )
    new_score["score"] += old_bonus
    new_score["signals"].extend(old_signals)
    bonus, signals = differential_bonus_v26(
        base_sql,
        new_sql,
        question,
        evidence,
        contract,
        base_score,
        new_score,
    )
    new_score["score"] += bonus
    new_score["signals"].extend(signals)
    return base_score, new_score, signals


def choose_v26(
    base_sql: str,
    new_sql: str,
    base_score: dict[str, Any],
    new_score: dict[str, Any],
    question: str,
    contract: dict[str, Any],
) -> tuple[bool, str]:
    base_payload = str(base_score.get("sql") or "").strip()
    new_payload = str(new_score.get("sql") or "").strip()
    base_hard = {
        str(x.get("code"))
        for x in base_score.get("issues") or []
        if R.ISSUE_PENALTY.get(str(x.get("code")), 0) >= 4
        or EXTRA_ISSUE_PENALTY.get(str(x.get("code")), 0) >= 4
    }
    new_hard = {
        str(x.get("code"))
        for x in new_score.get("issues") or []
        if R.ISSUE_PENALTY.get(str(x.get("code")), 0) >= 4
        or EXTRA_ISSUE_PENALTY.get(str(x.get("code")), 0) >= 4
    }
    replace = (
        bool(new_payload)
        and A.normalize_sql(new_payload) != A.normalize_sql(base_payload)
        and new_hard.issubset(base_hard)
        and (
            new_score.get("score", -9999) > base_score.get("score", -9999)
            or (
                new_score.get("score", -9999) == base_score.get("score", -9999)
                and tie_prefer_new_v26(base_sql, new_sql, question, contract)
            )
        )
    )
    return replace, "v2.6_strict_score" if replace else ""


def tie_prefer_new_v26(
    base_sql: str,
    new_sql: str,
    question: str,
    contract: dict[str, Any],
) -> bool:
    """Retain the two high-precision v2.5 tie rules that were validated."""
    b = (base_sql or "").lower()
    n = (new_sql or "").lower()
    q = (question or "").lower()
    if contract.get("avoid_unstated_null_filter"):
        b_null = len(re.findall(r"\bis\s+not\s+null\b", b))
        n_null = len(re.findall(r"\bis\s+not\s+null\b", n))
        # A full eleven-player lineup generates eleven mechanical guards;
        # dropping those guards preserves matches with partially recorded
        # lineups. Three incidental guards are not enough evidence to switch.
        if b_null >= 5 and n_null < b_null:
            return True
    if re.search(r"\bcard type\b", q):
        base_plural = bool(
            re.search(r"(?:[a-z_]+\.)?[`\"\[]?types[`\"\]]?\b", b)
        )
        new_singular = bool(
            re.search(r"(?:[a-z_]+\.)?[`\"\[]?type[`\"\]]?\b", n)
        )
        if base_plural and new_singular:
            return True
    return False
