#!/usr/bin/env python3
"""forge_v3: evidence-driven ambiguity branching for failed BIRD questions.

This module is the experimental successor to candidate_forge.py (forge_v2).
It executes three changes motivated by the full dev1534 error diagnosis:

1. Database tools:
   - every question gets a compact, lossless-enough schema catalog;
   - lexical candidate columns are profiled with the sandboxed sqlite_peek
     implementation and cached per database in a persistent JSON profile store;
   - the agents can request additional column profiles and hypothesis-driven
     read-only SQL probes. Probe errors are returned as observations and can be
     corrected in the next evidence round.
2. Question understanding without premature uniqueness:
   - Explore enumerates competing interpretations instead of immediately
     committing to one semantic specification;
   - Adjudicate uses actual profiles/probe observations to resolve what data can
     decide, and emits up to four explicit candidate branches when a material
     convention remains unresolved.
   - A clean-room Solver writes one SQL per branch. Branches are not collapsed.
3. Validation independent of a locked specification:
   - candidates are executed in the read-only sqlite_tools sandbox;
   - a Validator compares each branch's SQL and actual result against the
     question, Evidence, observed facts and the branch assumptions, may request
     up to two verification probes, and may repair only with concrete evidence;
   - repairs are executed again and checked by a final Validator pass.

The generation path never reads the ``SQL`` (gold) field of dev questions.
All outputs are candidate pools; selection is intentionally left to a separate
experiment so candidate-generation quality can be measured without gold-based
selection leakage.
"""

from __future__ import annotations

import argparse
import copy
import json
import os
import re
import sys
import threading
import time
from collections import defaultdict
from concurrent.futures import ThreadPoolExecutor, as_completed
from pathlib import Path
from typing import Any

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from keen_overall_v2_4 import agent as A  # noqa: E402
from keen_overall_v2_6 import selector_v26 as S26  # noqa: E402
from keen_overall_v2_7 import candidate_forge as CF  # noqa: E402
from keen_overall_v2_7 import execution_repair as ER  # noqa: E402
from keen_overall_v2_7.understanding_council import UnderstandingCouncil  # noqa: E402


STOPWORDS = {
    "the", "and", "for", "with", "that", "this", "from", "into", "onto", "are",
    "was", "were", "what", "which", "who", "whom", "whose", "how", "many",
    "much", "has", "have", "had", "their", "there", "they", "them", "than",
    "then", "each", "all", "any", "not", "but", "its", "his", "her", "our",
    "you", "your", "does", "did", "can", "could", "should", "would", "will",
    "between", "over", "under", "above", "below", "more", "most", "less",
    "least", "number", "name", "names", "list", "give", "state", "please",
}


EXPLORE_V3_SYSTEM = """You are a database forensics agent for SQLite BIRD questions.
A prior SQL is known WRONG, but its gold answer is hidden. Do not guess from the
prior SQL alone. Read the Question, Evidence, compact M-Schema, already executed
column profiles, prior SQL, and the prior SQL's actual result/error.

Your task in this stage:
1. Diagnose plausible defects in the prior SQL.
2. Enumerate material competing interpretations. For every ambiguity list at
   least two concrete schema-grounded options. Focus on:
   - which source column/expression answers one requested output item;
   - whether output is code vs label, separate columns vs concatenation;
   - driving entity and row grain (e.g. entity deduplication vs one row per
     observation); required/optional joins and 1:N fan-out;
   - filters/quantifiers, NULL/empty/zero groups, strict/inclusive bounds;
   - aggregation unit, denominator and DISTINCT scope;
   - temporal anchor/format/boundary and superlative tie/LIMIT behavior.
3. Request evidence that discriminates options. You may profile up to FOUR
   additional table columns and execute up to FOUR compact read-only SELECT
   probes. Prefer aggregates/value domains/cardinality/boundary counts over
   returning long row lists. Never request writes/DDL/PRAGMA.

Do not force a single answer yet. Return strict JSON only:
{
  "failure_diagnosis": ["specific possible defect in prior SQL"],
  "ambiguities": [
    {
      "id": "A1",
      "phrase": "business phrase",
      "kind": "output|column_binding|join|grain|filter|aggregation|null|temporal|tie|rowset",
      "options": [
        {"id": "O1", "interpretation": "concrete SQL meaning", "sql_sketch": "..."},
        {"id": "O2", "interpretation": "alternative meaning", "sql_sketch": "..."}
      ],
      "material_impact": "how the answer/result shape changes",
      "testable_by_database": true
    }
  ],
  "columns_to_profile": [
    {"table": "table_name", "column": "column_name", "purpose": "..."}
  ],
  "probes": [
    {
      "ambiguity_id": "A1",
      "purpose": "...",
      "expected_discrimination": "what observed value/cardinality decides between options",
      "sql": "SELECT ..."
    }
  ]
}
Keep the response compact: at most 4 probes and each probe SQL <= 900 characters.
Prefer small aggregate/cardinality/value-domain queries; do not repeat schema text,
long derivations, or prior SQL. Always close the JSON object within the output budget."""


ADJUDICATE_V3_SYSTEM = """You are an evidence adjudicator for SQLite BIRD questions.
You receive the Question, Evidence, compact schema, prior failure, column
profiles, and actual rows/errors from executed read-only probes.

Rules:
1. Actual observations override model guesses. Adjudicate every ambiguity by id
   as resolved_by_data, resolved_by_evidence, or convention_unresolved.
   - resolved_by_data means probes prove an option impossible or two options are
     result-equivalent on the real data.
   - resolved_by_evidence means the Question/Evidence directly entails the
     choice, not merely that one guess sounds more natural.
   - convention_unresolved means the database shows the options MATERIALLY
     differ but cannot prove which answer convention the benchmark expects.
2. If a material ambiguity can still be tested by data, request follow-up work:
   up to THREE column profiles and up to THREE corrected/new read-only probes.
   For a failed probe, diagnose the error and rewrite it if still useful.
3. Preserve material ambiguity as candidate_branches. Branch-worthiness is
   asymmetric:
   - OUTPUT/COLUMN BINDING: when two schema columns or projections could answer
     a requested output item and yield different values or column counts (for
     example numeric code `DOC` vs text label `DOCType`, raw ID vs name,
     separate columns vs concatenation), retain the literal primary choice AND
     the most plausible alternative, even if one wording match seems slightly
     better. Lexical similarity alone does not remove benchmark convention risk.
     If the real column values differ, mark this `convention_unresolved` unless
     the Question literally names the exact schema identifier or Evidence gives
     an explicit `phrase refers to table.column` binding. A separate output
     ambiguity is MANDATORY in candidate_branches: B0 plus an alternative for it
     must consume at least two of the branch slots before any lower-priority
     input-column/filter variation.
   - GRAIN/JOIN/DENOMINATOR: if two schema-valid paths/grains produce different
     result sets and Question/Evidence do not explicitly name one, mark
     convention_unresolved and retain an alternative branch. Example: indirect
     account->district join vs direct client->district column; entity-dedup vs
     observation-row weighting.
   - SENTINEL/ZERO/NULL/FILTER POLICY: a schema note saying 0/NULL means missing
     supports a semantic interpretation, but if including the literal stored
     value vs excluding it changes the answer and neither Question nor Evidence
     explicitly says to exclude it, keep both as a material convention branch.
   - Do NOT branch for case/whitespace/trim alternatives when probes show only
     one matching value or identical results; do not branch for style, aliases,
     or immaterial choices.
4. Branch budget is at most FOUR total. Prioritize in this order:
   (a) direct output column/shape ambiguity;
   (b) row grain, denominator or join path;
   (c) sentinel/filter/tie policy.
   B0 is the primary minimal interpretation. For one or two independent binary
   material ambiguities, include single-flip branches and, when two remain
   independent and high-impact, their combined flip if budget allows (e.g. B0
   primary, B1/B2 each single flip, B3 both flips). Do not combine unrelated
   low-impact conventions. Primary/alternative must both be genuinely
   defensible; do not spend a branch slot on a secondary input-column variation
   if a direct output ambiguity is unresolved.
5. Each branch has explicit assumptions and a choice_map ambiguity_id -> option
   id. If everything material is truly result-equivalent or explicit evidence
   resolves it, emit exactly one B0.

Return strict JSON only:
{
  "ambiguity_ledger": [
    {
      "id": "A1",
      "status": "resolved_by_data|resolved_by_evidence|convention_unresolved",
      "selected_option": "O1 or null",
      "viable_options": ["O1", "O2"],
      "observed_evidence": "concrete values/counts/domains or source wording",
      "decision_basis": "..."
    }
  ],
  "candidate_branches": [
    {
      "branch_id": "B0",
      "priority": 1,
      "assumptions": ["explicit assumption this SQL will implement"],
      "choice_map": {"A1": "O1"},
      "rationale": "why this branch is defensible"
    }
  ],
  "questions_still_uncertain": ["..."],
  "columns_to_profile": [{"table": "...", "column": "...", "purpose": "..."}],
  "probes": [{"ambiguity_id":"A1","purpose":"...","expected_discrimination":"...","sql":"SELECT ..."}]
}
Concision is mandatory: at most TWO follow-up probes, each SQL <= 900 characters;
assumptions and rationale <= 220 characters each; observed_evidence <= 350 chars.
Do not repeat prior SQL or probe rows verbatim. Prefer finalizing branches now over
writing long diagnostic queries; always close the JSON object within the budget."""


RECONCILE_V3_SYSTEM = """You are reconciling a SQLite BIRD ambiguity ledger after a second
round of actual column profiles/probe observations. Observations override all
earlier guesses. No more tool requests are allowed in this stage.

Update the ledger, remove any branch contradicted by data, and retain at most
FOUR materially distinct defensible branches. B0 is the primary interpretation
most directly grounded in Question, Evidence, schema and observations. If all
material ambiguity was resolved, return only B0. Return the same strict JSON
shape as before: {"ambiguity_ledger":[],"candidate_branches":[],"questions_still_uncertain":[],"columns_to_profile":[],"probes":[]}."""


SOLVER_V3_SYSTEM = """You are an independent clean-room SQLite solver.
Use ONLY the Question, Evidence, compact M-Schema, observed database facts, and
the candidate_branches supplied below. The prior failed SQL is intentionally not
shown to you.

For EVERY branch_id in candidate_branches, write one complete read-only SQLite
WITH/SELECT SQL that implements that branch's assumptions literally. Distinct
branches exist to preserve material ambiguity: do not collapse or silently merge
them. Do not invent extra output columns, filters, DISTINCT, LIMIT or joins that
are not entailed by Question/Evidence/the branch assumptions.

Return strict JSON only:
{
  "candidates": [
    {
      "branch_id": "B0",
      "sql": "complete WITH/SELECT statement",
      "clause_map": [
        {"requirement": "output column / join / filter / grain / aggregate / temporal / tie",
         "sql_fragment": "exact fragment implementing it"}
      ],
      "self_check": ["..."]
    }
  ]
}"""


VALIDATOR_V3_SYSTEM = """You are an independent SQL validation and repair agent for SQLite.
You are NOT bound to a prematurely locked semantic specification. Independently
check each candidate SQL and its ACTUAL execution result against the Question,
Evidence, compact M-Schema, observed column profiles/probes, and that candidate
branch's explicit assumptions.

Validation protocol:
1. Static SQL checks: executable read-only query, source tables/columns, joins,
   filters/quantifiers, grouping/aggregation, DISTINCT scope, output projection,
   temporal expressions, LIMIT/ties.
2. Execution checks: columns/types/row count, empty results, unexpected NULLs or
   duplicates, denominator/grain, boundary or tie behavior, value domains.
3. Counterfactual checks: reason which concrete mutation would falsify the SQL
   (e.g. drop DISTINCT, change join type, make bound inclusive, recount rows vs
   distinct entities) and whether actual observed facts expose a mismatch.
4. A difference between branches is NOT itself a defect: each branch is checked
   against its own stated assumption. Report a confirmed defect only when a
   question/Evidence requirement or real observation contradicts the candidate.
5. You may request up to TWO shared read-only verification probes to settle a
   concrete doubt. If a candidate has a confirmed defect and you can repair it,
   return a complete corrected SQL in final_sql. Otherwise return the original
   SQL unchanged with verdict supported. Do not make stylistic edits.

Return strict JSON only:
{
  "candidate_reviews": [
    {
      "branch_id": "B0",
      "verdict": "supported|repaired|uncertain",
      "final_sql": "complete SQL to keep after this review",
      "checks": [
        {"requirement": "...", "status": "pass|fail|unknown", "observed": "..."}
      ],
      "defects": [
        {"requirement": "...", "observed": "...", "expected": "...", "evidence": "..."}
      ],
      "confidence": 0.0
    }
  ],
  "probes": [
    {"purpose":"...","tests":"which concrete doubt","sql":"SELECT ..."}
  ],
  "preferred_branch_id": "B0 or null",
  "reason": "..."
}"""


FINAL_VALIDATOR_V3_SYSTEM = """You are finalizing the independent validation of a SQLite candidate
pool. You receive the original solver candidates, the first validation reviews,
the actual results of any verification probes, and the current SQL/execution for
each branch (including proposed repairs).

For every branch, decide whether the current SQL is supported by Question,
Evidence, observed database facts, and that branch's assumption. Keep it if
supported; otherwise return one concrete evidence-grounded repair in final_sql.
Do not reject a branch merely because another branch gives a different answer
under a different unresolved assumption. No new probes are allowed.

Return strict JSON only with the same candidate_reviews shape as the first
review, plus preferred_branch_id and reason:
{
  "candidate_reviews":[
    {"branch_id":"B0","verdict":"supported|repaired|uncertain","final_sql":"...",
     "checks":[{"requirement":"...","status":"pass|fail|unknown","observed":"..."}],
     "defects":[{"requirement":"...","observed":"...","expected":"...","evidence":"..."}],
     "confidence":0.0}
  ],
  "preferred_branch_id":"B0 or null",
  "reason":"..."
}"""


def compress_mschema(schema_text: str) -> str:
    """Compress M-Schema prose while preserving every table/column and key stats."""
    lines: list[str] = []
    for raw in (schema_text or "").splitlines():
        line = raw.rstrip()
        if line.startswith("# Table:") or line.startswith("[Foreign Keys]"):
            lines.append(line)
            continue
        col = re.match(r"^\s{2}(.+?):(TEXT|INTEGER|REAL|DATE)(.*)$", line)
        if col:
            name, typ, tail = col.groups()
            flags: list[str] = []
            if re.search(r"\bPK\b", tail):
                flags.append("PK")
            if "Not Null" in tail:
                flags.append("NOT NULL")
            elif "Nullable" in tail:
                flags.append("NULL")
            lines.append(f"  {name}:{typ}" + (f" [{','.join(flags)}]" if flags else ""))
            continue
        desc = re.match(r"^\s+\[Description\]\s*(.*)$", line)
        if desc:
            text = desc.group(1).strip()
            if text and text not in {"N/A", "not useful"}:
                lines.append("    desc: " + text[:220])
            continue
        obs = re.match(r"^\s+\[Observed\]\s*(.*)$", line)
        if obs:
            text = obs.group(1)
            bits: list[str] = []
            for key in ("Distinct", "Nulls"):
                m = re.search(rf"\b{key}=([^;]+)", text)
                if m:
                    bits.append(f"{key}={m.group(1).strip()}")
            domain = re.search(r"\bDomain=(\[[^\]]*\])", text)
            top = re.search(r"\bTop=(\[[^\]]*\])", text)
            mn = re.search(r"\bMin=([^;]+)", text)
            mx = re.search(r"\bMax=([^;]+)", text)
            if domain:
                bits.append("Domain=" + domain.group(1)[:240])
            elif top:
                bits.append("Top=" + top.group(1)[:240])
            if mn and mx:
                bits.append(f"Range={mn.group(1).strip()}..{mx.group(1).strip()}")
            if bits:
                lines.append("    stats: " + "; ".join(bits))
            continue
        if line.startswith("  [Relation]") or line.startswith("  [Table Summary]"):
            lines.append(line[:260])
            continue
    compressed = "\n".join(lines)
    raw_text = schema_text or ""
    if not compressed or len(compressed) > len(raw_text):
        return raw_text
    return compressed


def parse_catalog(schema_text: str) -> dict[str, list[str]]:
    tables: dict[str, list[str]] = {}
    current: str | None = None
    for line in (schema_text or "").splitlines():
        th = re.match(r"^# Table:\s*([^\s|]+)", line)
        if th:
            current = th.group(1).strip()
            tables[current] = []
            continue
        if current:
            cm = re.match(r"^\s{2}(.+?):(TEXT|INTEGER|REAL|DATE)(?:\s|$)", line)
            if cm:
                tables[current].append(cm.group(1).strip().strip("`\"[]"))
    return tables


def suggest_profile_targets(
    question: str, evidence: str, schema_text: str, max_targets: int = 6
) -> list[dict[str, str]]:
    q = (question + " " + evidence).lower()
    tokens = {
        t for t in re.findall(r"[a-z][a-z0-9]+", q)
        if len(t) >= 3 and t not in STOPWORDS
    }
    scored: list[tuple[int, int, str, str]] = []
    catalog = parse_catalog(schema_text)
    for table, cols in catalog.items():
        t_tokens = set(re.findall(r"[a-z0-9]+", table.lower()))
        table_hit = bool(t_tokens & tokens)
        lowered = q
        for col in cols:
            c_norm = re.sub(r"[^a-z0-9]+", " ", col.lower()).strip()
            c_parts = {p for p in c_norm.split() if len(p) >= 3 and p not in STOPWORDS}
            score = len(c_parts & tokens)
            if c_norm and len(c_norm) >= 4 and c_norm in lowered:
                score += 3
            if table_hit:
                score += 1
            if score >= 2:
                scored.append((score, len(c_parts), table, col))
    scored.sort(key=lambda x: (-x[0], x[1], x[2], x[3]))
    out: list[dict[str, str]] = []
    used: set[tuple[str, str]] = set()
    for _, _, table, col in scored:
        key = (table.lower(), col.lower())
        if key in used:
            continue
        used.add(key)
        out.append({"table": table, "column": col, "purpose": "lexically relevant to question/evidence"})
        if len(out) >= max_targets:
            break
    return out


def normalize_profile_targets(
    value: Any, catalog: dict[str, list[str]], max_targets: int = 4
) -> list[dict[str, str]]:
    lookup: dict[str, dict[str, str]] = {
        t.lower(): {c.lower(): c for c in cols} for t, cols in catalog.items()
    }
    output: list[dict[str, str]] = []
    seen: set[tuple[str, str]] = set()
    if isinstance(value, dict):
        value = [value]
    for item in value or []:
        if isinstance(item, str) and "." in item:
            table_req, col_req = item.split(".", 1)
            purpose = "agent requested profile"
        elif isinstance(item, dict):
            table_req = str(item.get("table") or item.get("table_name") or "")
            col_req = str(item.get("column") or item.get("column_name") or "")
            purpose = str(item.get("purpose") or "agent requested profile")[:180]
        else:
            continue
        tkey = table_req.strip().lower()
        ckey = col_req.strip().lower()
        if tkey not in lookup or ckey not in lookup[tkey]:
            continue
        table, col = table_req.strip(), lookup[tkey][ckey]
        if (tkey, ckey) in seen:
            continue
        seen.add((tkey, ckey))
        output.append({"table": table, "column": col, "purpose": purpose})
        if len(output) >= max_targets:
            break
    return output


def slim_profile(payload: dict[str, Any]) -> dict[str, Any]:
    return {
        "type": payload.get("type"),
        "nulls": payload.get("nulls"),
        "distinct": payload.get("distinct"),
        "min": payload.get("min"),
        "max": payload.get("max"),
        "top_values": (payload.get("top_values") or [])[:8],
        "samples": (payload.get("samples") or [])[:3],
        "chars": payload.get("chars"),
    }


class ProfileCache:
    """Persistent, thread-safe cache of sandboxed sqlite_peek column profiles."""

    def __init__(self, path: Path):
        self.path = path
        self.lock = threading.Lock()
        self.data: dict[str, Any] = {}
        if path.exists():
            try:
                loaded = json.loads(path.read_text(encoding="utf-8"))
                if isinstance(loaded, dict):
                    self.data = loaded
            except Exception:
                self.data = {}

    def _save_locked(self) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        tmp = self.path.with_suffix(self.path.suffix + ".tmp")
        tmp.write_text(json.dumps(self.data, ensure_ascii=False), encoding="utf-8")
        os.replace(tmp, self.path)

    def ensure(
        self,
        db_id: str,
        db_file: Path,
        targets: list[dict[str, str]],
    ) -> list[dict[str, Any]]:
        by_table: dict[str, list[str]] = defaultdict(list)
        with self.lock:
            dbcache = self.data.setdefault(db_id, {"columns": {}})
            cols_cache = dbcache.setdefault("columns", {})
            missing: list[tuple[str, str, str]] = []
            found: list[tuple[str, str, str, dict[str, Any]]] = []
            for target in targets:
                table, col = target["table"], target["column"]
                key = f"{table.lower()}.{col.lower()}"
                purpose = str(target.get("purpose") or "")
                if key in cols_cache:
                    found.append((table, col, purpose, cols_cache[key]))
                    continue
                missing.append((table, col, purpose))
                if col not in by_table[table]:
                    by_table[table].append(col)

        new_profiles: dict[str, dict[str, Any]] = {}
        if by_table:
            for table, cols in by_table.items():
                started = time.time()
                try:
                    raw = A.st.sqlite_peek(
                        db_file,
                        table,
                        cols,
                        limit=5,
                        db_id=db_id,
                        timeout=20.0,
                        max_output_chars=6000,
                    )
                except Exception as exc:  # noqa: BLE001
                    raw = {"error": {"message": f"{type(exc).__name__}: {str(exc)[:240]}"}}
                elapsed = round((time.time() - started) * 1000, 1)
                if isinstance(raw, dict) and "error" in raw:
                    for col in cols:
                        new_profiles[f"{table.lower()}.{col.lower()}"] = {
                            "error": str(raw.get("error"))[:300],
                            "elapsed_ms": elapsed,
                        }
                elif isinstance(raw, dict):
                    scan = raw.get("_scan") or {}
                    for col in cols:
                        profile = raw.get(col)
                        if profile is None:
                            # Column resolution may return different case.
                            for actual, value in raw.items():
                                if actual.lower() == col.lower():
                                    profile = value
                                    break
                        new_profiles[f"{table.lower()}.{col.lower()}"] = {
                            "profile": slim_profile(profile) if isinstance(profile, dict) else profile,
                            "scan": scan,
                            "elapsed_ms": elapsed,
                        }
        with self.lock:
            dbcache = self.data.setdefault(db_id, {"columns": {}})
            cols_cache = dbcache.setdefault("columns", {})
            cols_cache.update(new_profiles)
            if new_profiles:
                try:
                    self._save_locked()
                except Exception:
                    pass
            for table, col, purpose in missing:
                item = cols_cache.get(f"{table.lower()}.{col.lower()}")
                if item is not None:
                    found.append((table, col, purpose, item))

        result: list[dict[str, Any]] = []
        seen: set[tuple[str, str]] = set()
        for table, col, purpose, item in found:
            key = (table.lower(), col.lower())
            if key in seen:
                continue
            seen.add(key)
            result.append(
                {
                    "table": table,
                    "column": col,
                    "purpose": purpose,
                    **copy.deepcopy(item),
                }
            )
        return result


def compact_execution(execution: dict[str, Any], sample_rows: int = 12) -> dict[str, Any]:
    rows = execution.get("rows")
    if rows is None:
        rows = execution.get("sample_rows") or []
    return {
        "ok": bool(execution.get("ok")),
        "columns": execution.get("columns") or [],
        "row_count": execution.get("row_count"),
        "truncated": bool(execution.get("truncated")),
        "output_truncated": bool(execution.get("output_truncated")),
        "sample_rows": [list(row) for row in rows[:sample_rows]],
        "error": str(execution.get("error") or "")[:500],
    }


def execute_database_sql(
    sql: str,
    db_file: Path,
    db_id: str,
    max_rows: int = 30,
) -> tuple[dict[str, Any], float]:
    started = time.time()
    try:
        execution = A.v2_execute_sql(sql, db_file, db_id, max_rows=max_rows)
    except Exception as exc:  # noqa: BLE001
        execution = {
            "ok": False,
            "columns": [],
            "rows": [],
            "row_count": None,
            "error": f"{type(exc).__name__}: {str(exc)[:300]}",
        }
    elapsed_ms = round((time.time() - started) * 1000, 1)
    return compact_execution(execution, sample_rows=min(20, max_rows)), elapsed_ms


def execute_probes(
    probes: Any,
    db_file: Path,
    db_id: str,
    max_probes: int = 4,
) -> list[dict[str, Any]]:
    output: list[dict[str, Any]] = []
    if isinstance(probes, dict):
        probes = [probes]
    for probe in (probes or [])[:max_probes]:
        if isinstance(probe, str):
            probe = {"purpose": "diagnostic probe", "sql": probe}
        if not isinstance(probe, dict):
            continue
        sql = str(probe.get("sql") or "").strip()
        if not sql or not sql.lower().lstrip().startswith(("select", "with")):
            continue
        execution, elapsed_ms = execute_database_sql(sql, db_file, db_id, max_rows=30)
        output.append(
            {
                "ambiguity_id": str(probe.get("ambiguity_id") or "")[:64],
                "purpose": str(probe.get("purpose") or "")[:260],
                "expected_discrimination": str(probe.get("expected_discrimination") or "")[:300],
                "sql": sql,
                "execution": execution,
                "elapsed_ms": elapsed_ms,
            }
        )
    return output


def normalize_branches(adjudication: dict[str, Any], max_branches: int = 4) -> list[dict[str, Any]]:
    raw = adjudication.get("candidate_branches") or adjudication.get("branches") or []
    branches: list[dict[str, Any]] = []
    seen: set[str] = set()
    for idx, item in enumerate(raw):
        if not isinstance(item, dict):
            continue
        bid = str(item.get("branch_id") or item.get("id") or f"B{idx}")
        if not re.fullmatch(r"[A-Za-z0-9_\-]{1,20}", bid):
            bid = f"B{len(branches)}"
        if bid.lower() in seen:
            continue
        seen.add(bid.lower())
        assumptions = item.get("assumptions") or []
        if isinstance(assumptions, str):
            assumptions = [assumptions]
        branches.append(
            {
                "branch_id": bid,
                "priority": int(item.get("priority") or (idx + 1)),
                "assumptions": [str(x)[:350] for x in assumptions[:8]],
                "choice_map": item.get("choice_map") if isinstance(item.get("choice_map"), dict) else {},
                "rationale": str(item.get("rationale") or "")[:500],
            }
        )
        if len(branches) >= max_branches:
            break
    if not branches:
        branches = [
            {
                "branch_id": "B0",
                "priority": 1,
                "assumptions": [
                    "Use the interpretation most directly grounded in Question, Evidence, schema and observed database facts."
                ],
                "choice_map": {},
                "rationale": "fallback primary branch",
            }
        ]
    branches.sort(key=lambda b: b["priority"])
    return branches


def first_text(obj: dict[str, Any], keys: tuple[str, ...]) -> str:
    for key in keys:
        value = obj.get(key)
        if isinstance(value, str) and value.strip():
            return value.strip()
    return ""


def review_map(obj: dict[str, Any] | None) -> dict[str, dict[str, Any]]:
    if not obj:
        return {}
    reviews = obj.get("candidate_reviews") or obj.get("reviews") or []
    result: dict[str, dict[str, Any]] = {}
    for item in reviews:
        if not isinstance(item, dict):
            continue
        bid = str(item.get("branch_id") or item.get("id") or "")
        if bid:
            result[bid.lower()] = item
    return result


def apply_validator_reviews(
    candidates: list[dict[str, Any]],
    reviews: dict[str, dict[str, Any]],
    db_file: Path,
    db_id: str,
) -> tuple[list[dict[str, Any]], bool]:
    needs_final = False
    for candidate in candidates:
        bid = candidate["branch_id"]
        review = reviews.get(bid.lower())
        if not review:
            candidate["validation"] = {
                "verdict": "unreviewed",
                "checks": [],
                "defects": [],
                "confidence": 0.0,
                "reason": "validator omitted this branch",
            }
            continue
        verdict = str(review.get("verdict") or review.get("decision") or "uncertain").lower()
        proposed = first_text(review, ("final_sql", "sql", "repaired_sql"))
        candidate["validation"] = {
            "verdict": verdict,
            "checks": review.get("checks") or review.get("checks_performed") or [],
            "defects": review.get("defects") or [],
            "confidence": review.get("confidence"),
            "reason": str(review.get("reason") or "")[:600],
        }
        if verdict in {"repaired", "repair", "uncertain"}:
            needs_final = True
        if proposed and proposed.strip().rstrip(";") != (candidate.get("sql") or "").strip().rstrip(";"):
            if verdict in {"repaired", "repair"}:
                probe_exec, probe_ms = execute_database_sql(proposed, db_file, db_id, max_rows=30)
                candidate["validation"]["proposed_sql"] = proposed
                candidate["validation"]["proposed_execution_ok"] = probe_exec.get("ok")
                if probe_exec.get("ok"):
                    candidate["sql"] = proposed
                    candidate["execution"] = probe_exec
                    candidate["changed_by_validation"] = True
                    needs_final = True
                else:
                    candidate["validation"]["repair_error"] = probe_exec.get("error")
                    needs_final = True
    return candidates, needs_final


def choose_selected(candidates: list[dict[str, Any]], preferred: str | None) -> dict[str, Any] | None:
    valid = [c for c in candidates if (c.get("execution") or {}).get("ok")]
    if not valid:
        return None
    if preferred:
        for c in valid:
            if c["branch_id"].lower() == preferred.lower():
                return c
    def score(c: dict[str, Any]) -> tuple[float, int]:
        conf = (c.get("validation") or {}).get("confidence")
        try:
            conf_f = float(conf)
        except Exception:
            conf_f = 0.0
        return (-conf_f, int(c.get("priority") or 99))
    return sorted(valid, key=score)[0]


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--questions", type=Path, required=True)
    parser.add_argument("--prior-results", type=Path, required=True)
    parser.add_argument("--schema-dir", type=Path, required=True)
    parser.add_argument("--db-root", type=Path, required=True)
    parser.add_argument("--subset-file", type=Path, required=True)
    parser.add_argument("--out", type=Path, required=True)
    parser.add_argument("--workers", type=int, default=4)
    parser.add_argument("--max-branches", type=int, default=4)
    parser.add_argument("--multi-understanding", action="store_true", help="run DeepSeek→GPT-6.1 Sol→Gemini 4 Neon requirements council before Explore")
    parser.add_argument("--openrouter-key-file", type=Path, default=Path("/home/ubuntu/.config/keenSQL/openrouter.key"))
    args = parser.parse_args()
    key = os.environ.get("DEEPSEEK_API_KEY", "").strip()
    if not key:
        raise SystemExit("DEEPSEEK_API_KEY is not set")
    S26.relax_readonly_values_validator()
    questions = {
        int(q["question_id"]): q
        for q in json.loads(args.questions.read_text(encoding="utf-8"))
    }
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
    profile_cache = ProfileCache(args.out / "db_profile_cache.json")
    council = None
    if args.multi_understanding:
        if not args.openrouter_key_file.exists():
            raise SystemExit(f"OpenRouter key file missing: {args.openrouter_key_file}")
        or_key = args.openrouter_key_file.read_text(encoding="utf-8").strip()
        if not or_key:
            raise SystemExit("OpenRouter key is empty")
        council = UnderstandingCouncil(llm, or_key, args.out / "understanding_cache")
    write_lock = threading.Lock()
    print(
        f"forge_v3: wanted={len(wanted)} cached={len(wanted) - len(pending)} pending={len(pending)} workers={args.workers}",
        flush=True,
    )

    def call_stage(
        stage: str,
        messages: list[dict[str, str]],
        raw_stages: dict[str, str],
        stage_telemetry: dict[str, Any],
        stage_secs: dict[str, float],
    ) -> dict[str, Any] | None:
        started = time.time()
        obj, raw, _, tele = CF.complete_json_strict(llm, messages)
        stage_secs[stage] = round(stage_secs.get(stage, 0.0) + time.time() - started, 3)
        stage_telemetry[stage] = tele
        raw_stages[stage] = raw[:12000]
        return obj if isinstance(obj, dict) else None

    def forge_one(index: int) -> dict[str, Any]:
        started = time.time()
        q = questions[index]
        old = prior[index]
        db_id = str(q["db_id"])
        db_file = args.db_root / db_id / f"{db_id}.sqlite"
        schema_raw = (args.schema_dir / f"{db_id}.txt").read_text(encoding="utf-8")
        schema = compress_mschema(schema_raw)
        catalog = parse_catalog(schema_raw)
        old_sql = str(old.get("selected_sql") or old.get("sql") or "")
        old_exec, old_ms = execute_database_sql(old_sql, db_file, db_id, max_rows=30)
        telemetry = A.new_telemetry()
        stage_telemetry: dict[str, Any] = {}
        stage_secs: dict[str, float] = {}
        raw_stages: dict[str, str] = {}
        base_common = (
            f"Question:\n{q['question']}\n\nEvidence:\n{q.get('evidence') or ''}\n\n"
            f"Compact M-Schema:\n{schema}"
        )
        failure_context = (
            f"\n\nPrior failed SQL:\n{old_sql}\n\n"
            "Actual prior execution (sandboxed, at most 20 preview rows):\n"
            + json.dumps(old_exec, ensure_ascii=False)
            + f"\nprior_query_elapsed_ms={old_ms}"
        )

        error = ""
        warnings: list[str] = []
        auto_targets = suggest_profile_targets(q["question"], q.get("evidence") or "", schema_raw, 6)
        pre_profiles = profile_cache.ensure(db_id, db_file, auto_targets)
        profiles1: list[dict[str, Any]] = []
        profiles2: list[dict[str, Any]] = []
        profiles_validation: list[dict[str, Any]] = []
        probes1: list[dict[str, Any]] = []
        probes2: list[dict[str, Any]] = []
        validation_probes: list[dict[str, Any]] = []
        ambiguity_ledger: list[dict[str, Any]] = []
        branches: list[dict[str, Any]] = []
        solver_pool: list[dict[str, Any]] = []
        candidates: list[dict[str, Any]] = []
        accepted_sql = old_sql
        selected_branch = ""
        final_review_obj: dict[str, Any] = {}
        validation1: dict[str, Any] = {}
        validation2: dict[str, Any] = {}
        confidence_preferred: str | None = None
        council_result: dict[str, Any] | None = None
        council_context = ""

        if council is not None:
            try:
                council_result = council.run(
                    index, q["question"], q.get("evidence") or "", schema, failure_context
                )
                for stage, value in council_result.get("stage_telemetry", {}).items():
                    stage_telemetry[stage] = value
                for stage, value in council_result.get("stage_secs", {}).items():
                    stage_secs[stage] = value
                council_context = (
                    "\n\nMULTI-MODEL UNDERSTANDING DOSSIER (DeepSeek primary → GPT-6.1 Sol challenge → Gemini 4 Neon adjudication). "
                    "Treat as a strong prior/checklist, but real database probes may overturn any claim:\n"
                    + json.dumps(council_result.get("dossier") or {}, ensure_ascii=False, indent=2)
                )
            except Exception as exc:  # noqa: BLE001
                warnings.append(f"understanding_council_failed:{type(exc).__name__}:{str(exc)[:200]}")

        try:
            # 1. Failure-aware hypothesis and evidence request generation.
            obj1 = call_stage(
                "explore",
                [
                    {"role": "system", "content": EXPLORE_V3_SYSTEM},
                    {
                        "role": "user",
                        "content": (
                            base_common
                            + council_context
                            + "\n\nPre-profiled candidate columns (sandboxed sqlite_peek, cached):\n"
                            + json.dumps(pre_profiles, ensure_ascii=False, indent=2)
                            + failure_context
                        ),
                    },
                ],
                raw_stages,
                stage_telemetry,
                stage_secs,
            )
            if not obj1:
                raise RuntimeError("explore_parse_failed")
            targets1 = normalize_profile_targets(obj1.get("columns_to_profile"), catalog, 4)
            profiles1 = profile_cache.ensure(db_id, db_file, targets1)
            probes1 = execute_probes(obj1.get("probes"), db_file, db_id, 4)

            # 2. Evidence adjudication: resolve what data can decide and preserve
            # material unresolved conventions as explicit branches.
            obj2 = call_stage(
                "adjudicate",
                [
                    {"role": "system", "content": ADJUDICATE_V3_SYSTEM},
                    {
                        "role": "user",
                        "content": (
                            base_common
                            + council_context
                            + failure_context
                            + "\n\nExplore diagnosis (raw probe SQL removed; executed observations are below):\n"
                            + json.dumps(
                                {k: v for k, v in obj1.items() if k != "probes"},
                                ensure_ascii=False,
                                indent=2,
                            )
                            + "\n\nAdditional requested column profiles:\n"
                            + json.dumps(profiles1, ensure_ascii=False, indent=2)
                            + "\n\nRound-1 probe observations:\n"
                            + json.dumps(probes1, ensure_ascii=False, indent=2)
                        ),
                    },
                ],
                raw_stages,
                stage_telemetry,
                stage_secs,
            )
            if not obj2:
                raise RuntimeError("adjudicate_parse_failed")
            adjudication = obj2
            targets2 = normalize_profile_targets(obj2.get("columns_to_profile"), catalog, 3)
            profiles2 = profile_cache.ensure(db_id, db_file, targets2)
            probes2 = execute_probes(obj2.get("probes"), db_file, db_id, 3)

            # 3. Reconcile only when new evidence was actually requested.
            if profiles2 or probes2:
                obj3 = call_stage(
                    "reconcile",
                    [
                        {"role": "system", "content": RECONCILE_V3_SYSTEM},
                        {
                            "role": "user",
                            "content": (
                                base_common
                                + "\n\nRound-1 adjudication:\n"
                                + json.dumps(obj2, ensure_ascii=False, indent=2)
                                + "\n\nRound-2 column profiles:\n"
                                + json.dumps(profiles2, ensure_ascii=False, indent=2)
                                + "\n\nRound-2 probe observations:\n"
                                + json.dumps(probes2, ensure_ascii=False, indent=2)
                            ),
                        },
                    ],
                    raw_stages,
                    stage_telemetry,
                    stage_secs,
                )
                if obj3:
                    adjudication = obj3
                else:
                    warnings.append("reconcile_parse_failed_used_round1_adjudication")

            ambiguity_ledger = adjudication.get("ambiguity_ledger") or []
            branches = normalize_branches(adjudication, max_branches=max(1, min(4, args.max_branches)))
            all_profiles = pre_profiles + profiles1 + profiles2
            all_probes = probes1 + probes2

            # 4. One clean-room solver call produces one SQL per branch.
            obj4 = call_stage(
                "solve",
                [
                    {"role": "system", "content": SOLVER_V3_SYSTEM},
                    {
                        "role": "user",
                        "content": (
                            base_common
                            + "\n\nObserved column profiles:\n"
                            + json.dumps(all_profiles, ensure_ascii=False, indent=2)
                            + "\n\nObserved database probe facts:\n"
                            + json.dumps(all_probes, ensure_ascii=False, indent=2)
                            + "\n\nAmbiguity ledger:\n"
                            + json.dumps(ambiguity_ledger, ensure_ascii=False, indent=2)
                            + "\n\nCandidate branches to implement (one SQL per branch_id):\n"
                            + json.dumps(branches, ensure_ascii=False, indent=2)
                        ),
                    },
                ],
                raw_stages,
                stage_telemetry,
                stage_secs,
            )
            if not obj4:
                raise RuntimeError("solve_parse_failed")
            raw_candidates = obj4.get("candidates") or []
            branch_by_id = {b["branch_id"].lower(): b for b in branches}
            for item in raw_candidates:
                if not isinstance(item, dict):
                    continue
                bid = str(item.get("branch_id") or "").strip()
                sql = first_text(item, ("sql", "final_sql", "query"))
                if not bid or bid.lower() not in branch_by_id or not sql:
                    continue
                if any(c["branch_id"].lower() == bid.lower() for c in solver_pool):
                    continue
                b = branch_by_id[bid.lower()]
                execution, elapsed_ms = execute_database_sql(sql, db_file, db_id, max_rows=30)
                solver_pool.append(
                    {
                        "branch_id": b["branch_id"],
                        "priority": b["priority"],
                        "assumptions": b["assumptions"],
                        "choice_map": b["choice_map"],
                        "rationale": b["rationale"],
                        "solver_sql": sql,
                        "sql": sql,
                        "clause_map": item.get("clause_map") or [],
                        "self_check": item.get("self_check") or item.get("self_checks") or [],
                        "execution": execution,
                        "query_elapsed_ms": elapsed_ms,
                        "changed_by_validation": False,
                    }
                )
            if not solver_pool:
                raise RuntimeError("solver_returned_no_branch_candidates")
            candidates = copy.deepcopy(solver_pool)

            # 5. Independent validation of each branch against question/evidence
            # and actual execution, not against a single locked spec.
            obj5 = call_stage(
                "validate",
                [
                    {"role": "system", "content": VALIDATOR_V3_SYSTEM},
                    {
                        "role": "user",
                        "content": (
                            base_common
                            + "\n\nObserved column profiles:\n"
                            + json.dumps(all_profiles, ensure_ascii=False, indent=2)
                            + "\n\nObserved database probe facts:\n"
                            + json.dumps(all_probes, ensure_ascii=False, indent=2)
                            + "\n\nPrior failed SQL/result (negative contrast only):\n"
                            + json.dumps({"sql": old_sql, "execution": old_exec}, ensure_ascii=False, indent=2)
                            + "\n\nAmbiguity ledger:\n"
                            + json.dumps(ambiguity_ledger, ensure_ascii=False, indent=2)
                            + "\n\nCandidate SQLs (original solver versions), branch assumptions, and ACTUAL execution:\n"
                            + json.dumps(
                                [
                                    {
                                        "branch_id": c["branch_id"],
                                        "assumptions": c["assumptions"],
                                        "choice_map": c["choice_map"],
                                        "sql": c["sql"],
                                        "execution": c["execution"],
                                        "query_elapsed_ms": c["query_elapsed_ms"],
                                    }
                                    for c in candidates
                                ],
                                ensure_ascii=False,
                                indent=2,
                            )
                        ),
                    },
                ],
                raw_stages,
                stage_telemetry,
                stage_secs,
            )
            if not obj5:
                warnings.append("validation_parse_failed_kept_solver_candidates")
                validation1 = {}
            else:
                validation1 = obj5
                validation_probes = execute_probes(obj5.get("probes"), db_file, db_id, 2)
                candidates, needs_final = apply_validator_reviews(
                    candidates, review_map(obj5), db_file, db_id
                )
                confidence_preferred = str(obj5.get("preferred_branch_id") or "") or None
                # 6. Verify any repair or probe-backed doubt against updated execution.
                if needs_final or validation_probes:
                    current_views = [
                        {
                            "branch_id": c["branch_id"],
                            "assumptions": c["assumptions"],
                            "choice_map": c["choice_map"],
                            "sql": c["sql"],
                            "execution": c["execution"],
                            "validation": c.get("validation") or {},
                        }
                        for c in candidates
                    ]
                    obj6 = call_stage(
                        "validate_final",
                        [
                            {"role": "system", "content": FINAL_VALIDATOR_V3_SYSTEM},
                            {
                                "role": "user",
                                "content": (
                                    base_common
                                    + "\n\nObserved column profiles:\n"
                                    + json.dumps(all_profiles, ensure_ascii=False, indent=2)
                                    + "\n\nObserved database probe facts:\n"
                                    + json.dumps(all_probes, ensure_ascii=False, indent=2)
                                    + "\n\nAmbiguity ledger:\n"
                                    + json.dumps(ambiguity_ledger, ensure_ascii=False, indent=2)
                                    + "\n\nFirst validation review:\n"
                                    + json.dumps(validation1, ensure_ascii=False, indent=2)
                                    + "\n\nVerification probe observations:\n"
                                    + json.dumps(validation_probes, ensure_ascii=False, indent=2)
                                    + "\n\nCurrent candidates after proposed repairs and their ACTUAL execution:\n"
                                    + json.dumps(current_views, ensure_ascii=False, indent=2)
                                ),
                            },
                        ],
                        raw_stages,
                        stage_telemetry,
                        stage_secs,
                    )
                    if obj6:
                        validation2 = obj6
                        candidates, _ = apply_validator_reviews(
                            candidates, review_map(obj6), db_file, db_id
                        )
                        if obj6.get("preferred_branch_id"):
                            confidence_preferred = str(obj6.get("preferred_branch_id"))
                    else:
                        warnings.append("final_validation_parse_failed_kept_current")

            accepted = choose_selected(candidates, confidence_preferred)
            if accepted is None:
                raise RuntimeError("no_executable_validated_candidate")
            accepted_sql = accepted["sql"]
            selected_branch = accepted["branch_id"]
        except Exception as exc:  # noqa: BLE001
            error = f"{type(exc).__name__}: {str(exc)[:500]}"
            accepted_sql = old_sql
            selected_branch = ""

        for part in stage_telemetry.values():
            CF.add_telemetry(telemetry, part)
        selected_label = (
            "forge_v3_failed_kept_old"
            if error
            else "forge_v3_validated_candidate"
        )
        return {
            "index": index,
            "status": "ok" if not error else "candidate_forge_v3_failed",
            "prior_selected_sql": old_sql,
            "prior_selected": old.get("selected"),
            "selected_sql": accepted_sql,
            "selected_branch_id": selected_branch,
            "selected": selected_label,
            "forge": {
                "version": "forge_v3",
                "schema_raw_chars": len(schema_raw),
                "schema_compact_chars": len(schema),
                "pre_profiles": pre_profiles,
                "requested_profiles_round1": profiles1,
                "requested_profiles_round2": profiles2,
                "probes_round1": probes1,
                "probes_round2": probes2,
                "validation_probes": validation_probes,
                "explore": obj1 if "obj1" in locals() else {},
                "ambiguity_ledger": ambiguity_ledger,
                "candidate_branches": branches,
                "solver_candidates": solver_pool,
                "validation_review1": validation1,
                "validation_review2": validation2,
                "candidates": candidates,
                "understanding_council": council_result,
                "warnings": warnings,
                "error": error,
                "raw": raw_stages,
                "stage_telemetry": stage_telemetry,
                "stage_secs": stage_secs,
            },
            "telemetry": telemetry,
            "secs": round(time.time() - started, 2),
        }

    with ThreadPoolExecutor(max_workers=args.workers) as pool:
        futures = {pool.submit(forge_one, i): i for i in pending}
        for fut in as_completed(futures):
            row = fut.result()
            with write_lock:
                with result_path.open("a", encoding="utf-8") as handle:
                    handle.write(json.dumps(row, ensure_ascii=False) + "\n")
            print(
                row["index"],
                row["status"],
                row["selected"],
                f"branches={len(row.get('forge', {}).get('candidates') or [])}",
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
