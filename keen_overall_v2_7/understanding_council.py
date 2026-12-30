#!/usr/bin/env python3
"""Multi-model question-understanding council for forge_v3.

Three stages:
1. DeepSeek: chief requirements interrogator. Decomposes the question, states
   tentative requirements, enumerates ambiguities and asks explicit clarification
   questions that the database/evidence must answer.
2. GPT-6.1 Sol: adversarial reviewer / counter-questioner. Challenges assumptions,
   detects missing constraints, output contract errors, grain/filter/aggregation
   conflicts, and poses counterfactuals / alternative interpretations.
3. Gemini 4 Neon: lead adjudicator. Synthesizes a concise final Understanding
   Dossier from the primary analysis and adversarial review, keeping genuine
   ambiguities open and recording their recommended database tests.

The dossier is a prior for forge_v3 Explore, not a locked answer: real probes may
overturn any claim. Gold is never read.
"""

from __future__ import annotations

import json
import time
from pathlib import Path
from typing import Any

from keen_overall_v2_4 import v2_contract as V2
from keen_overall_v2_7 import candidate_forge as CF
from keen_overall_v2_7.agentar_scale_demo import GEMINI_MODEL, GPT_MODEL, OpenRouterClient


PRIMARY_SYSTEM = """You are the chief requirements interrogator for a SQLite BIRD task.
Do NOT write answer SQL. Read Question, Evidence, M-Schema, and prior failure context.
Your job is to force complete clarity about what the task asks before solving.

Decompose the task across:
- exact requested deliverables / output columns and representation (code vs label,
  separate stored fields vs concatenation, raw vs humanized values, formatting);
- measured/counted unit, entity/row grain, DISTINCT scope and output cardinality;
- driving population, required/optional joins and fan-out;
- every filter/quantifier, NULL/zero/sentinel policy;
- aggregation numerator/denominator/group keys;
- temporal anchor/format/boundary; superlative tie/LIMIT behavior.

Separate what Question/Evidence explicitly settles from genuine ambiguities. For
every material ambiguity, formulate a clarification question and concrete SQL
options. Prefer questions that real database probes can decide.
Return strict JSON only:
{
  "question_restatement": "precise restatement of what is being asked",
  "requested_deliverables": [
    {"item":"...","suggested_representation":"...","evidence_basis":"..."}
  ],
  "task_dimensions": {
    "output_contract":"...",
    "entity_and_row_grain":"...",
    "driving_population_and_joins":"...",
    "filters_and_quantifiers":"...",
    "aggregation_and_denominator":"...",
    "temporal_policy":"...",
    "null_zero_placeholder_policy":"...",
    "ties_and_limit_policy":"..."
  },
  "evidence_bindings": ["explicit mapping/formula from Evidence"],
  "ambiguities": [
    {"id":"A1","phrase":"...","why_material":"...",
     "options":[
       {"id":"O1","meaning":"...","sql_sketch":"..."},
       {"id":"O2","meaning":"...","sql_sketch":"..."}
     ]}
  ],
  "clarification_questions": [
    {"id":"Q1","ambiguity_id":"A1","ask":"specific question to settle before solving",
     "how_database_can_answer":"what counts/domains/rows would decide it"}
  ]
}"""

# Conciseness constraints appended to all three roles to prevent verbose chain-of-thought
# from crowding out the structured object.
PRIMARY_SYSTEM += """
Be concise: at most 4 requested deliverables, 6 ambiguities, 8 clarification questions;
each text field <=220 characters, lists <=8 items. Do not repeat the schema or write prose."""


CHALLENGER_SYSTEM = """You are an adversarial requirements reviewer and counter-questioner
for a SQLite BIRD task. You receive the Question, Evidence, M-Schema, prior failure
context, and a primary analyst's tentative understanding.

Do NOT simply agree. Attack the interpretation:
- Which assumed output column/representation/cardinality could be wrong?
- What hidden grain, join path, denominator, DISTINCT, NULL/zero, temporal, tie,
  ordering or filter ambiguity was missed or resolved too early?
- Where does the primary analysis overreach beyond Question/Evidence/schema?
- What counterfactual question ("If it instead meant X, would the result differ?")
  should be tested in the database?
- Which of the primary analyst's clarification questions can already be answered
  by explicit Evidence/schema, and which must remain empirically unresolved?

Do not write final SQL. Return strict JSON only:
{
  "agreements": ["..."],
  "challenges": [
    {"target":"A1 or requirement name","assumption":"...","counter_question":"...",
     "alternative":"...","why_it_matters":"...","testable_by_database":true}
  ],
  "missed_requirements": ["..."],
  "evidence_conflicts": ["..."],
  "answers_to_clarification_questions": [
    {"question_id":"Q1","answer":"answered by Evidence/schema or must probe", "basis":"..."}
  ],
  "must_verify_in_database": ["concrete count/domain/cardinality/boundary check"]
}"""

CHALLENGER_SYSTEM += """
Be concise: at most 6 challenges and 6 must-verify checks; each text field <=220 characters.
Do not restate the whole primary analysis."""


SYNTHESIZER_SYSTEM = """You are the lead requirements adjudicator for a SQLite BIRD task.
Reconcile the primary analyst's decomposition and the adversarial reviewer's
counter-questions using ONLY Question, Evidence, M-Schema and the prior failure.

Produce one concise Understanding Dossier that will guide dynamic database probing
and hypothesis generation. Requirements:
- state clearly what the task asks and what final deliverables it needs;
- cite Evidence/schema for confirmed requirements;
- do not hide or prematurely collapse genuine ambiguities; list each unresolved
  ambiguity with concrete options, why it changes the answer, and the best database
  probe to test it;
- reject assumptions contradicted by Question/Evidence/schema;
- list tempting out-of-scope traps/extra helper columns not requested;
- keep every string concise. Do not write answer SQL.

Return strict JSON only:
{
  "task_restatement":"...",
  "requested_deliverables":[
    {"item":"...","representation":"...","basis":"..."}
  ],
  "confirmed_requirements":[
    {"requirement":"...","basis":"Question/Evidence/schema citation"}
  ],
  "rejected_or_superseded_assumptions":["..."],
  "unresolved_ambiguities":[
    {"id":"A1","phrase":"...",
     "options":[{"id":"O1","meaning":"..."},{"id":"O2","meaning":"..."}],
     "why_material":"...","recommended_database_check":"..."}
  ],
  "evidence_bindings_and_formulas":["..."],
  "must_verify_in_database":["..."],
  "out_of_scope_traps":["..."]
}"""

SYNTHESIZER_SYSTEM += """
Keep the final dossier compact: at most 4 deliverables, 8 confirmed requirements,
5 unresolved ambiguities, 8 must-verify checks; each text field <=240 characters.
Output ONLY the JSON object."""


class UnderstandingCouncil:
    def __init__(self, ds_llm: Any, openrouter_key: str, cache_dir: Path):
        self.ds_llm = ds_llm
        self.cache_dir = cache_dir
        self.cache_dir.mkdir(parents=True, exist_ok=True)
        self.or_client = OpenRouterClient(openrouter_key, __import__("threading").Lock())

    def _cache_path(self, index: int) -> Path:
        return self.cache_dir / f"q{index}.json"

    def _call_openrouter(self, model: str, messages: list[dict[str, str]], temp: float, max_tokens: int = 4096) -> tuple[dict[str, Any] | None, str, dict[str, Any], float]:
        t0 = time.time()
        raw, usage = self.or_client.complete(model, messages, temperature=temp, max_tokens=max_tokens)
        elapsed = time.time() - t0
        # Strictly require a complete top-level JSON object. If a response hit
        # max_tokens, never accept a nested fragment as the dossier.
        obj = None if usage.get("finish_reason") == "length" else CF.parse_complete_json(raw)
        tele = {
            "api_calls": 1,
            "prompt_tokens": int(usage.get("prompt_tokens") or 0),
            "completion_tokens": int(usage.get("completion_tokens") or 0),
            "cache_read_tokens": 0,
            "cache_write_tokens": 0,
            "cost_usd": float(usage.get("cost_usd") or 0.0),
            "reasoning_tokens": int(usage.get("reasoning_tokens") or 0),
            "finish_reason": usage.get("finish_reason") or "",
        }
        return (obj if isinstance(obj, dict) else None), raw, tele, elapsed

    def run(self, index: int, question: str, evidence: str, compact_schema: str, prior_failure: str) -> dict[str, Any]:
        cached = self._cache_path(index)
        if cached.exists():
            try:
                data = json.loads(cached.read_text(encoding="utf-8"))
                if isinstance(data, dict) and data.get("dossier"):
                    return data
            except Exception:
                pass
        common = (
            f"Question:\n{question}\n\nEvidence:\n{evidence}\n\n"
            f"Compact M-Schema:\n{compact_schema}\n\nPrior failure context:\n{prior_failure}"
        )
        stage_tele: dict[str, Any] = {}
        stage_secs: dict[str, float] = {}

        # 1. DeepSeek primary interrogator.
        t0 = time.time()
        obj1, raw1, finish1, tele1 = CF.complete_json_strict(
            self.ds_llm,
            [
                {"role": "system", "content": PRIMARY_SYSTEM},
                {"role": "user", "content": common},
            ],
        )
        stage_secs["understanding_primary"] = round(time.time() - t0, 3)
        stage_tele["understanding_primary"] = tele1
        primary = obj1 if isinstance(obj1, dict) else {}

        # 2. GPT-6.1 Sol adversarial challenger.
        challenge_messages = [
            {"role": "system", "content": CHALLENGER_SYSTEM},
            {
                "role": "user",
                "content": (
                    common
                    + "\n\nPrimary analyst's tentative understanding:\n"
                    + json.dumps(primary, ensure_ascii=False, indent=2)
                ),
            },
        ]
        challenge, raw2, tele2, elapsed2 = self._call_openrouter(GPT_MODEL, challenge_messages, 0.2, max_tokens=4096)
        stage_secs["understanding_challenge"] = round(elapsed2, 3)
        stage_tele["understanding_challenge"] = tele2
        if challenge is None:
            challenge = {"raw": raw2[:3000]}

        # 3. Gemini 4 Neon final adjudication/synthesis.
        synth_messages = [
            {"role": "system", "content": SYNTHESIZER_SYSTEM},
            {
                "role": "user",
                "content": (
                    common
                    + "\n\nPrimary analyst:\n"
                    + json.dumps(primary, ensure_ascii=False, indent=2)
                    + "\n\nAdversarial reviewer:\n"
                    + json.dumps(challenge, ensure_ascii=False, indent=2)
                ),
            },
        ]
        dossier, raw3, tele3, elapsed3 = self._call_openrouter(GEMINI_MODEL, synth_messages, 0.1, max_tokens=8192)
        stage_secs["understanding_synthesis"] = round(elapsed3, 3)
        stage_tele["understanding_synthesis"] = tele3
        if dossier is None:
            # Structured fallback from the two complete upstream stages. This
            # preserves the schema expected by Explore instead of accepting a
            # truncated nested fragment.
            dims = primary.get("task_dimensions") or {}
            confirmed = []
            for k, v in dims.items():
                if isinstance(v, str) and v.strip():
                    confirmed.append({"requirement": v.strip()[:260], "basis": f"primary:{k}"})
            unresolved = []
            for a in (primary.get("ambiguities") or [])[:6]:
                if isinstance(a, dict):
                    unresolved.append({
                        "id": a.get("id") or "A?",
                        "phrase": a.get("phrase") or "",
                        "options": a.get("options") or [],
                        "why_material": a.get("why_material") or a.get("material_impact") or "",
                        "recommended_database_check": "See clarification questions / challenge must_verify",
                    })
            for ch in (challenge.get("challenges") or [])[:4]:
                if isinstance(ch, dict):
                    unresolved.append({
                        "id": "CH_" + str(ch.get("target") or "?")[:20],
                        "phrase": str(ch.get("counter_question") or ch.get("assumption") or "")[:220],
                        "options": [{"id": "assumption", "meaning": str(ch.get("assumption") or "")[:180]},
                                    {"id": "alternative", "meaning": str(ch.get("alternative") or "")[:180]}],
                        "why_material": str(ch.get("why_it_matters") or "")[:180],
                        "recommended_database_check": str(ch.get("counter_question") or "")[:220],
                    })
            dossier = {
                "task_restatement": str(primary.get("question_restatement") or "")[:500],
                "requested_deliverables": primary.get("requested_deliverables") or [],
                "confirmed_requirements": confirmed,
                "rejected_or_superseded_assumptions": [],
                "unresolved_ambiguities": unresolved[:8],
                "evidence_bindings_and_formulas": primary.get("evidence_bindings") or [],
                "must_verify_in_database": challenge.get("must_verify_in_database") or [],
                "out_of_scope_traps": (challenge.get("missed_requirements") or [])[:6],
                "fallback_used": True,
                "fallback_reason": "synthesis_truncated_or_invalid",
            }
        result = {
            "index": index,
            "models": {
                "primary": "deepseek-flash-high",
                "challenger": GPT_MODEL,
                "synthesizer": GEMINI_MODEL,
            },
            "primary": primary,
            "challenge": challenge,
            "dossier": dossier,
            "stage_telemetry": stage_tele,
            "stage_secs": stage_secs,
            "raw": {
                "primary": raw1[:8000],
                "challenge": raw2[:8000],
                "synthesis": raw3[:8000],
            },
        }
        try:
            cached.write_text(json.dumps(result, ensure_ascii=False), encoding="utf-8")
        except Exception:
            pass
        return result
