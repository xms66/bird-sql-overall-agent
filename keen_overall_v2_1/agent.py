"""ReToolSQL agent for the BIRD Overall submission, flattened from the single-model teacher-trace generator.

Reproduced behavior (as used for the Claude Opus 5.5 dev runs, 2026-11-16/18):
  trace_pipeline_v1/build_traces_v2.py        usage accounting, OpenRouter provider pin, Anthropic cache
                                              breakpoints, HTML-entity repair, up to 2 turn resamples
  sft_easy_nogold_v41/build_nogold_traces.py  v4.1 no-gold prompt, stop=["</tool_call>"], client-side clip
  sft_privileged_traces_kimi_ds/...           OpenAI-compatible request (temperature, max_tokens, no seed)
  sft_privileged_traces/build_sft_traces.py   run_episode (the multi-turn loop)
  launcher settings: max_tokens 8192, timeout 600 s, 9 turns, 8 tool calls, prompt budget 16k, greedy (T=0)

replay.py checks prompts and whole episodes against the recorded dev attempts; parity.py checks that the
HTTP request is the same as the original chain's.

New for the leaderboard (there is no gold at inference time):
  - a prompt budget ladder instead of SchemaBudgetError (default 16k, then 20k, as in the dev runs)
  - nothing here stops a run: every failure belongs to one question, and run.py decides what is fatal
  - choose_final_sql: a gold-free choice of the SQL to submit, with a fallback chain
"""

from __future__ import annotations

import copy
import json
import math
import os
import random
import re
import sys
import time
import urllib.error
import urllib.request
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Any, Optional

HERE = Path(__file__).resolve().parent
VENDOR = HERE / "vendor"
PROMPT_DIR = VENDOR / "v4.1"
TIKTOKEN_DIR = VENDOR / "tiktoken_cache"

# The prompt builder counts tokens with tiktoken cl100k_base. Without the encoding file it would silently
# fall back to a character estimate (different schema tiers, different prompts) and tiktoken would try to
# download the file from a third-party host. Use the vendored copy and forbid downloads.
os.environ["TIKTOKEN_CACHE_DIR"] = str(TIKTOKEN_DIR)
if str(VENDOR) not in sys.path:
    sys.path.insert(0, str(VENDOR))


def _forbid_tiktoken_downloads() -> None:
    import tiktoken.load as tiktoken_load

    def no_download(blobpath: str, *args: Any, **kwargs: Any) -> bytes:
        raise RuntimeError(f"tiktoken tried to download {blobpath}; the vendored cache must be used")

    tiktoken_load.read_file = no_download


_forbid_tiktoken_downloads()

import prompt_builder as PB  # noqa: E402  (vendored, verbatim)
import turn_parser as T  # noqa: E402  (vendored slice of test_retoolsql_prompt.py: the turn parser only)
import sqlite_tools as st  # noqa: E402  (vendored, verbatim)

try:
    from . import v2_contract as V2
except ImportError:  # pragma: no cover
    import v2_contract as V2


# SQLite VM-step limit for the agent's tools: 500 million steps (decision 2026-12-03, plan v3.0). The vendored
# tools use 15 million, a limit set for the student model's environment, which blocks correct queries on large
# databases. The 30-second wall-clock timeout still applies. The vendored file stays verbatim; its defaults are
# rebound here.
VM_STEP_LIMIT = 500_000_000


def _set_step_limit(limit: int) -> None:
    old = st.VM_STEP_LIMIT
    st.VM_STEP_LIMIT = limit
    for fn in vars(st).values():
        if callable(fn) and hasattr(fn, "__defaults__"):
            if fn.__defaults__:
                fn.__defaults__ = tuple(limit if d == old and isinstance(d, int) else d for d in fn.__defaults__)
            if fn.__kwdefaults__ and fn.__kwdefaults__.get("step_limit") == old:
                fn.__kwdefaults__["step_limit"] = limit


_set_step_limit(VM_STEP_LIMIT)


def _require_tokenizer() -> None:
    import tiktoken

    encoder = tiktoken.get_encoding("cl100k_base")  # raises if the vendored file is missing or corrupt
    PB._encoder, PB._encoder_ready = encoder, True


_require_tokenizer()


def _pin_prompt_dir(directory: Path) -> None:
    """Same as sft_easy_nogold_v41.pin_prompt_dir: prompt_builder binds its asset paths as default
    arguments, so the defaults are rebound as well."""

    paths = {
        "SYSTEM_PROMPT_PATH": directory / "system_prompt.txt",
        "FEWSHOT_PATH": directory / "fewshot.json",
        "USER_TEMPLATE_PATH": directory / "user_template.txt",
        "TEACHER_PROMPT_PATH": directory / "sft_teacher_prompt.txt",
    }
    missing = [str(path) for path in paths.values() if not path.is_file()]
    if missing:
        raise FileNotFoundError("missing prompt assets: " + ", ".join(missing))
    PB.V4_DIR = PB.DEFAULT_PROMPT_DIR = directory
    for name, path in paths.items():
        setattr(PB, name, path)
    PB.load_system_prompt.__defaults__ = (paths["SYSTEM_PROMPT_PATH"],)
    PB.load_user_template.__defaults__ = (paths["USER_TEMPLATE_PATH"],)
    PB.load_teacher_prompt.__defaults__ = (paths["TEACHER_PROMPT_PATH"],)
    PB.teacher_prompt_sha256.__defaults__ = (paths["TEACHER_PROMPT_PATH"],)
    PB.load_fewshot.__defaults__ = (paths["FEWSHOT_PATH"],)
    PB.fewshot_messages.__defaults__ = (paths["FEWSHOT_PATH"],)


_pin_prompt_dir(PROMPT_DIR)

TOOL_CALL_START = "<tool_call>"
TOOL_CALL_END = "</tool_call>"
PLACEHOLDER_SQL = "SELECT 1"
SQL_COMMENT = re.compile(r"--[^\n]*|/\*.*?\*/", re.S)


@dataclass(frozen=True)
class AgentConfig:
    api_format: str = "openrouter"  # openrouter | deepseek_anthropic
    model: str = "anthropic/claude-opus-5.5"
    base_url: str = "https://openrouter.ai/api/v1"
    providers: tuple[str, ...] = ("anthropic", "google-vertex")  # OpenRouter provider pin, no fallback
    max_tokens: int = 8192
    timeout_s: float = 600.0
    max_retries: int = 4  # openai client retries (connection errors, 408/409/429/5xx)
    temperature: float = 0.0  # greedy; OpenRouter does not forward temperature for Opus 5.5
    reasoning_effort: str = ""  # empty: not sent
    anthropic_cache: bool = True
    send_stop: bool = True
    turn_resamples: int = 2
    resample_temperature: float = 0.7
    max_turns: int = 9
    max_tool_calls: int = 8
    budget_ladder: tuple[int, ...] = (16000, 20000)
    in_flight_retries: int = 8
    in_flight_wait_s: float = 30.0
    examples_k: int = 0  # retrieved training-set examples appended to the question; 0 = off (dev baseline)
    examples_file: str = ""  # default: data/train_examples.jsonl next to this file
    conventions: bool = False  # append CONVENTIONS_NOTE (output-shape conventions measured on the train set)
    rules_file: str = ""  # optional text file of rules appended after the question (direction 2 output)
    # v2.1: plan -> execute -> deterministic verification/repair inside the same episode.
    # Legacy post-hoc LLM audit is kept off by default for ablation.
    v2_plan: bool = True
    v2_audit: bool = False
    v2_inloop_verify: bool = True
    v2_inloop_max_repair: int = 2
    v2_plan_max_tokens: int = 1400
    v2_plan_retries: int = 1
    v2_plan_retry_max_tokens: int = 12288
    v2_audit_max_tokens: int = 2600
    v2_audit_rows: int = 10
    v2_audit_soft_confidence: float = 0.88
    v2_audit_violation_confidence: float = 0.78
    v2_audit_fallback_confidence: float = 0.60


def new_telemetry() -> dict[str, Any]:
    return {
        "api_calls": 0,
        "prompt_tokens": 0,
        "completion_tokens": 0,
        "cost_usd": 0.0,
        "finish_reasons": {},
        "clipped_turns": 0,
        "closed_at_stop": 0,
        "entity_repairs": 0,
        "entity_repaired_turns": 0,
        "amp_only_turns": 0,
        "resampled_turns": 0,
        "resample_errors": [],
        "unrecovered_protocol_turns": 0,
        "cache_read_tokens": 0,
        "cache_write_tokens": 0,
    }


def normalize_sql(sql: str) -> str:
    text = SQL_COMMENT.sub(" ", sql or "").lower()
    return re.sub(r"\s+", " ", text).strip().rstrip(";").strip()


# --------------------------------------------------------------------------- prompt


_STOPWORDS = frozenset(
    "a an the of in on at to for from by with and or is are was were be been what which who whom whose how "
    "many much list name give state please among all each that this these those than there their its it as "
    "do does did refers refer refer to i.e e.g".split())
_EXAMPLES: dict[str, "ExampleIndex"] = {}
STRUCTURAL_MIN_DBS = 15


def _tokens(text: str) -> list[str]:
    text = re.sub(r"'[^']*'|\"[^\"]*\"|`[^`]*`", " strlit ", (text or "").lower())
    text = re.sub(r"\d+(?:\.\d+)?", " num ", text)
    return [t for t in re.findall(r"[a-z]+", text) if t not in _STOPWORDS and len(t) > 1]


class ExampleIndex:
    """BM25 (k1=1.2, b=0.75) over question + evidence of the training-set examples; literals are masked."""

    def __init__(self, path: Path) -> None:
        self.rows = [json.loads(line) for line in path.open(encoding="utf-8") if line.strip()]
        self.docs = [_tokens(r["question"] + " " + r.get("evidence", "")) for r in self.rows]
        self.avgdl = sum(len(d) for d in self.docs) / max(1, len(self.docs))
        self.postings: dict[str, list[tuple[int, int]]] = {}
        for i, doc in enumerate(self.docs):
            counts: dict[str, int] = {}
            for t in doc:
                counts[t] = counts.get(t, 0) + 1
            for t, c in counts.items():
                self.postings.setdefault(t, []).append((i, c))
        n = len(self.docs)
        self.idf = {t: math.log(1 + (n - len(p) + 0.5) / (len(p) + 0.5)) for t, p in self.postings.items()}
        # Domain-neutral wording: tokens used in the questions of >= STRUCTURAL_MIN_DBS different databases
        # ("percentage", "rate", "list", "highest"...). Matching on them finds questions of the same form
        # instead of questions about the same kind of entity ("card", "patient").
        dbs: dict[str, set] = {}
        for r, doc in zip(self.rows, self.docs):
            for t in doc:
                dbs.setdefault(t, set()).add(r["db_id"])
        self.structural = {t for t, d in dbs.items() if len(d) >= STRUCTURAL_MIN_DBS}

    def top_k(self, question: str, evidence: str, k: int, exclude_db: Optional[str] = None) -> list[dict]:
        scores: dict[int, float] = {}
        query = set(_tokens(question + " " + (evidence or "")))
        query = (query & self.structural) or query
        for t in query:
            idf = self.idf.get(t)
            if idf is None:
                continue
            for i, c in self.postings[t]:
                dl = len(self.docs[i])
                scores[i] = scores.get(i, 0.0) + idf * c * 2.2 / (c + 1.2 * (0.25 + 0.75 * dl / self.avgdl))
        ranked = sorted(scores, key=lambda i: (-scores[i], i))
        out = [self.rows[i] for i in ranked if self.rows[i]["db_id"] != exclude_db]
        return out[:k]


def example_index(cfg: AgentConfig) -> "ExampleIndex":
    path = str(Path(cfg.examples_file) if cfg.examples_file else HERE / "data" / "train_examples.jsonl")
    if path not in _EXAMPLES:
        _EXAMPLES[path] = ExampleIndex(Path(path))
    return _EXAMPLES[path]


# Measured on the training set (bird23-train-filtered, 6567 executable examples), and limited to what the
# question literally asks for: "percentage" questions multiply by 100 in 84% of gold SQL, "ratio"/"rate"
# questions in 11-14%; "which/what X" questions (without "and") return one column in 91%.
CONVENTIONS_NOTE = ("Output conventions: when the question asks for a percentage, return the value multiplied by 100; "
                    "for a ratio or a rate, return the plain fraction (a formula in External Knowledge always wins). "
                    "Return exactly the columns the question asks for, in the order it asks for them, and no others.")


def render_examples(examples: list[dict]) -> str:
    parts = ["Solved examples from other databases (BIRD training set). Use them only to see the expected "
             "output conventions: which columns to return and how counts, ratios and percentages are written. "
             "Their tables and columns do not exist in this database; verify your own query with sqlite_query "
             "as usual."]
    for n, ex in enumerate(examples, 1):
        parts.append(f"Example {n}\nQuestion: {ex['question']}\nExternal Knowledge: {ex.get('evidence') or '(none)'}\n"
                     f"SQL: {ex['sql']}")
    return "\n\n".join(parts)


def build_prompt(question: str, evidence: str, schema_text: str, cfg: AgentConfig,
                 db_id: Optional[str] = None) -> tuple[list[dict], dict]:
    """v4.1 no-gold prompt (system + 2 tool demonstrations + M-Schema/evidence/question).

    Tries each budget of cfg.budget_ladder in order; if none fits, builds with the largest budget and
    allow_over_budget=True rather than failing the question. With cfg.examples_k > 0, k retrieved training
    examples (never from db_id itself) are appended to the question message, after the cache breakpoint; the
    schema part is unchanged."""

    appendix, example_ids = "", []
    if cfg.examples_k > 0:
        examples = example_index(cfg).top_k(question, evidence, cfg.examples_k, exclude_db=db_id)
        appendix, example_ids = render_examples(examples), [e["id"] for e in examples]
    if cfg.conventions:
        appendix = (appendix + "\n\n" if appendix else "") + CONVENTIONS_NOTE
    if cfg.rules_file:
        rules = Path(cfg.rules_file).read_text(encoding="utf-8").strip()
        if rules:
            appendix = (appendix + "\n\n" if appendix else "") + rules
    if appendix:
        # The schema part is built exactly as without the appendix (same budget, same tier); the appendix is
        # added on top, so the only difference from the baseline prompt is the appended block.
        messages, meta = build_prompt(question, evidence, schema_text, replace(cfg, examples_k=0, conventions=False, rules_file=""))
        messages[-1]["content"] += "\n\n" + appendix
        tokens = PB.estimate_tokens("\n\n" + appendix)
        meta.update(examples=example_ids, examples_tokens=tokens, prompt_tokens=meta["prompt_tokens"] + tokens)
        return messages, meta

    def meta_for(built: dict, budget: int) -> dict:
        meta = dict(built["meta"])
        meta.update({
            "base_prompt_budget": budget,
            "teacher_appendix_tokens": 0,
            "teacher_prompt_tokens": meta["prompt_tokens"],
            "max_prompt_tokens": budget,
            "prompt_messages": len(built["messages"]),
            "teacher_prompt_sha256": "nogold",
            "teacher_mode": "nogold",
        })
        return meta

    kwargs = dict(engine="SQLite", db_details=schema_text, external_knowledge=str(evidence or ""),
                  question=str(question), fewshot=True)
    for budget in cfg.budget_ladder:
        try:
            built = PB.build_messages(max_prompt_tokens=budget, **kwargs)
        except PB.SchemaBudgetError:
            continue
        return copy.deepcopy(built["messages"]), meta_for(built, budget)
    budget = cfg.budget_ladder[-1]
    built = PB.build_messages(max_prompt_tokens=budget, allow_over_budget=True, **kwargs)
    meta = meta_for(built, budget)
    meta["over_budget"] = True
    return copy.deepcopy(built["messages"]), meta


def with_cache_breakpoints(messages: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Copy with two Anthropic cache breakpoints (text unchanged): the message before the real question
    (system + few-shot, shared by every question) and the last message (the episode so far)."""

    out = [dict(m) for m in messages]
    marks = {len(out) - 1}
    starts = [i for i, m in enumerate(out) if m.get("role") == "user"
              and isinstance(m.get("content"), str) and m["content"].startswith("Database Engine:")]
    if starts and starts[-1] >= 1:
        marks.add(starts[-1] - 1)
    for i in marks:
        content = out[i].get("content")
        if isinstance(content, str) and content:
            out[i]["content"] = [{"type": "text", "text": content, "cache_control": {"type": "ephemeral"}}]
    return out


# --------------------------------------------------------------------------- one LLM call


class LLM:
    """OpenAI-compatible chat client with the original request shape and usage accounting."""

    def __init__(self, cfg: AgentConfig, api_key: Optional[str] = None, client: Any = None) -> None:
        self.cfg = cfg
        if client is None:
            from openai import OpenAI

            client = OpenAI(base_url=cfg.base_url, api_key=api_key, timeout=cfg.timeout_s,
                            max_retries=cfg.max_retries)
        self.client = client
        self.openrouter = "openrouter.ai" in cfg.base_url

    def complete(
        self,
        messages: list[dict],
        temperature: float,
        tele: dict,
        max_tokens: Optional[int] = None,
    ) -> tuple[str, Optional[str]]:
        request: dict[str, Any] = {"model": self.cfg.model, "messages": messages,
                                   "temperature": temperature,
                                   "max_tokens": max_tokens or self.cfg.max_tokens}
        if self.cfg.reasoning_effort:
            request["reasoning_effort"] = self.cfg.reasoning_effort
        try:
            return self._create(dict(request), tele)
        except Exception as exc:  # noqa: BLE001 - same max_tokens fallback as the kimi_ds adapter
            text = str(exc).lower()
            if "max_tokens" not in text and "max_completion_tokens" not in text:
                raise
            request["max_completion_tokens"] = request.pop("max_tokens")
            return self._create(dict(request), tele)

    def _create(self, request: dict[str, Any], tele: dict) -> tuple[str, Optional[str]]:
        if self.openrouter:
            extra = dict(request.get("extra_body") or {})
            extra.setdefault("usage", {"include": True})
            if self.cfg.providers:
                extra.setdefault("provider", {"order": list(self.cfg.providers), "allow_fallbacks": False})
            request["extra_body"] = extra
            if self.cfg.anthropic_cache and self.cfg.model.lower().startswith("anthropic/"):
                request["messages"] = with_cache_breakpoints(request["messages"])
        if self.cfg.send_stop:
            request.setdefault("stop", [TOOL_CALL_END])
        response = None
        for retry in range(self.cfg.in_flight_retries + 1):
            try:
                response = self.client.chat.completions.create(**request)
                break
            except Exception as exc:  # noqa: BLE001 - only OpenRouter's in-flight 402 is retried here
                if "in_flight_budget_exhausted" not in str(exc) or retry == self.cfg.in_flight_retries:
                    raise
                tele["in_flight_retries"] = tele.get("in_flight_retries", 0) + 1
                time.sleep(self.cfg.in_flight_wait_s * (1 + random.random()))
        tele["api_calls"] += 1
        usage = getattr(response, "usage", None)
        if usage is not None:
            data = usage.model_dump() if hasattr(usage, "model_dump") else dict(usage)
            tele["prompt_tokens"] += int(data.get("prompt_tokens") or 0)
            tele["completion_tokens"] += int(data.get("completion_tokens") or 0)
            tele["cost_usd"] += float(data.get("cost") or 0.0)
            details = data.get("prompt_tokens_details") or {}
            tele["cache_read_tokens"] += int(details.get("cached_tokens") or 0)
            tele["cache_write_tokens"] += int(details.get("cache_write_tokens") or 0)
        choices = getattr(response, "choices", None) or []
        finish = getattr(choices[0], "finish_reason", None) if choices else None
        key = str(finish) if choices else "none"
        tele["finish_reasons"][key] = tele["finish_reasons"].get(key, 0) + 1
        content = (choices[0].message.content if choices else "") or ""
        return content, finish


DEEPSEEK_ANTHROPIC_URL = "https://api.deepseek.com/anthropic/v1/messages"


class DeepSeekAPIError(RuntimeError):
    def __init__(self, status_code: int, message: str) -> None:
        super().__init__(f"DeepSeek HTTP {status_code}: {message[:500]}")
        self.status_code = status_code


def _plain_content(content: Any) -> str:
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        return "\n".join(
            str(block.get("text", ""))
            for block in content
            if isinstance(block, dict) and block.get("text") is not None
        )
    return "" if content is None else str(content)


class DeepSeekLLM:
    """Anthropic Messages adapter for direct DeepSeek Flash.

    It exposes the same complete() interface as LLM, so the entire original
    agent protocol, tool loop, planner, and auditor remain unchanged.
    """

    def __init__(self, cfg: AgentConfig, api_key: Optional[str] = None) -> None:
        self.cfg = cfg
        self.api_key = api_key or os.environ.get("DEEPSEEK_API_KEY", "").strip()
        if not self.api_key:
            raise RuntimeError("DEEPSEEK_API_KEY is not set")
        self.endpoint = DEEPSEEK_ANTHROPIC_URL

    def _convert_messages(self, messages: list[dict]) -> tuple[str, list[dict[str, str]]]:
        system_parts: list[str] = []
        converted: list[dict[str, str]] = []
        for message in messages:
            role = str(message.get("role") or "user")
            content = _plain_content(message.get("content"))
            if role == "system":
                if content:
                    system_parts.append(content)
                continue
            api_role = "assistant" if role == "assistant" else "user"
            if converted and converted[-1]["role"] == api_role:
                converted[-1]["content"] += "\n\n" + content
            else:
                converted.append({"role": api_role, "content": content})
        if not converted or converted[0]["role"] != "user":
            converted.insert(0, {"role": "user", "content": "Continue the task."})
        return "\n\n".join(system_parts), converted

    def complete(
        self,
        messages: list[dict],
        temperature: float,
        tele: dict,
        max_tokens: Optional[int] = None,
    ) -> tuple[str, Optional[str]]:
        system_text, converted = self._convert_messages(messages)
        body: dict[str, Any] = {
            "model": self.cfg.model,
            "messages": converted,
            "max_tokens": max_tokens or self.cfg.max_tokens,
            "temperature": temperature,
        }
        if system_text:
            body["system"] = system_text
        if self.cfg.send_stop:
            body["stop_sequences"] = [TOOL_CALL_END]
        payload = json.dumps(body).encode("utf-8")
        last_error = ""
        data: Optional[dict[str, Any]] = None
        for attempt in range(self.cfg.max_retries + 1):
            request = urllib.request.Request(
                self.endpoint,
                data=payload,
                headers={
                    "x-api-key": self.api_key,
                    "anthropic-version": "2023-06-01",
                    "content-type": "application/json",
                },
            )
            try:
                with urllib.request.urlopen(request, timeout=self.cfg.timeout_s) as response:
                    data = json.loads(response.read().decode("utf-8"))
                break
            except urllib.error.HTTPError as exc:
                status = int(exc.code)
                try:
                    detail = exc.read().decode("utf-8", "replace")
                except Exception:
                    detail = str(exc)
                last_error = detail[:500]
                if status in (401, 402, 403):
                    raise DeepSeekAPIError(status, detail) from exc
                if status in (408, 409, 429, 500, 502, 503, 504) and attempt < self.cfg.max_retries:
                    time.sleep(min(12.0, 2.0 ** attempt) * (1 + random.random()))
                    continue
                raise DeepSeekAPIError(status, detail) from exc
            except (urllib.error.URLError, TimeoutError, ConnectionError) as exc:
                last_error = str(exc)
                if attempt < self.cfg.max_retries:
                    time.sleep(min(12.0, 2.0 ** attempt) * (1 + random.random()))
                    continue
                raise RuntimeError(f"DeepSeek request failed: {last_error[:300]}") from exc
        if data is None:
            raise RuntimeError(f"DeepSeek returned no data: {last_error[:300]}")

        tele["api_calls"] += 1
        usage = data.get("usage") or {}
        tele["prompt_tokens"] += int(usage.get("input_tokens") or 0)
        tele["completion_tokens"] += int(usage.get("output_tokens") or 0)
        tele["cache_read_tokens"] += int(usage.get("cache_read_input_tokens") or 0)
        tele["cache_write_tokens"] += int(usage.get("cache_creation_input_tokens") or 0)
        blocks = data.get("content") or []
        content = "\n".join(
            str(block.get("text", ""))
            for block in blocks
            if isinstance(block, dict) and block.get("type") == "text"
        )
        stop_reason = str(data.get("stop_reason") or "")
        finish = {
            "stop_sequence": "stop",
            "end_turn": "stop",
            "max_tokens": "length",
        }.get(stop_reason, stop_reason or "none")
        tele["finish_reasons"][finish] = tele["finish_reasons"].get(finish, 0) + 1
        return content, finish


# --------------------------------------------------------------------------- one assistant turn


def clip_at_first_tool_call(text: str, finish_reason: Optional[str], tele: dict) -> str:
    """Keep the turn up to its first </tool_call> (anything after it is an invented observation). A turn cut
    by `stop` gets its closing tag back; a call cut by max_tokens is left unclosed and fails as before."""

    end = text.find(TOOL_CALL_END)
    if end >= 0:
        kept = text[: end + len(TOOL_CALL_END)]
        if text[len(kept):].strip():
            tele["clipped_turns"] += 1
        return kept
    if finish_reason == "stop" and TOOL_CALL_START in text:
        tele["closed_at_stop"] += 1
        return text + ("" if text.endswith("\n") else "\n") + TOOL_CALL_END
    return text


_BLOCK = re.compile(r"(<(tool_call|final_answer)>)(.*?)(</\2>)", re.S)
_ENTITY = re.compile(r"&(?:lt|gt|amp);")


def repair_entities(text: str, tele: dict) -> str:
    """Undo HTML escaping (&lt; &gt; &amp;) inside tool_call/final_answer blocks."""

    repairs = 0

    def fix(match: re.Match[str]) -> str:
        nonlocal repairs
        body = match.group(3)
        found = _ENTITY.findall(body)
        if not found:
            return match.group(0)
        if all(e == "&amp;" for e in found):
            tele["amp_only_turns"] += 1
        body = body.replace("&lt;", "<").replace("&gt;", ">").replace("&amp;", "&")
        repairs += len(found)
        return match.group(1) + body + match.group(4)

    text = _BLOCK.sub(fix, text)
    if repairs:
        tele["entity_repairs"] += repairs
        tele["entity_repaired_turns"] += 1
    return text


def parse_turn(text: str) -> dict:
    return T.parse_assistant_turn(text, require_final_scratch_pad=True, require_tool_scratch_pad=True,
                                  repair_unclosed_function=True)


def protocol_error(text: str) -> Optional[str]:
    try:
        parse_turn(text)
    except T.ProtocolError as exc:
        return str(exc)[:200]
    return None


def next_turn(llm: LLM, messages: list[dict], cfg: AgentConfig, tele: dict) -> str:
    """One assistant turn: request, clip, repair; a turn the parser rejects is requested again in the same
    context (at most cfg.turn_resamples times) instead of being sent back with a correction message."""

    temperature = cfg.temperature
    text = ""
    for round_index in range(cfg.turn_resamples + 1):
        if round_index and float(temperature or 0.0) == 0.0:
            temperature = cfg.resample_temperature
        raw, finish = llm.complete(messages, temperature, tele)
        text = repair_entities(clip_at_first_tool_call(raw, finish, tele), tele)
        error = protocol_error(text)
        if error is None:
            return text
        if round_index < cfg.turn_resamples:
            tele["resampled_turns"] += 1
            tele["resample_errors"].append(error[:160])
    tele["unrecovered_protocol_turns"] += 1
    return text


# --------------------------------------------------------------------------- one episode


def run_episode(llm: LLM, prompt_messages: list[dict], db_file: Path, db_id: str, cfg: AgentConfig,
                tele: dict, v2_context: Optional[dict[str, Any]] = None) -> dict[str, Any]:
    """Original multi-turn tool loop plus v2.1 in-loop deterministic verification.

    When enabled, a proposed final_answer is executed and checked by the deterministic
    verifier before it can terminate the episode. Objective issues are returned as a
    new observation to the same trajectory so the model can inspect evidence and repair.
    """

    messages = copy.deepcopy(prompt_messages)
    transcript: list[dict[str, str]] = []
    errors: list[str] = []
    warnings: list[str] = []
    executed_calls: list[tuple[str, str]] = []
    final: Optional[dict] = None
    verification_attempts = 0
    verification_history: list[dict[str, Any]] = []
    check_cache: dict[str, dict[str, Any]] = {}
    last_checked_sql = ""
    last_issue_codes: tuple[str, ...] = ()

    for turn_index in range(cfg.max_turns):
        assistant = next_turn(llm, messages, cfg, tele)
        transcript.append({"role": "assistant", "content": assistant})
        try:
            parsed = parse_turn(assistant)
        except T.ProtocolError as exc:
            errors.append(f"protocol: {exc}")
            break
        warnings.extend(parsed.get("warnings", []))
        if parsed["action"] == "final_answer":
            if cfg.v2_inloop_verify and v2_context is not None:
                candidate_sql = str(parsed.get("sql") or "").strip()
                norm = normalize_sql(candidate_sql)
                check = check_cache.get(norm)
                if check is None:
                    check = v2_verify_final_sql(
                        v2_context,
                        candidate_sql,
                        db_file,
                        db_id,
                        cfg,
                        tele,
                    )
                    check_cache[norm] = check
                    verification_history.append(check)
                else:
                    verification_history.append({**check, "cached": True})
                codes = tuple(
                    sorted(
                        str(issue.get("code") or "")
                        for issue in (check.get("issues") or [])
                    )
                )
                can_retry = bool(
                    check.get("retry")
                    and turn_index < cfg.max_turns - 1
                    and len(executed_calls) < cfg.max_tool_calls
                    and verification_attempts < cfg.v2_inloop_max_repair
                )
                same_as_last = bool(
                    norm == last_checked_sql and codes == last_issue_codes
                )
                if can_retry and not same_as_last:
                    messages.append({"role": "assistant", "content": assistant})
                    messages.append(
                        {
                            "role": "user",
                            "content": (
                                "<observation>\n"
                                f"{check.get('feedback') or ''}\n"
                                "</observation>"
                            ),
                        }
                    )
                    verification_attempts += 1
                    last_checked_sql = norm
                    last_issue_codes = codes
                    final = None
                    continue
            final = parsed
            break
        if len(executed_calls) >= cfg.max_tool_calls:
            errors.append(f"tool-call budget ({cfg.max_tool_calls}) exceeded")
            break
        try:
            observation = st.dispatch(str(db_file), parsed["name"], parsed["arguments"], db_id=db_id)
        except Exception as exc:  # noqa: BLE001
            errors.append(f"tool dispatch: {type(exc).__name__}: {exc}")
            break
        sql_text = str(parsed.get("arguments", {}).get("sql") or "").strip()
        executed_calls.append((parsed["name"], sql_text))
        transcript.append({"role": "observation", "content": observation})
        messages.append({"role": "assistant", "content": assistant})
        messages.append({"role": "user", "content": f"<observation>\n{observation}\n</observation>"})

    if final is None and not errors:
        errors.append(f"no final answer after {cfg.max_turns} turns")

    final_sql = str((final or {}).get("sql") or "").strip()
    executed_sqls = [sql for name, sql in executed_calls if name == "sqlite_query" and sql]
    final_was_executed = bool(final_sql) and any(normalize_sql(s) == normalize_sql(final_sql) for s in executed_sqls)
    declared = (final or {}).get("verified_call")
    declared_matches = False
    verification_reason = ""
    if declared is None:
        verification_reason = "missing Verified call: k"
    elif not isinstance(declared, int) or declared < 1 or declared > len(executed_calls):
        verification_reason = f"verified index outside 1..{len(executed_calls)}"
    else:
        declared_tool, declared_sql = executed_calls[declared - 1]
        declared_matches = declared_tool == "sqlite_query" and normalize_sql(declared_sql) == normalize_sql(final_sql)
        if not declared_matches:
            verification_reason = "declared call is not the exact final sqlite_query"

    return {
        "transcript": transcript,
        "final": final,
        "final_sql": final_sql or None,
        "errors": errors,
        "warnings": warnings,
        "tool_calls": len(executed_calls),
        "executed_calls": [{"index": i, "tool": name, "sql": sql or None}
                           for i, (name, sql) in enumerate(executed_calls, 1)],
        "final_was_executed": final_was_executed,
        "verification": {"declared": declared, "matches": declared_matches, "reason": verification_reason},
        "v2_verification": {
            "enabled": bool(cfg.v2_inloop_verify and v2_context is not None),
            "attempts": verification_attempts,
            "checks": verification_history,
        },
    }


# --------------------------------------------------------------------------- what to submit


def _observations(episode: dict) -> list[tuple[dict, Optional[dict]]]:
    """(executed call, parsed observation JSON or None) pairs, in order."""

    obs = [t["content"] for t in episode.get("transcript", []) if t.get("role") == "observation"]
    pairs = []
    for call, text in zip(episode.get("executed_calls", []), obs):
        try:
            payload = json.loads(text)
        except Exception:  # noqa: BLE001
            payload = None
        pairs.append((call, payload))
    return pairs


def executes(sql: str, db_file: Path, db_id: str) -> bool:
    try:
        result = st.sqlite_query(str(db_file), sql, max_return_rows=1, db_id=db_id)
    except Exception:  # noqa: BLE001
        return False
    return isinstance(result, dict) and "error" not in result


def choose_final_sql(episode: Optional[dict], db_file: Path, db_id: str) -> tuple[str, str]:
    """Gold-free choice of the SQL to submit, with the reason. Order: the verified final SQL; a final SQL
    that was executed or executes now; the last sqlite_query that ran without error; a placeholder."""

    if episode:
        final_sql = episode.get("final_sql") or ""
        if final_sql and episode.get("verification", {}).get("matches"):
            return final_sql, "final_verified"
        if final_sql and episode.get("final_was_executed"):
            return final_sql, "final_executed"
        if final_sql and executes(final_sql, db_file, db_id):
            return final_sql, "final_unverified"
        for call, payload in reversed(_observations(episode)):
            if call.get("tool") == "sqlite_query" and call.get("sql") and isinstance(payload, dict) \
                    and "error" not in payload:
                return call["sql"], "last_query"
    return PLACEHOLDER_SQL, "placeholder"


# --------------------------------------------------------------------------- v2 plan / execute / audit


def v2_answer_contract(question: str, evidence: str) -> dict[str, Any]:
    return V2.build_answer_contract(question, evidence)


def v2_execute_sql(sql: str, db_file: Path, db_id: str, max_rows: int = 10) -> dict[str, Any]:
    """Run the candidate through the existing read-only sqlite_query tool."""
    if not (sql or "").strip():
        return {
            "ok": False,
            "columns": [],
            "rows": [],
            "row_count": None,
            "error": "empty_sql",
        }
    try:
        observation = st.dispatch(
            str(db_file),
            "sqlite_query",
            {"sql": sql, "max_return_rows": int(max_rows)},
            db_id=db_id,
        )
        return V2.execution_payload(observation)
    except Exception as exc:  # noqa: BLE001
        return {
            "ok": False,
            "columns": [],
            "rows": [],
            "row_count": None,
            "error": f"{type(exc).__name__}: {str(exc)[:500]}",
        }


def _execution_brief(execution: dict[str, Any], sample_rows: int = 5) -> dict[str, Any]:
    return {
        "ok": bool(execution.get("ok")),
        "columns": execution.get("columns") or [],
        "row_count": execution.get("row_count"),
        "truncated": bool(execution.get("truncated")),
        "sample_rows": [
            list(row) for row in (execution.get("rows") or [])[:sample_rows]
        ],
        "error": str(execution.get("error") or "")[:500],
    }


def _first_scalar(execution: dict[str, Any]) -> Any:
    rows = execution.get("rows") or []
    if not rows or not rows[0]:
        return None
    return rows[0][0]


def v2_verify_final_sql(
    v2_context: dict[str, Any],
    sql: str,
    db_file: Path,
    db_id: str,
    cfg: AgentConfig,
    tele: dict[str, Any],
) -> dict[str, Any]:
    """Deterministic pre-final verification with read-only database evidence.

    This function only reports objective contract/plan/grain/value facts and
    yields a feedback observation for the same agent trajectory. It never
    rewrites SQL and never sees gold.
    """
    question = str(v2_context.get("question") or "")
    evidence = str(v2_context.get("evidence") or "")
    schema_text = str(v2_context.get("schema_text") or "")
    contract = v2_context.get("contract") or {}
    plan = v2_context.get("plan")

    execution = v2_execute_sql(sql, db_file, db_id, cfg.v2_audit_rows)
    issues: list[dict[str, Any]] = []
    facts: list[str] = []
    probes: list[dict[str, Any]] = []

    if not (sql or "").strip():
        issues.append(
            {
                "code": "no_sql",
                "message": "final_answer contains no executable SQL.",
            }
        )
    else:
        violations = V2.contract_violations(
            contract, sql, execution, "final_candidate"
        )
        for code in violations:
            if code == "empty_result":
                continue
            if code == "sql_execution_error":
                message = (
                    "Final SQL failed to execute: "
                    + str(execution.get("error") or "")[:300]
                )
            elif code == "single_row_contract_violation":
                message = (
                    "Answer Contract requires exactly one row, but final SQL "
                    f"returned {execution.get('row_count')} rows."
                )
            elif code == "yes_no_format_violation":
                message = (
                    "Answer Contract requires lowercase 'yes'/'no' output, "
                    "but no yes/no literal was observed."
                )
            elif code == "unstated_null_filter":
                facts.append(
                    "Final SQL contains IS NOT NULL, but the question/Evidence "
                    "does not explicitly request non-null filtering."
                )
                continue
            elif code == "deterministic_tiebreak_missing":
                message = (
                    "Grouped top-1 query lacks LIMIT 1 or a deterministic "
                    "secondary tie-break."
                )
            elif code == "one_line_format_violation":
                message = "Question requests one-line output, but values contain newlines."
            else:
                message = f"Contract violation: {code}"
            issues.append({"code": code, "message": message})

        for mismatch in V2.plan_literal_mismatches(plan, sql):
            # Calibration found natural-language plan narratives ("all other
            # posts", "at most 160 pounds") produce too many false positives.
            # Keep it as a diagnostic fact, never as a repair trigger.
            facts.append(
                "Plan/SQL literal diagnostic: "
                + str(mismatch.get("message") or "")
            )

        # Join amplification: only for entity-level aggregate questions.
        if contract.get("entity_grain_hint"):
            for join_probe in V2.join_amplification_probes(sql, schema_text):
                joined = v2_execute_sql(
                    join_probe["joined_sql"], db_file, db_id, 1
                )
                entities = v2_execute_sql(
                    join_probe["entity_sql"], db_file, db_id, 1
                )
                joined_rows = _first_scalar(joined)
                entity_rows = _first_scalar(entities)
                probes.append(
                    {
                        "kind": "join_amplification",
                        "base_table": join_probe["base_table"],
                        "pk": join_probe["pk"],
                        "joined_rows": joined_rows,
                        "entity_rows": entity_rows,
                    }
                )
                if (
                    joined.get("ok")
                    and entities.get("ok")
                    and isinstance(joined_rows, (int, float))
                    and isinstance(entity_rows, (int, float))
                    and entity_rows > 0
                    and joined_rows > entity_rows * 1.2
                    and joined_rows - entity_rows >= 2
                ):
                    ratio = joined_rows / entity_rows
                    facts.append(
                        f"JOIN diagnostic: base entity {join_probe['base_table']}."
                        f"{join_probe['pk']} has {int(entity_rows)} distinct entities, "
                        f"but the joined result has {int(joined_rows)} rows "
                        f"({ratio:.2f}x). Verify whether this fan-out is intentional."
                    )

        # Known/active numeric values: profile zero/negative sentinels when
        # the final SQL relies on IS NOT NULL.
        for value_probe in V2.numeric_value_profile_probes(
            sql, schema_text, contract
        ):
            result = v2_execute_sql(value_probe["sql"], db_file, db_id, 1)
            if not result.get("ok") or not result.get("rows"):
                continue
            row = result["rows"][0]
            if len(row) < 5:
                continue
            total, n_null, n_zero, n_neg, n_pos = row[:5]
            n_zero = int(n_zero or 0)
            n_neg = int(n_neg or 0)
            n_null = int(n_null or 0)
            n_pos = int(n_pos or 0)
            probes.append(
                {
                    "kind": "numeric_value_profile",
                    "table": value_probe["table"],
                    "column": value_probe["column"],
                    "total": total,
                    "null": n_null,
                    "zero": n_zero,
                    "negative": n_neg,
                    "positive": n_pos,
                }
            )
            if n_zero > 0 or n_neg > 0:
                facts.append(
                    f"Value-profile diagnostic for {value_probe['table']}."
                    f"{value_probe['column']}: total={total}, null={n_null}, "
                    f"zero={n_zero}, negative={n_neg}, positive={n_pos}. "
                    "Final SQL uses IS NOT NULL; verify whether zero/negative "
                    "values are unknown sentinel encodings."
                )

        # Empty result: localize the AND condition that filters rows out.
        if execution.get("ok") and execution.get("row_count") == 0:
            recovered = []
            for empty_probe in V2.empty_result_probes(sql):
                dropped = v2_execute_sql(
                    empty_probe["drop_sql"], db_file, db_id, 1
                )
                only = v2_execute_sql(
                    empty_probe["only_sql"], db_file, db_id, 1
                )
                dropped_rows = _first_scalar(dropped)
                only_rows = _first_scalar(only)
                probes.append(
                    {
                        "kind": "empty_result",
                        "condition": empty_probe["condition"],
                        "drop_rows": dropped_rows,
                        "only_rows": only_rows,
                    }
                )
                if isinstance(dropped_rows, (int, float)) and dropped_rows > 0:
                    recovered.append(
                        (empty_probe["condition"], int(dropped_rows), only_rows)
                    )
            if recovered:
                top = recovered[:3]
                issues.append(
                    {
                        "code": "empty_result_condition_conflict",
                        "message": (
                            "Final SQL returns 0 rows. Removing one WHERE "
                            "condition recovers rows: "
                            + "; ".join(
                                f"{cond} -> {count} rows"
                                for cond, count, _ in top
                            )
                        ),
                    }
                )
            else:
                facts.append(
                    "Final SQL returned 0 rows; no simple WHERE condition probe recovered rows."
                )

        facts.extend(V2.schema_join_notes(sql, schema_text))

    hard_codes = {
        "no_sql",
        "sql_execution_error",
        "single_row_contract_violation",
        "yes_no_format_violation",
        "deterministic_tiebreak_missing",
        "one_line_format_violation",
        "empty_result_condition_conflict",
    }
    retry = any(issue.get("code") in hard_codes for issue in issues)
    feedback = ""
    if issues:
        lines = [
            "V2 DETERMINISTIC CHECK FOUND OBJECTIVE ISSUES BEFORE FINAL ANSWER:"
        ]
        for number, issue in enumerate(issues, start=1):
            lines.append(
                f"{number}. [{issue.get('code')}] "
                f"{issue.get('message') or issue.get('filter') or ''}"
            )
        if facts:
            lines.append("Observed schema/evidence notes:")
            lines.extend(f"- {item}" for item in facts[:4])
        lines.append(
            "Use sqlite_query / sqlite_peek / bm25_search_sqlite to verify these facts. "
            "Then either (a) repair the SQL and execute the revised SQL with sqlite_query "
            "before issuing a new final_answer, or (b) if observed database evidence "
            "justifies the current SQL, issue a new final_answer referencing that "
            "verified call. Do not repeat the same unverified final_answer without "
            "new evidence."
        )
        feedback = "\n".join(lines)

    return {
        "plan_available": plan is not None,
        "execution": _execution_brief(execution),
        "issues": issues,
        "facts": facts[:6],
        "probes": probes[:8],
        "retry": retry,
        "feedback": feedback,
    }


def v2_plan_question(
    llm: LLM,
    question: str,
    evidence: str,
    schema_text: str,
    contract: dict[str, Any],
    cfg: AgentConfig,
    tele: dict,
) -> tuple[Optional[dict[str, Any]], str]:
    """Gold-free planning call with one larger-budget retry on failure."""
    if not cfg.v2_plan:
        return None, ""
    messages = V2.plan_request_messages(question, evidence, schema_text, contract)
    last_error = ""
    for attempt in range(max(0, cfg.v2_plan_retries) + 1):
        max_tokens = (
            cfg.v2_plan_max_tokens
            if attempt == 0
            else max(cfg.v2_plan_retry_max_tokens, cfg.v2_plan_max_tokens * 2)
        )
        try:
            raw, finish = llm.complete(
                messages,
                0.0,
                tele,
                max_tokens=max_tokens,
            )
            obj = V2.parse_json_object(raw)
            plan = V2.normalize_plan(obj)
            if plan is not None:
                if attempt:
                    tele["v2_plan_retry_successes"] = int(
                        tele.get("v2_plan_retry_successes") or 0
                    ) + 1
                return plan, ""
            last_error = f"plan_parse_failed finish={finish}"
        except Exception as exc:  # noqa: BLE001
            last_error = f"{type(exc).__name__}: {str(exc)[:300]}"
        tele["v2_plan_retries"] = int(tele.get("v2_plan_retries") or 0) + 1
    return None, last_error


def v2_attach_prompt(
    messages: list[dict],
    meta: dict[str, Any],
    contract: dict[str, Any],
    plan: Optional[dict[str, Any]],
) -> tuple[list[dict], dict[str, Any]]:
    """Append the v2 contract/plan after the question, preserving cache breakpoints."""
    appendix = V2.prompt_appendix(contract, plan)
    out = copy.deepcopy(messages)
    if out and isinstance(out[-1].get("content"), str):
        out[-1]["content"] = out[-1]["content"].rstrip() + "\n\n" + appendix
    else:
        out.append({"role": "user", "content": appendix})
    meta = dict(meta)
    tokens = PB.estimate_tokens("\n\n" + appendix)
    meta["prompt_tokens"] = int(meta.get("prompt_tokens") or 0) + tokens
    meta["v2_appendix_tokens"] = tokens
    return out, meta


def v2_audit_and_select(
    llm: LLM,
    question: str,
    evidence: str,
    schema_text: str,
    db_file: Path,
    db_id: str,
    contract: dict[str, Any],
    plan: Optional[dict[str, Any]],
    sql: str,
    source: str,
    cfg: AgentConfig,
    tele: dict,
) -> tuple[str, str, dict[str, Any]]:
    """Risk-gated independent audit. Defaults to keeping the baseline SQL."""
    info: dict[str, Any] = {
        "answer_contract": contract,
        "plan_available": plan is not None,
        "original_sql": sql,
        "original_source": source,
        "audit_attempted": False,
        "accepted": False,
    }
    if not cfg.v2_audit:
        return sql, source, info

    execution = v2_execute_sql(sql, db_file, db_id, cfg.v2_audit_rows)
    flags = V2.risk_flags(question, evidence, contract, sql, execution, source)
    violations = V2.contract_violations(contract, sql, execution, source)
    info.update(
        {
            "risk_flags": flags,
            "contract_violations": violations,
            "original_execution": _execution_brief(execution),
        }
    )
    if not flags:
        info["audit_skip_reason"] = "no_risk_flags"
        return sql, source, info

    info["audit_attempted"] = True
    audit_messages = V2.audit_request_messages(
        question,
        evidence,
        schema_text,
        contract,
        plan,
        sql,
        execution,
        flags,
    )
    try:
        raw, finish = llm.complete(
            audit_messages,
            0.0,
            tele,
            max_tokens=cfg.v2_audit_max_tokens,
        )
        audit = V2.normalize_audit(V2.parse_json_object(raw))
        if audit is None:
            info["audit_error"] = f"audit_parse_failed finish={finish}"
            return sql, source, info
    except Exception as exc:  # noqa: BLE001
        info["audit_error"] = f"{type(exc).__name__}: {str(exc)[:300]}"
        return sql, source, info

    info["audit"] = audit
    revised = audit.get("revised_sql") or ""
    if audit["decision"] != "replace" or not revised:
        info["decision_reason"] = "auditor_kept_candidate"
        return sql, source, info
    if normalize_sql(revised) in {
        normalize_sql(sql),
        normalize_sql(PLACEHOLDER_SQL),
    }:
        info["decision_reason"] = "revised_sql_unchanged_or_placeholder"
        return sql, source, info

    revised_execution = v2_execute_sql(
        revised, db_file, db_id, cfg.v2_audit_rows
    )
    revised_violations = V2.contract_violations(
        contract, revised, revised_execution, "v2_audit_replace"
    )
    original_fallback = source in {"placeholder", "last_query", "fallback"} or (
        "sql_execution_error" in violations
    )
    if original_fallback:
        threshold = cfg.v2_audit_fallback_confidence
        accepted = bool(
            revised_execution["ok"]
            and audit["confidence"] >= threshold
        )
    elif violations:
        threshold = cfg.v2_audit_violation_confidence
        accepted = bool(
            revised_execution["ok"]
            and audit["confidence"] >= threshold
            and len(revised_violations) < len(violations)
        )
    else:
        threshold = cfg.v2_audit_soft_confidence
        accepted = bool(
            revised_execution["ok"]
            and audit["confidence"] >= threshold
            and not revised_violations
        )
    if "sql_execution_error" in revised_violations:
        accepted = False

    info.update(
        {
            "confidence_threshold": threshold,
            "revised_execution": _execution_brief(revised_execution),
            "revised_contract_violations": revised_violations,
            "accepted": accepted,
            "decision_reason": (
                "audit_replaced_sql" if accepted else "audit_replacement_rejected"
            ),
        }
    )
    if accepted:
        info["final_sql"] = revised
        info["final_source"] = "v2_audit_replace"
        return revised, "v2_audit_replace", info
    info["final_sql"] = sql
    info["final_source"] = source
    return sql, source, info


def final_result_signals(episode: Optional[dict], sql: str) -> dict[str, Any]:
    """Gold-free facts about the submitted SQL's observation (for gating and reporting)."""

    if not episode:
        return {}
    for call, payload in reversed(_observations(episode)):
        if call.get("sql") and normalize_sql(call["sql"]) == normalize_sql(sql) and isinstance(payload, dict):
            rows = payload.get("rows") or []
            single = rows[0][0] if len(rows) == 1 and rows[0] and len(rows[0]) == 1 else "n/a"
            return {"row_count": payload.get("row_count"), "truncated": payload.get("truncated"),
                    "empty": not rows, "single_null_or_zero": single in (None, 0, 0.0, "0")}
    return {}
