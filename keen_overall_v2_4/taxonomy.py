"""Post-hoc failure taxonomy for evaluating keen_overall_v2.

This module uses gold only during evaluation/reporting, never during agent
inference. It separates capability failures from question/gold ambiguity.
"""

from __future__ import annotations

import re
from typing import Any

try:
    import sqlglot
    from sqlglot import exp
except Exception:  # pragma: no cover
    sqlglot = None
    exp = None


CATEGORIES = (
    "correct",
    "sql_execution_error",
    "schema_or_join",
    "aggregation_or_grain",
    "output_contract_or_format",
    "data_value_or_normalization",
    "semantic_filter_or_other",
    "numeric_precision_or_gold",
    "gold_or_question_ambiguity",
)


def _regex_features(sql: str) -> dict[str, Any]:
    tables = {
        m.group(1).strip("`\"[]")
        for m in re.finditer(r"\b(?:from|join)\s+[`\"\[]?([A-Za-z_][A-Za-z0-9_]*)", sql or "", re.I)
    }
    aggs = {
        m.group(1).lower()
        for m in re.finditer(r"\b(count|sum|avg|min|max)\s*\(", sql or "", re.I)
    }
    return {
        "tables": sorted(tables),
        "aggregates": sorted(aggs),
        "has_group_by": bool(re.search(r"\bgroup\s+by\b", sql or "", re.I)),
        "distinct": bool(re.search(r"\bdistinct\b", sql or "", re.I)),
        "select_items": len(
            [x for x in re.split(r",(?![^()]*\))", (re.search(r"\bselect\s+(.*?)\bfrom\b", sql or "", re.I | re.S) or [None, ""])[1] or "") if x.strip()]
        ),
        "has_order": bool(re.search(r"\border\s+by\b", sql or "", re.I)),
        "has_limit": bool(re.search(r"\blimit\b", sql or "", re.I)),
        "has_case": bool(re.search(r"\bcase\b", sql or "", re.I)),
        "has_cast": bool(re.search(r"\bcast\s*\(", sql or "", re.I)),
        "has_round": bool(re.search(r"\bround\s*\(", sql or "", re.I)),
        "has_null_filter": bool(re.search(r"\bis\s+(?:not\s+)?null\b", sql or "", re.I)),
    }


def sql_features(sql: str) -> dict[str, Any]:
    if not sqlglot or not sql or not sql.strip():
        return _regex_features(sql)
    try:
        tree = sqlglot.parse_one(sql, read="sqlite")
    except Exception:
        return _regex_features(sql)
    cte_names = {cte.alias_or_name for cte in tree.find_all(exp.CTE)}
    tables = {
        table.name
        for table in tree.find_all(exp.Table)
        if table.name and table.name not in cte_names
    }
    aggregates = {
        node.sql_name().lower()
        for node in tree.find_all(exp.AggFunc)
    }
    top_select = tree if isinstance(tree, exp.Select) else tree.find(exp.Select)
    select_items = len(top_select.expressions) if top_select is not None else 0
    return {
        "tables": sorted(tables),
        "aggregates": sorted(aggregates),
        "has_group_by": bool(top_select and top_select.args.get("group")),
        "distinct": bool(tree.find(exp.Distinct)),
        "select_items": select_items,
        "has_order": bool(top_select and top_select.args.get("order")),
        "has_limit": bool(top_select and top_select.args.get("limit")),
        "has_case": bool(tree.find(exp.Case)),
        "has_cast": bool(tree.find(exp.Cast)),
        "has_round": any(
            isinstance(fn, exp.Func) and fn.sql_name().upper() == "ROUND"
            for fn in tree.find_all(exp.Func)
        ),
        "has_null_filter": bool(tree.find(exp.Is)),
    }


def _numeric_close_results(
    gold_result: dict[str, Any],
    pred_result: dict[str, Any],
    tol: float = 1e-9,
) -> bool:
    gold_rows = sorted(map(tuple, gold_result.get("rows") or []), key=repr)
    pred_rows = sorted(map(tuple, pred_result.get("rows") or []), key=repr)
    if len(gold_rows) != len(pred_rows):
        return False
    for gold_row, pred_row in zip(gold_rows, pred_rows):
        if len(gold_row) != len(pred_row):
            return False
        for left, right in zip(gold_row, pred_row):
            if left == right:
                continue
            if isinstance(left, bool) or isinstance(right, bool):
                return False
            if isinstance(left, (int, float)) and isinstance(right, (int, float)):
                scale = max(1.0, abs(float(left)), abs(float(right)))
                if abs(float(left) - float(right)) <= tol * scale:
                    continue
            return False
    return True


def classify_failure(
    gold_sql: str,
    pred_sql: str,
    gold_result: dict[str, Any],
    pred_result: dict[str, Any],
    same_result: bool,
) -> dict[str, Any]:
    """Classify one failure using SQL structure and execution status."""
    if same_result:
        return {"category": "correct", "gold_suspect": False, "reason": "strict EX match"}
    if not gold_result.get("ok") or not gold_result.get("rows"):
        return {
            "category": "gold_or_question_ambiguity",
            "gold_suspect": True,
            "reason": "gold execution failed or returned an empty result",
        }
    if not pred_result.get("ok"):
        return {
            "category": "sql_execution_error",
            "gold_suspect": False,
            "reason": pred_result.get("error") or "predicted SQL did not execute",
        }
    if _numeric_close_results(gold_result, pred_result):
        return {
            "category": "numeric_precision_or_gold",
            "gold_suspect": True,
            "reason": "results match numerically within tolerance but strict EX differs at floating-point precision",
        }

    gold = sql_features(gold_sql)
    pred = sql_features(pred_sql)
    if sorted(gold["tables"]) != sorted(pred["tables"]):
        return {
            "category": "schema_or_join",
            "gold_suspect": False,
            "reason": f"tables differ: gold={gold['tables']} pred={pred['tables']}",
        }
    if (
        sorted(gold["aggregates"]) != sorted(pred["aggregates"])
        or gold["has_group_by"] != pred["has_group_by"]
        or gold["distinct"] != pred["distinct"]
    ):
        return {
            "category": "aggregation_or_grain",
            "gold_suspect": False,
            "reason": "aggregation/group-by/distinct structure differs",
        }
    if (
        gold["select_items"] != pred["select_items"]
        or gold["has_order"] != pred["has_order"]
        or gold["has_limit"] != pred["has_limit"]
        or gold["has_case"] != pred["has_case"]
        or gold["has_cast"] != pred["has_cast"]
        or gold["has_round"] != pred["has_round"]
    ):
        return {
            "category": "output_contract_or_format",
            "gold_suspect": False,
            "reason": "output shape/order/limit/format differs",
        }
    if gold["has_null_filter"] != pred["has_null_filter"]:
        return {
            "category": "output_contract_or_format",
            "gold_suspect": False,
            "reason": "NULL-filter policy differs",
        }
    if gold == pred:
        return {
            "category": "gold_or_question_ambiguity",
            "gold_suspect": True,
            "reason": "SQL structure is equivalent but execution results differ (possible gold/value/tie ambiguity)",
        }
    return {
        "category": "data_value_or_normalization",
        "gold_suspect": False,
        "reason": "same broad structure; predicates, literals, or value normalization likely differ",
    }
