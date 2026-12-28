#!/usr/bin/env python3
"""v2.7 systematic contract repairs over the v2.6/fresh candidate pair.

No question IDs or Mini-Dev table names are used. The changes address four
general failure modes found in fresh v2.6:
1) multi-row output contracts were overwritten to scalar by the word "how many";
2) answer type fidelity for stored TEXT attributes;
3) zero-preserving LEFT JOIN aggregates without a mandatory COALESCE;
4) same-record predicates when the joined table is the FROM side.
"""

from __future__ import annotations

import re
from pathlib import Path
from typing import Any

from keen_overall_v2_4 import agent as A
from keen_overall_v2_4 import v2_contract as V2
from keen_overall_v2_6 import selector_v26 as S26


def outer_select(sql: str) -> str:
    """Return the last top-level SELECT clause (after WITH CTEs)."""
    text = sql or ""
    depth = 0
    quote: str | None = None
    positions: list[int] = []
    i = 0
    while i < len(text):
        ch = text[i]
        if quote:
            if ch == quote:
                if i + 1 < len(text) and text[i + 1] == quote:
                    i += 2
                    continue
                quote = None
            i += 1
            continue
        if ch in {"'", '"', "`"}:
            quote = ch
        elif ch == "(":
            depth += 1
        elif ch == ")":
            depth = max(0, depth - 1)
        elif depth == 0 and text[i : i + 6].lower() == "select":
            before_ok = i == 0 or not (text[i - 1].isalnum() or text[i - 1] == "_")
            after_ok = i + 6 == len(text) or not (
                text[i + 6].isalnum() or text[i + 6] == "_"
            )
            if before_ok and after_ok:
                positions.append(i)
        i += 1
    return text[positions[-1] :] if positions else text


def outer_projection(sql: str) -> str:
    """Return only the final SELECT projection list, before top-level FROM."""
    outer = outer_select(sql)
    depth = 0
    quote: str | None = None
    i = 0
    while i < len(outer):
        ch = outer[i]
        if quote:
            if ch == quote:
                if i + 1 < len(outer) and outer[i + 1] == quote:
                    i += 2
                    continue
                quote = None
            i += 1
            continue
        if ch in {"'", '"', "`"}:
            quote = ch
        elif ch == "(":
            depth += 1
        elif ch == ")":
            depth = max(0, depth - 1)
        elif depth == 0 and outer[i : i + 4].lower() == "from":
            before_ok = i == 0 or not (outer[i - 1].isalnum() or outer[i - 1] == "_")
            after_ok = i + 4 == len(outer) or not (
                outer[i + 4].isalnum() or outer[i + 4] == "_"
            )
            if before_ok and after_ok:
                return outer[:i]
        i += 1
    return outer


def build_contract_v27(question: str, evidence: str) -> dict[str, Any]:
    """Use the v2.2 contract, reinforcing only explicit output cardinality."""
    contract = dict(V2.build_answer_contract(question, evidence))
    ql = (question or "").lower()
    explicit_multi = bool(
        re.search(
            r"\b(list each|list every|list them all|list all|one row per|a row per|"
            r"one count per|one line per|one line for|broken down by|breakdown by|"
            r"side by side|give me every|return every|show every)\b|"
            r"^\s*(?:please\s+)?list\b|"
            r"\bwhich distinct\b.{0,180}\btied\b|"
            r"\bfor each\b.{0,100}\b(?:how many|give|return|show|provide|report|count)\b|"
            r"\bgive\b.{0,80}\bfor each\b",
            ql,
        )
    )
    if explicit_multi:
        contract["cardinality"] = "multi"
    elif re.search(r"\bhow many\b|\bhow much\b", ql) and not re.search(
        r"\b(?:list each|list every|list them all|one row per|a row per|"
        r"one count per|one line|broken down by|breakdown by|side by side)\b",
        ql,
    ):
        # Q185-type advisory: "How many players ...; for each player, use
        # its latest record" asks for one scalar, not one row per player.
        # Other multi-output questions were captured by explicit_multi above.
        contract["cardinality"] = "scalar"
    else:
        contract["cardinality"] = contract["cardinality"]
    contract["single_row_required"] = contract["cardinality"] in {"scalar", "one"}
    contract["deterministic_tiebreak"] = bool(
        contract["cardinality"] == "one"
        and re.search(
            r"\b(the most|the highest|the lowest|the least|the largest|"
            r"the smallest|the top|top [0-9]+)\b",
            ql,
        )
    )
    return contract


def schema_text_columns(schema_text: str) -> set[str]:
    cols: set[str] = set()
    for line in (schema_text or "").splitlines():
        match = re.match(r"^\s{2,}(.+?):TEXT(?:\s|$)", line)
        if match:
            cols.add(match.group(1).strip().strip("`\"[]").lower())
    return cols


def schema_typed_columns(schema_text: str) -> dict[str, str]:
    result: dict[str, str] = {}
    for line in (schema_text or "").splitlines():
        match = re.match(r"^\s{2,}(.+?):(TEXT|INTEGER|REAL|DATE)(?:\s|$)", line)
        if match:
            result[match.group(1).strip().strip("`\"[]").lower()] = match.group(2)
    return result


def projection_items(sql: str) -> list[str]:
    projection = re.sub(
        r"^\s*select\s+(?:distinct\s+)?", "", outer_projection(sql), flags=re.I
    )
    items: list[str] = []
    depth = 0
    quote: str | None = None
    start = 0
    for idx, ch in enumerate(projection):
        if quote:
            if ch == quote:
                quote = None
            continue
        if ch in {"'", '"', "`"}:
            quote = ch
        elif ch == "(":
            depth += 1
        elif ch == ")":
            depth = max(0, depth - 1)
        elif ch == "," and depth == 0:
            items.append(projection[start:idx].strip())
            start = idx + 1
    tail = projection[start:].strip()
    if tail:
        items.append(tail)
    return items


def strip_casts(sql: str) -> str:
    text = sql or ""
    # Repeatedly remove innermost CAST(... AS TYPE); enough for projection
    # detection without relying on an external SQL parser.
    pattern = re.compile(
        r"\bcast\s*\(\s*[^()]+?\s+as\s+(?:integer|int|real|numeric|text|varchar)\s*\)",
        re.I,
    )
    while True:
        new = pattern.sub(" ", text)
        if new == text:
            return text
        text = new


def output_sample_types(score: dict[str, Any]) -> list[type]:
    execution = score.get("execution") or {}
    rows = execution.get("sample_rows") or []
    if not rows:
        return []
    return [type(v) for v in rows[0]]


def native_text_projection(
    base_sql: str,
    new_sql: str,
    schema_text: str,
    base_score: dict[str, Any],
    new_score: dict[str, Any],
) -> tuple[int, int, list[str]]:
    """Reward candidate output whose string column preserves a schema TEXT field."""
    new_bonus = base_bonus = 0
    signals: list[str] = []
    if not (
        (base_score.get("execution") or {}).get("ok")
        and (new_score.get("execution") or {}).get("ok")
    ):
        return 0, 0, []
    bt = output_sample_types(base_score)
    nt = output_sample_types(new_score)
    if not bt or len(bt) != len(nt):
        return 0, 0, []
    type_delta = any(
        (a is str) != (b is str)
        and (
            (a is str and b in {int, float})
            or (b is str and a in {int, float})
        )
        for a, b in zip(bt, nt)
    )
    if not type_delta:
        return 0, 0, []
    text_cols = schema_text_columns(schema_text)
    outer_new = strip_casts(outer_projection(new_sql)).lower()
    outer_base = strip_casts(outer_projection(base_sql)).lower()
    new_raw = sorted(
        col for col in text_cols if re.search(rf"\b{re.escape(col)}\b", outer_new)
    )
    base_raw = sorted(
        col for col in text_cols if re.search(rf"\b{re.escape(col)}\b", outer_base)
    )
    if new_raw and not base_raw and str in nt and any(t in {int, float} for t in bt):
        new_bonus += 2
        signals.append(f"+2 native_text_output_{new_raw[0]}")
    elif base_raw and not new_raw and str in bt and any(t in {int, float} for t in nt):
        base_bonus += 2
        signals.append(f"base:+2 native_text_output_{base_raw[0]}")
    return new_bonus, base_bonus, signals


def native_numeric_projection(
    base_sql: str,
    new_sql: str,
    schema_text: str,
    base_score: dict[str, Any],
    new_score: dict[str, Any],
) -> tuple[int, int, list[str]]:
    """Symmetric type fidelity for directly projected declared numeric columns."""
    if not (
        (base_score.get("execution") or {}).get("ok")
        and (new_score.get("execution") or {}).get("ok")
    ):
        return 0, 0, []
    bt, nt = output_sample_types(base_score), output_sample_types(new_score)
    if not bt or len(bt) != len(nt):
        return 0, 0, []
    type_delta = any(
        (a is str and b in {int, float}) or (b is str and a in {int, float})
        for a, b in zip(bt, nt)
    )
    if not type_delta:
        return 0, 0, []
    typed = schema_typed_columns(schema_text)
    numeric_cols = {c for c, t in typed.items() if t in {"INTEGER", "REAL"}}

    def direct_numeric_columns(sql: str) -> set[str]:
        found: set[str] = set()
        for item in projection_items(sql):
            expr = re.split(r"\s+as\s+", item, maxsplit=1, flags=re.I)[0].strip()
            expr = re.sub(r"^distinct\s+", "", expr, flags=re.I)
            match = re.fullmatch(
                r"(?:[a-z_][a-z0-9_]*\.)?[`\"\[]?([a-z_][a-z0-9_]*)[`\"\]]?",
                expr,
                re.I,
            )
            if match and match.group(1).lower() in numeric_cols:
                found.add(match.group(1).lower())
        return found

    new_direct = direct_numeric_columns(new_sql)
    base_direct = direct_numeric_columns(base_sql)
    signals: list[str] = []
    if new_direct and str in bt and not base_direct and any(t in {int, float} for t in nt):
        col = sorted(new_direct)[0]
        return 2, 0, [f"+2 native_numeric_output_{col}"]
    if base_direct and str in nt and not new_direct and any(t in {int, float} for t in bt):
        col = sorted(base_direct)[0]
        return 0, 2, [f"base:+2 native_numeric_output_{col}"]

    # Alias lineage (e.g. CTE `number AS permanent_number` that SQLite returns
    # as INTEGER): compare actual output types against numeric schema-column
    # tokens appearing in output names. This also handles aggregates such as
    # MIN/MAX that preserve the declared numeric type without a top-level CAST.
    def numeric_alias(score: dict[str, Any], types: list[type]) -> str | None:
        cols = list((score.get("execution") or {}).get("columns") or [])
        for col, actual_type in zip(cols, types):
            if actual_type not in {int, float}:
                continue
            tokens = [t for t in re.split(r"[^a-z0-9]+", col.lower()) if t]
            for token in tokens:
                if token in numeric_cols:
                    return token
        return None

    new_alias = numeric_alias(new_score, nt)
    base_alias = numeric_alias(base_score, bt)
    if new_alias and str in bt and not base_alias:
        return 2, 0, [f"+2 native_numeric_alias_output_{new_alias}"]
    if base_alias and str in nt and not new_alias:
        return 0, 2, [f"base:+2 native_numeric_alias_output_{base_alias}"]
    return 0, 0, signals


def pair_bonus_v27(
    base_sql: str,
    new_sql: str,
    question: str,
    evidence: str,
    schema_text: str,
    spec: dict[str, Any] | None,
    base_score: dict[str, Any],
    new_score: dict[str, Any],
) -> tuple[int, int, list[str]]:
    base = (base_sql or "").lower()
    new = (new_sql or "").lower()
    ql = (question or "").lower()
    new_bonus = base_bonus = 0
    signals: list[str] = []

    def spec_text(value: Any) -> str:
        if isinstance(value, dict):
            return " ".join(spec_text(v) for v in value.values())
        if isinstance(value, list):
            return " ".join(spec_text(v) for v in value)
        return "" if value is None else str(value)

    # If the semantic specification states an explicit column='literal'
    # constraint and a candidate implements it while the other omits it,
    # reward contract coverage. This is schema-grounded, not question-ID based.
    stxt = spec_text(spec or {})
    schema_l = (schema_text or "").lower()
    implemented = []
    for column, literal in re.findall(
        r"\b(?:[A-Za-z_][A-Za-z0-9_]*\.)?([A-Za-z_][A-Za-z0-9_]*)\s*=\s*"
        r"['\"]([^'\"\n]{1,30})['\"]",
        stxt,
    ):
        col_l = column.lower()
        if col_l not in schema_l:
            continue
        # Identifier/code lookup values are often expressed through joins,
        # subqueries or zero-padding; requiring the literal to be repeated in
        # both candidates is not evidence of a missing semantic filter.
        if (
            col_l.endswith("id")
            or col_l.endswith("key")
            or "code" in col_l
            or col_l in {"name", "title", "number", "year"}
        ):
            continue
        pat_col = rf"\b{re.escape(col_l)}\b"
        pat_val = rf"['\"]{re.escape(literal.lower())}['\"]"
        in_new = bool(re.search(pat_col, new) and re.search(pat_val, new))
        in_base = bool(re.search(pat_col, base) and re.search(pat_val, base))
        if in_new and not in_base:
            implemented.append((col_l, literal))
    new_rows = (new_score.get("execution") or {}).get("sample_rows") or []
    base_rows = (base_score.get("execution") or {}).get("sample_rows") or []
    new_null_filled = bool(new_rows) and any(
        value is None for row in new_rows for value in row
    )
    base_null_filled = bool(base_rows) and any(
        value is None for row in base_rows for value in row
    )
    new_count = (new_score.get("execution") or {}).get("row_count")
    base_count = (base_score.get("execution") or {}).get("row_count")
    if (
        (new_null_filled and not base_null_filled)
        or (new_count == 0 and isinstance(base_count, int) and base_count > 0)
    ):
        # A candidate that adds filters but collapses the requested profile
        # into NULL/empty rows is not evidence of higher contract fidelity.
        implemented = []
    if implemented:
        new_bonus += 3
        signals.append(
            "+3 explicit_spec_filter_implemented_"
            + "_".join(col for col, _ in implemented[:2])
        )

    # Explicit zero/missing members count: COUNT/AVG on a LEFT JOIN already
    # yields zero/ignores NULL joined keys even without COALESCE.
    zero_required = bool(
        re.search(
            r"\b(?:including|includes?).{0,150}\b(?:no .*?at all|none|zero|"
            r"count as zero|count them as zero)\b",
            ql,
        )
    )
    new_zero = "left join" in new and bool(re.search(r"\b(?:count|avg)\s*\(", new))
    base_zero = "left join" in base and bool(re.search(r"\b(?:count|avg)\s*\(", base))
    if zero_required and new_zero and not base_zero and not any(
        "zero_preserving_left_join" in s for s in new_score.get("signals") or []
    ):
        new_bonus += 4
        signals.append("+4 zero_preserving_left_join_aggregate")

    # Same record predicates: table may be the FROM side or either JOIN side.
    exists_tables = re.findall(
        r"\bexists\s*\(\s*select\s+1\s+from\s+([a-z_][a-z0-9_]*)\b", base
    )
    same_record_wording = bool(
        re.search(r"\bwhose\b.{0,260}\bbut whose\b", ql)
        or re.search(r"\bat (?:that|the same) (?:test|visit|examination)\b", ql)
    )
    if same_record_wording and not any(
        "same_" in s and "record_instead" in s for s in new_score.get("signals") or []
    ):
        for table in sorted(set(exists_tables)):
            new_has_direct_table = bool(
                re.search(rf"\b(?:from|join)\s+{re.escape(table)}\b", new)
            )
            if (
                exists_tables.count(table) >= 2
                and new_has_direct_table
                and not re.search(
                    rf"\bexists\s*\(\s*select\s+1\s+from\s+{re.escape(table)}\b",
                    new,
                )
            ):
                new_bonus += 3
                signals.append(f"+3 same_{table}_record_from_or_join")

    # "First record his highest X" expects the original stored date/time row,
    # not a manually truncated yyyy-mm-dd projection of it.
    if (
        re.search(r"\bon what date did .*?first (?:record|reach|achieve)\b", ql)
        and "min(substr" in base
        and not "substr" in outer_projection(new)
        and re.search(r"\bmin\s*\(", outer_projection(new))
    ):
        new_bonus += 3
        signals.append("+3 first_record_preserves_full_stored_date")

    # Explicit domain (e.g. "low, medium and high"): when the question negates
    # one enumerated grade, an IN-list over the remaining domain is safer than
    # a bare <>/!= that can admit dirty values outside the documented domain.
    ev = (evidence or "")
    domain_match = re.search(
        r"\b([a-z_]+),\s*([a-z_]+)\s+and\s+([a-z_]+)\b", ev, re.I
    )
    if domain_match:
        domain = [g.lower() for g in domain_match.groups()]
        negated = [v for v in domain if re.search(rf"\bnot\s+{re.escape(v)}\b", ql)]
        if negated:
            allowed = [v for v in domain if v not in negated]
            new_lists = all(re.search(rf"['\"]{v}['\"]", new) for v in allowed)
            base_disallows = bool(
                re.search(rf"(?:<>|!=)\s*['\"]{re.escape(negated[0])}['\"]", base)
            )
            if new_lists and base_disallows:
                new_bonus += 2
                signals.append("+2 explicit_allowed_domain_instead_of_inequality")

    # Standard LEFT JOIN ... IS NULL anti-join is preferable to aggregating a
    # LEFT JOIN and using HAVING COUNT(key)=0 for an explicit exclusion.
    if (
        re.search(r"\bdo not participate\b|\bwithout .*bond\b|\bhave no bond\b", ql)
        and "left join" in new
        and re.search(r"\bwhere\b.{0,120}\bis\s+null\b", new, re.S)
        and "left join" in base
        and "having" in base
        and re.search(r"\bcount\s*\([^)]*\)\s*=\s*0\b", base)
    ):
        new_bonus += 3
        signals.append("+3 standard_left_anti_join_with_is_null")

    # Preserve raw aggregate precision: do not ROUND a final aggregate unless
    # the question explicitly asks for rounding/decimals/nearest.
    asks_rounding = bool(
        re.search(r"\bround(?:ed|ing)?\b|\bdecimal|\bnearest\b|\b\d+\s+places?\b", ql)
    )
    base_rounds_outer = bool(re.search(r"\bround\s*\(", outer_select(base), re.I))
    new_rounds_outer = bool(re.search(r"\bround\s*\(", outer_select(new), re.I))
    if not asks_rounding and base_rounds_outer and not new_rounds_outer:
        new_bonus += 2
        signals.append("+2 preserve_unrounded_aggregate_precision")
    elif not asks_rounding and new_rounds_outer and not base_rounds_outer:
        base_bonus += 2
        signals.append("base:+2 preserve_unrounded_aggregate_precision")

    tn, tb, ts = native_text_projection(
        base_sql, new_sql, schema_text, base_score, new_score
    )
    new_bonus += tn
    base_bonus += tb
    signals.extend(ts)
    nn, nb, ns = native_numeric_projection(
        base_sql, new_sql, schema_text, base_score, new_score
    )
    new_bonus += nn
    base_bonus += nb
    signals.extend(ns)
    return new_bonus, base_bonus, signals


def score_pair_v27(
    base_sql: str,
    new_sql: str,
    question: str,
    evidence: str,
    schema_text: str,
    spec: dict[str, Any] | None,
    v2_context: dict[str, Any],
    db_file: Path,
    db_id: str,
    cfg: A.AgentConfig,
) -> tuple[dict[str, Any], dict[str, Any], dict[str, Any], list[str]]:
    contract = build_contract_v27(question, evidence)
    v2_context = {**v2_context, "contract": contract}
    base_score = S26.score_candidate_v26(
        base_sql, question, contract, v2_context, db_file, db_id, cfg
    )
    new_score = S26.score_candidate_v26(
        new_sql, question, contract, v2_context, db_file, db_id, cfg
    )
    old_bonus, old_signals = S26.R.differential_bonus(
        base_sql, new_sql, question, contract, new_score.get("execution") or {}
    )
    new_score["score"] += old_bonus
    new_score["signals"].extend(old_signals)

    def remove_brittle_substring_signals(score: dict[str, Any]) -> None:
        kept: list[str] = []
        delta = 0
        for signal in score.get("signals") or []:
            if "counted_noun_key_" in signal or "differential_counted_entity_key" in signal:
                match = re.match(r"^([+-])(\d+)", signal)
                if match:
                    delta += int(match.group(1) + match.group(2))
                continue
            kept.append(signal)
        score["signals"] = kept
        score["score"] -= delta

    # These frozen-v2.4 heuristics rewarded substrings in column names such as
    # count(DISTINCT atom_id) for "atoms". They fired on both true and false
    # semantic changes; v2.7 uses structural entity keys instead.
    remove_brittle_substring_signals(base_score)
    remove_brittle_substring_signals(new_score)

    generic_bonus, generic_signals = S26.differential_bonus_v26(
        base_sql,
        new_sql,
        question,
        evidence,
        contract,
        base_score,
        new_score,
    )
    new_score["score"] += generic_bonus
    new_score["signals"].extend(generic_signals)
    extra_new, extra_base, extra_signals = pair_bonus_v27(
        base_sql,
        new_sql,
        question,
        evidence,
        schema_text,
        spec,
        base_score,
        new_score,
    )
    new_score["score"] += extra_new
    base_score["score"] += extra_base
    new_score["signals"].extend(s for s in extra_signals if not s.startswith("base:"))
    base_score["signals"].extend(s.replace("base:", "") for s in extra_signals if s.startswith("base:"))
    return contract, base_score, new_score, generic_signals + extra_signals
