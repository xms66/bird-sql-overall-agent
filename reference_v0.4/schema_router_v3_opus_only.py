#!/usr/bin/env python3
"""Schema Router v3 experiment.

This version is intentionally Opus-only. Changes after v2:
1. Expanded Schema is question-weighted and tightly bounded.
2. Evidence is only a weak tie-breaker for tables already supported by the
   question; evidence alone cannot pull in extra tables.
3. Bridge closure only searches between Router-required tables, with paths of
   at most two edges.
4. Semantic ambiguity groups are ranked by overlap with the question. Each
   selected group forces SQL generation under distinct field interpretations.
5. Bridge paths are turned into explicit forced join-path hypotheses.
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


MAX_EXTRA_TABLES = 3
MAX_SELECTED_AMBIGUITY_GROUPS = 3
MAX_FORCED_HYPOTHESES = 6
PACKAGE_DIR = Path(__file__).resolve().parent


def load_router_v2(path: Path):
    spec = importlib.util.spec_from_file_location("schema_router_v2", path)
    module = importlib.util.module_from_spec(spec)
    sys.modules["schema_router_v2"] = module
    spec.loader.exec_module(module)
    return module


def token_variants(token: str) -> set[str]:
    """Return a light singular form plus the original token."""
    out = {token}
    if len(token) > 3:
        if token.endswith("ies"):
            out.add(token[:-3] + "y")
        elif token.endswith(("ses", "xes", "zes", "ches", "shes")):
            out.add(token[:-2])
        elif token.endswith("s") and not token.endswith("ss"):
            out.add(token[:-1])
    return out


def token_set(value: str, stopwords: set[str]) -> set[str]:
    tokens: set[str] = set()
    raw = re.findall(
        r"[a-z0-9]+",
        re.sub(r"([a-z0-9])([A-Z])", r"\1 \2", value or "").lower(),
    )
    for token in raw:
        if len(token) <= 1 or token.isdigit() or token in stopwords:
            continue
        tokens.update(token_variants(token))
    return tokens


def expand_generic_terms(terms: set[str]) -> set[str]:
    """Expand table-name terms with common plural forms."""
    expanded = set(terms)
    for token in terms:
        expanded.add(token + "s")
        if token.endswith("y"):
            expanded.add(token[:-1] + "ies")
        elif token.endswith(("s", "x", "z", "ch", "sh")):
            expanded.add(token + "es")
    return expanded


def rank_ambiguity_groups(
    r2,
    schema,
    router_groups: list[dict[str, Any]],
    q_tokens: set[str],
    generic_table_terms: set[str],
    required_tables: set[str],
    stopwords: set[str],
) -> list[dict[str, Any]]:
    """Rank Router ambiguity groups by question relevance."""
    ranked: list[dict[str, Any]] = []
    for index, group in enumerate(router_groups):
        concept_all = token_set(group.get("concept", ""), stopwords)
        concept_specific = concept_all - generic_table_terms
        concept_overlap = concept_specific & q_tokens

        candidate_overlap_tokens: set[str] = set()
        candidate_tables: set[str] = set()
        for item in group.get("candidates", []):
            if not isinstance(item, str) or "." not in item:
                continue
            table, column = item.split(".", 1)
            if table not in schema.tables or column not in schema.tables[table].columns:
                continue
            candidate_tables.add(table)
            info = schema.tables[table].columns[column]
            col_tokens = token_set(column, stopwords) - generic_table_terms
            desc_tokens = token_set(info.description, stopwords) - generic_table_terms
            candidate_overlap_tokens |= (col_tokens | desc_tokens) & q_tokens

        score = 2.0 * len(concept_overlap) + 0.75 * len(candidate_overlap_tokens)
        cross_required = len(candidate_tables & required_tables) >= 2
        if score == 0.0 and cross_required and (concept_all & q_tokens):
            # E.g. Patient.ID vs Laboratory.ID for a patient-count question:
            # the meaningful tokens are table names, but the table contrast is
            # itself the semantic ambiguity.
            score = 0.5

        if score <= 0.0:
            continue
        ranked.append(
            {
                **group,
                "relevance": round(score, 4),
                "_original_index": index,
            }
        )

    ranked.sort(key=lambda item: (-item["relevance"], item["_original_index"]))
    for item in ranked:
        item.pop("_original_index", None)
    return ranked


def bridge_closure_v3(
    schema,
    selected: set[str],
    max_hops: int = 2,
) -> tuple[set[str], set[tuple[str, str]], list[dict[str, Any]]]:
    """Find shortest bridge paths between selected tables.

    Paths are capped at two edges. Only intermediate tables outside
    ``selected`` are added to Expanded.
    """
    graph: dict[str, dict[str, list[dict[str, Any]]]] = {}
    for fk in schema.fks:
        left, right = fk["left_table"], fk["right_table"]
        if left in schema.tables and right in schema.tables:
            graph.setdefault(left, {}).setdefault(right, []).append(fk)
            graph.setdefault(right, {}).setdefault(left, []).append(fk)

    additions: set[str] = set()
    columns: set[tuple[str, str]] = set()
    paths_out: list[dict[str, Any]] = []
    selected_sorted = sorted(selected)

    def other_node(edge: dict[str, Any], node: str) -> str:
        if edge["left_table"] == node:
            return edge["right_table"]
        return edge["left_table"]

    def all_shortest_paths(start: str, goal: str) -> list[list[dict[str, Any]]]:
        """Return paths up to max_hops; callers select the best one."""
        found: list[list[dict[str, Any]]] = []

        def dfs(
            node: str,
            path: list[dict[str, Any]],
            visited: set[str],
        ) -> None:
            if node == goal:
                found.append(list(path))
                return
            if len(path) >= max_hops:
                return
            for nxt in sorted(graph.get(node, {})):
                if nxt in visited:
                    continue
                visited.add(nxt)
                path.append(graph[node][nxt][0])
                dfs(nxt, path, visited)
                path.pop()
                visited.remove(nxt)

        dfs(start, [], {start})
        if not found:
            return []
        shortest_length = min(len(path) for path in found)
        return [path for path in found if len(path) == shortest_length]

    seen_signatures: set[str] = set()
    for i, left in enumerate(selected_sorted):
        for right in selected_sorted[i + 1:]:
            candidate_paths = all_shortest_paths(left, right)
            # A direct FK edge needs no bridge.
            if not candidate_paths or len(candidate_paths[0]) < 2:
                continue

            ranked_paths = []
            for path in candidate_paths:
                nodes = [left]
                current = left
                for edge in path:
                    current = other_node(edge, current)
                    nodes.append(current)
                intermediates = [
                    node for node in nodes[1:-1] if node not in selected
                ]
                if not intermediates:
                    continue
                # Prefer a shared parent table (both endpoints point to the
                # bridge via declared FKs) over a child/link table.
                parent_votes = sum(
                    1
                    for edge in path
                    for intermediate in intermediates
                    if edge["right_table"] == intermediate
                )
                ranked_paths.append(
                    (
                        -parent_votes,
                        len(path),
                        "->".join(nodes),
                        path,
                        nodes,
                        intermediates,
                    )
                )
            if not ranked_paths:
                continue
            ranked_paths.sort(key=lambda item: (item[0], item[1], item[2]))
            _, _, signature, path, nodes, intermediates = ranked_paths[0]

            if signature in seen_signatures:
                continue
            seen_signatures.add(signature)

            additions.update(intermediates)
            edge_records = []
            for edge in path:
                columns.add((edge["left_table"], edge["left_column"]))
                columns.add((edge["right_table"], edge["right_column"]))
                edge_records.append(
                    {
                        "left_table": edge["left_table"],
                        "left_column": edge["left_column"],
                        "right_table": edge["right_table"],
                        "right_column": edge["right_column"],
                    }
                )
            paths_out.append(
                {
                    "source": left,
                    "target": right,
                    "nodes": nodes,
                    "intermediates": intermediates,
                    "edges": edge_records,
                }
            )
    return additions, columns, paths_out


def _valid_router_groups(
    schema,
    router_ambiguities: list[dict[str, Any]],
) -> list[dict[str, Any]]:
    groups: list[dict[str, Any]] = []
    for group in router_ambiguities:
        if not isinstance(group, dict):
            continue
        candidates = []
        for item in group.get("candidates", []):
            if not isinstance(item, str) or "." not in item:
                continue
            table, column = item.split(".", 1)
            if table in schema.tables and column in schema.tables[table].columns:
                candidates.append(f"{table}.{column}")
        candidates = list(dict.fromkeys(candidates))
        if len(candidates) >= 2:
            groups.append(
                {
                    "concept": str(group.get("concept", "")),
                    "candidates": candidates,
                    "reason": str(group.get("reason", "")),
                    "origin": "router",
                }
            )
    return groups


def expand_for_question_v3(
    r2,
    schema,
    question: str,
    evidence: str,
    required_tables: set[str],
    required_columns: set[tuple[str, str]],
    router_ambiguities: list[dict[str, Any]],
) -> dict[str, Any]:
    """Build a bounded, question-weighted Expanded schema."""
    semantic_stopwords = set(r2.STOPWORDS) - {"name"}
    lexical_stopwords = set(r2.STOPWORDS)
    q_tokens = token_set(question, semantic_stopwords)
    lex_q_tokens = token_set(question, lexical_stopwords)
    e_tokens = token_set(evidence, lexical_stopwords) - lex_q_tokens

    generic_table_terms: set[str] = set()
    for table in required_tables:
        generic_table_terms |= token_set(table, semantic_stopwords)
    generic_table_terms = expand_generic_terms(generic_table_terms)
    specific_q_tokens = lex_q_tokens - generic_table_terms

    router_groups = _valid_router_groups(schema, router_ambiguities)
    ranked_router_groups = rank_ambiguity_groups(
        r2,
        schema,
        router_groups,
        q_tokens,
        generic_table_terms,
        required_tables,
        semantic_stopwords,
    )

    all_router_columns: set[tuple[str, str]] = set()
    for group in router_groups:
        for item in group["candidates"]:
            table, column = item.split(".", 1)
            all_router_columns.add((table, column))

    # Tables mentioned by question-relevant Router ambiguity candidates.
    router_extra_scores: dict[str, float] = {}
    router_extra_order: dict[str, tuple[int, int]] = {}
    for group_rank, group in enumerate(ranked_router_groups):
        group_score = float(group["relevance"])
        for candidate_rank, item in enumerate(group["candidates"]):
            table, column = item.split(".", 1)
            if table in required_tables:
                continue
            info = schema.tables[table].columns[column]
            table_tokens = token_set(table, semantic_stopwords) - generic_table_terms
            col_tokens = token_set(column, semantic_stopwords) - generic_table_terms
            desc_tokens = (
                token_set(info.description, semantic_stopwords) - generic_table_terms
            )
            supported_by_question = bool(
                specific_q_tokens & (table_tokens | col_tokens | desc_tokens)
            )
            if not supported_by_question:
                continue
            score = group_score
            if candidate_rank == 0:
                score += 0.5
            elif candidate_rank == 1:
                score += 0.25
            if table_tokens & specific_q_tokens:
                score += 1.0
            if table not in router_extra_scores or score > router_extra_scores[table]:
                router_extra_scores[table] = score
                router_extra_order[table] = (group_rank, candidate_rank)

    router_extra_tables = sorted(
        router_extra_scores,
        key=lambda table: (
            -router_extra_scores[table],
            router_extra_order[table],
            table,
        ),
    )

    # Question-only lexical scoring for extra tables. This is a fallback only:
    # when Router already nominated a supported extra table, do not pull in
    # additional tables from weak word collisions. Evidence can only break ties
    # for tables with direct table-name or column-name support from the question.
    lexical_table_scores: dict[str, float] = {}
    lexical_column_scores: dict[tuple[str, str], float] = {}
    if not router_extra_tables:
        for table, info in schema.tables.items():
            if table in required_tables:
                continue
            table_tokens = token_set(table, lexical_stopwords) - generic_table_terms
            q_score = 3.0 * len(table_tokens & specific_q_tokens)

            matched_cols: list[tuple[float, str]] = []
            all_col_tokens: set[str] = set()
            for column in info.columns:
                col_tokens = (
                    token_set(column, lexical_stopwords) - generic_table_terms
                )
                all_col_tokens |= col_tokens
                col_overlap = len(col_tokens & specific_q_tokens)
                score = 1.5 * col_overlap
                if score > 0.0:
                    matched_cols.append((score, column))
                    lexical_column_scores[(table, column)] = score

            matched_cols.sort(key=lambda item: (-item[0], item[1]))
            q_score += sum(score for score, _ in matched_cols[:4])
            if q_score < 3.0:
                continue

            evidence_bonus = 0.25 * min(
                len(e_tokens & (table_tokens | all_col_tokens)), 2
            )
            lexical_table_scores[table] = q_score + evidence_bonus

    lexical_extra_tables = sorted(
        lexical_table_scores,
        key=lambda table: (-lexical_table_scores[table], table),
    )

    # Bridge only between required tables; this prevents unrelated endpoint
    # pairs from pulling entire FK components into Expanded.
    bridge_tables, bridge_columns, bridge_paths = bridge_closure_v3(
        schema, required_tables, max_hops=2
    )

    extra_ordered: list[str] = []
    # Bridges are mandatory join-path intermediates, so reserve space for them
    # before optional Router/lexical alternatives.
    for table in sorted(bridge_tables) + router_extra_tables + lexical_extra_tables:
        if table in required_tables or table in extra_ordered:
            continue
        extra_ordered.append(table)
        if len(extra_ordered) >= MAX_EXTRA_TABLES:
            break

    expanded_tables = set(required_tables) | set(extra_ordered)
    router_columns_in_scope = {
        (table, column)
        for table, column in all_router_columns
        if table in expanded_tables
    }
    bridge_columns_in_scope = {
        (table, column)
        for table, column in bridge_columns
        if table in expanded_tables
    }
    expanded_columns: set[tuple[str, str]] = set(required_columns)
    expanded_columns |= router_columns_in_scope
    expanded_columns |= bridge_columns_in_scope

    # Score columns from the question only. The table's generic term is
    # excluded so words such as "card" do not match every card-table column.
    column_scores: dict[tuple[str, str], float] = {}
    for table in expanded_tables:
        info = schema.tables[table]
        if table in extra_ordered:
            if len(info.columns) <= 10:
                expanded_columns.update((table, column) for column in info.columns)
            else:
                for pk in info.pk:
                    expanded_columns.add((table, pk))

        matched: list[tuple[float, str]] = []
        for column, column_info in info.columns.items():
            col_tokens = (
                token_set(column, lexical_stopwords) - generic_table_terms
            )
            desc_tokens = (
                token_set(column_info.description, lexical_stopwords)
                - generic_table_terms
            )
            col_overlap = len(col_tokens & specific_q_tokens)
            desc_overlap = len(desc_tokens & specific_q_tokens)
            score = 2.0 * min(col_overlap, 2) + 0.5 * min(desc_overlap, 2)
            if score <= 0.0:
                continue
            if (col_tokens | desc_tokens) & e_tokens:
                score += 0.25
            column_scores[(table, column)] = score
            matched.append((score, column))

        if table not in extra_ordered:
            if len(info.columns) <= 5:
                expanded_columns.update((table, column) for column in info.columns)
            else:
                matched.sort(key=lambda item: (-item[0], item[1]))
                for _, column in matched[:6]:
                    expanded_columns.add((table, column))

    expanded_columns = r2.close_required_keys(
        schema, expanded_tables, expanded_columns
    )

    protected = set(required_columns)
    protected |= router_columns_in_scope
    protected |= bridge_columns_in_scope
    protected |= {
        (table, pk)
        for table in expanded_tables
        for pk in schema.tables[table].pk
    }
    protected |= {
        (fk["left_table"], fk["left_column"])
        for fk in schema.fks
        if fk["left_table"] in expanded_tables and fk["right_table"] in expanded_tables
    }
    protected |= {
        (fk["right_table"], fk["right_column"])
        for fk in schema.fks
        if fk["left_table"] in expanded_tables and fk["right_table"] in expanded_tables
    }

    max_columns = min(48, max(18, 7 * len(expanded_tables)))
    max_columns = max(max_columns, len(protected))
    if len(expanded_columns) > max_columns:
        ordered = sorted(
            expanded_columns,
            key=lambda pair: (
                0 if pair in protected else 1,
                -column_scores.get(pair, 0.0),
                0 if pair[0] in required_tables else 1,
                pair,
            ),
        )
        expanded_columns = set(ordered[:max_columns])
        expanded_columns = r2.close_required_keys(
            schema, expanded_tables, expanded_columns
        )

    # Lexical groups are computed only from the bounded, specific columns.
    lexical_column_groups: dict[str, list[str]] = {}
    for table, column in expanded_columns:
        info = schema.tables[table].columns[column]
        tokens = (
            token_set(column, lexical_stopwords)
            | token_set(info.description, lexical_stopwords)
        ) - generic_table_terms
        for token in tokens & specific_q_tokens:
            lexical_column_groups.setdefault(token, []).append(f"{table}.{column}")
    lexical_groups = [
        {
            "concept": token,
            "candidates": sorted(dict.fromkeys(candidates))[:4],
            "reason": "Question term matches multiple columns in the bounded Expanded schema.",
            "origin": "lexical",
        }
        for token, candidates in sorted(lexical_column_groups.items())
        if len(dict.fromkeys(candidates)) >= 2
    ][:3]

    included_bridge_tables = sorted(set(expanded_tables) & bridge_tables)
    included_bridge_paths = []
    for path in bridge_paths:
        if all(node in expanded_tables for node in path["intermediates"]):
            included_bridge_paths.append(path)

    return {
        "tables": expanded_tables,
        "columns": expanded_columns,
        "extra_tables": sorted(expanded_tables - required_tables),
        "router_extra_tables": [t for t in router_extra_tables if t in expanded_tables],
        "lexical_extra_tables": [t for t in lexical_extra_tables if t in expanded_tables],
        "bridge_tables": included_bridge_tables,
        "bridge_columns": sorted(f"{t}.{c}" for t, c in bridge_columns_in_scope),
        "bridge_paths": included_bridge_paths,
        "router_ambiguity_groups": ranked_router_groups,
        "selected_ambiguity_groups": ranked_router_groups[:MAX_SELECTED_AMBIGUITY_GROUPS],
        "lexical_ambiguity_groups": lexical_groups,
    }


def choose_forced_hypotheses(
    ranked_groups: list[dict[str, Any]],
    bridge_paths: list[dict[str, Any]],
    expanded_tables: set[str],
    required_tables: set[str],
    max_hypotheses: int = MAX_FORCED_HYPOTHESES,
) -> list[dict[str, Any]]:
    """Create explicit semantic hypotheses for separate SQL generations."""
    forced: list[dict[str, Any]] = []
    seen_candidates: set[tuple[str, str]] = set()

    def append_hypothesis(item: dict[str, Any]) -> None:
        key = (item["kind"], str(item["candidate"]))
        if key in seen_candidates or len(forced) >= max_hypotheses:
            return
        seen_candidates.add(key)
        forced.append(item)

    # Bridge hypotheses are highest priority because they encode data-integrity
    # paths that a model tends to bypass.
    for path in bridge_paths[:1]:
        intermediates = path["intermediates"]
        path_text = " -> ".join(path["nodes"])
        join_edges = "; ".join(
            f"{edge['left_table']}.{edge['left_column']} = "
            f"{edge['right_table']}.{edge['right_column']}"
            for edge in path["edges"]
        )
        append_hypothesis(
            {
                "kind": "bridge",
                "concept": "bridge_join_path",
                "candidate": ", ".join(intermediates),
                "path": path_text,
                "join_edges": join_edges,
                "rule": (
                    f"You MUST join {path['source']} to {path['target']} through "
                    f"the declared path {path_text}. Include the intermediate "
                    f"table(s) {', '.join(intermediates)} and use the FK joins: "
                    f"{join_edges}. Do not bypass the bridge table(s) with a "
                    "direct join."
                ),
            }
        )

    for group_rank, group in enumerate(ranked_groups[:MAX_SELECTED_AMBIGUITY_GROUPS]):
        valid = [
            candidate
            for candidate in group.get("candidates", [])
            if "." in candidate and candidate.split(".", 1)[0] in expanded_tables
        ]
        if not valid:
            continue

        primary = valid[0]
        primary_table = primary.split(".", 1)[0]

        # Prefer an alternative in a non-required table, then one in another
        # table, then the next column in the same table.
        alternatives = valid[1:]
        selected_alt = None
        for candidate in alternatives:
            table = candidate.split(".", 1)[0]
            if table not in required_tables and table != primary_table:
                selected_alt = candidate
                break
        if selected_alt is None:
            for candidate in alternatives:
                table = candidate.split(".", 1)[0]
                if table != primary_table:
                    selected_alt = candidate
                    break
        if selected_alt is None and alternatives:
            selected_alt = alternatives[0]

        for candidate in [primary, selected_alt]:
            if not candidate:
                continue
            append_hypothesis(
                {
                    "kind": "column",
                    "group_rank": group_rank + 1,
                    "relevance": group.get("relevance", 0.0),
                    "concept": str(group.get("concept", "ambiguity")),
                    "candidate": candidate,
                    "primary_candidate": primary,
                    "rule": (
                        f"You MUST use {candidate} as the leading interpretation "
                        f"for the concept '{group.get('concept', 'ambiguity')}'. "
                        f"Generate SQL that specifically exercises {candidate}; "
                        "do not silently substitute the primary or another "
                        "candidate from the same ambiguity group."
                    ),
                }
            )
        if len(forced) >= max_hypotheses:
            break
    return forced[:max_hypotheses]


def extract_sql_v3(r2, text: str) -> str:
    """Extract the final executable-looking SQL from a model response."""
    text = (text or "").strip()
    blocks = re.findall(r"```(?:sql)?\s*(.*?)```", text, flags=re.I | re.S)
    for block in reversed(blocks):
        candidate = r2.clean_sql(block)
        if not candidate:
            continue
        try:
            r2.sqlglot.parse_one(candidate, read="sqlite")
            return candidate
        except Exception:
            continue

    candidate = r2.clean_sql(text)
    try:
        r2.sqlglot.parse_one(candidate, read="sqlite")
        return candidate
    except Exception:
        pass

    lines = text.splitlines()
    for start in range(len(lines)):
        if re.match(r"^\s*(SELECT|WITH)\b", lines[start], flags=re.I):
            tail = "\n".join(lines[start:]).strip()
            sql = r2.clean_sql(tail)
            try:
                r2.sqlglot.parse_one(sql, read="sqlite")
                if sql:
                    return sql
            except Exception:
                continue
    return candidate


FORCED_SQL_SYSTEM = """You are a Text-to-SQL expert.
You are evaluating one explicit schema-semantic hypothesis. Follow the forced
hypothesis instruction literally while producing valid SQLite SQL.
Use only the supplied schema. Return exactly one complete executable SELECT or
WITH statement. No markdown, no explanation.
"""


def make_forced_prompt(
    question: dict[str, Any],
    schema_text: str,
    hypothesis: dict[str, Any],
) -> str:
    return (
        f"Question:\n{question['question']}\n\n"
        f"Evidence:\n{question.get('evidence') or ''}\n\n"
        f"Schema:\n{schema_text}\n\n"
        f"FORCED HYPOTHESIS:\n"
        f"Type: {hypothesis['kind']}\n"
        f"Concept: {hypothesis['concept']}\n"
        f"Candidate: {hypothesis['candidate']}\n"
        f"Rule: {hypothesis['rule']}\n"
        "You may add other required columns/tables for a complete query, but "
        "you must keep the designated candidate/path as the governing "
        "interpretation."
    )


def unique_judge_candidates(
    candidates: list[dict[str, Any]],
) -> tuple[list[dict[str, Any]], dict[str, str]]:
    """Hide candidate origins and collapse exact-duplicate SQL for judging."""
    entries: list[dict[str, Any]] = []
    alias_to_internal: dict[str, str] = {}
    seen_sql: set[str] = set()

    for candidate in candidates:
        sql = candidate.get("sql") or ""
        normalized = re.sub(r"\s+", " ", sql).strip().rstrip(";").lower()
        if normalized and normalized in seen_sql:
            continue
        if normalized:
            seen_sql.add(normalized)
        alias = f"C{len(entries) + 1}"
        entries.append({**candidate, "judge_alias": alias})
        alias_to_internal[alias] = candidate["candidate_id"]
    return entries, alias_to_internal


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument(
        "--indices",
        default="130,349,602,1061,1113,1243,1287,259,81,908",
    )
    parser.add_argument(
        "--output",
        default=str(PACKAGE_DIR / "runs" / "schema_router_v3_results.jsonl"),
    )
    parser.add_argument("--workers", type=int, default=2)
    parser.add_argument(
        "--router-code",
        default=str(PACKAGE_DIR / "schema_router_v2_experiment.py"),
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

    r2 = load_router_v2(Path(args.router_code))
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

    def generate_one(
        question: dict[str, Any],
        schema_text: str,
        prompt: str | None = None,
        system_prompt: str | None = None,
    ):
        """Use only Opus. No DeepSeek calls exist in this experiment."""
        user = prompt
        if user is None:
            user = (
                f"Question:\n{question['question']}\n\n"
                f"Evidence:\n{question.get('evidence') or ''}\n\n"
                f"Schema:\n{schema_text}"
            )
        last_error = ""
        for _ in range(2):
            try:
                raw, usage = experiment.opus(
                    system_prompt or r2.SQL_SYSTEM,
                    user,
                    1800,
                )
                sql = extract_sql_v3(r2, raw)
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
                raw, usage = experiment.opus(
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

        expansion = expand_for_question_v3(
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

        forced = choose_forced_hypotheses(
            expansion["selected_ambiguity_groups"],
            expansion["bridge_paths"],
            expanded_tables,
            required_tables,
        )

        jobs = [("A", "expanded", None, None)]
        if (
            minimal_tables != expanded_tables
            or minimal_columns != expanded_columns
        ):
            jobs.append(("B", "minimal", None, None))
        for number, hypothesis in enumerate(forced, start=1):
            jobs.append(
                (
                    f"F{number}",
                    "forced",
                    make_forced_prompt(question, expanded_schema, hypothesis),
                    FORCED_SQL_SYSTEM,
                )
            )

        generated: dict[str, tuple[str, dict[str, Any]]] = {}
        with ThreadPoolExecutor(max_workers=min(4, len(jobs))) as pool:
            futures = {}
            for candidate_id, tag, prompt, system_prompt in jobs:
                if tag == "expanded":
                    schema_text = expanded_schema
                elif tag == "minimal":
                    schema_text = minimal_schema
                else:
                    schema_text = expanded_schema
                future = pool.submit(
                    generate_one,
                    question,
                    schema_text,
                    prompt,
                    system_prompt,
                )
                futures[future] = (candidate_id, tag, prompt, system_prompt)
            for future in as_completed(futures):
                candidate_id, tag, _, _ = futures[future]
                generated[candidate_id] = future.result()

        candidate_specs: list[dict[str, Any]] = []
        for candidate_id, tag, _, _ in jobs:
            sql, usage = generated[candidate_id]
            hypothesis = None
            if candidate_id.startswith("F"):
                hypothesis = forced[int(candidate_id[1:]) - 1]
            candidate_specs.append(
                {
                    "candidate_id": candidate_id,
                    "tag": tag,
                    "model": "opus",
                    "sql": sql,
                    "usage": usage,
                    "hypothesis": hypothesis,
                }
            )

        candidates: list[dict[str, Any]] = []
        for item in candidate_specs:
            execution = r2.execute_sql(item["sql"], db_path)
            candidates.append(
                {
                    **item,
                    "execution": execution,
                    "result_signature": r2.result_signature(execution),
                }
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
            else {"ok": False, "columns": [], "rows": [], "error": "missing_cleaned_gold"}
        )

        judge_candidates, alias_to_internal = unique_judge_candidates(candidates)
        blind = []
        for candidate in judge_candidates:
            execution = candidate["execution"]
            blind.append(
                {
                    "candidate_id": candidate["judge_alias"],
                    "sql": candidate["sql"],
                    "execution": {
                        "ok": execution.get("ok"),
                        "columns": execution.get("columns"),
                        "row_count": execution.get("row_count"),
                        "sample_rows": [
                            list(row) for row in (execution.get("rows") or [])[:20]
                        ],
                        "sample_truncated": bool(
                            (execution.get("row_count") or 0) > 20
                        ),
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
        judge_raw, judge_usage = experiment.opus(
            r2.JUDGE_SYSTEM, judge_user, 2400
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
        selected_internal_id = alias_to_internal.get(judge_alias)
        chosen = next(
            (
                candidate
                for candidate in candidates
                if candidate["candidate_id"] == selected_internal_id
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
            "router_usage": router_usages,
            "expansion": {
                **expansion,
                "tables": sorted(expansion["tables"]),
                "columns": sorted(
                    f"{table}.{column}" for table, column in expansion["columns"]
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
            "candidates": candidates,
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
            "judge": judge,
            "judge_alias_to_internal": alias_to_internal,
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
                "hypothesis": chosen.get("hypothesis"),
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
                record = {"index": index, "error": f"{type(exc).__name__}: {exc}"}
            records.append(record)
            with output.open("a", encoding="utf-8") as stream:
                stream.write(
                    json.dumps(record, ensure_ascii=False, default=str) + "\n"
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
                            "expanded_tables": record["expanded_tables"],
                            "forced_count": len(record["forced_hypotheses"]),
                            "chars": {
                                "full": record["full_chars"],
                                "minimal": record["minimal_chars"],
                                "expanded": record["expanded_chars"],
                            },
                            "signatures": record["unique_result_signatures"],
                            "old_any": record["old_any_correct"],
                            "old_judge": record["old_judge_correct"],
                            "clean_any": record["cleaned_any_correct"],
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
