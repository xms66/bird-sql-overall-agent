"""Runner for the BIRD Overall submission.

  python keen_overall/run.py preflight                      check key, credit, model, one live request
  python keen_overall/run.py prep   --db-root D --out S     M-Schema + profile for every database under D
  python keen_overall/run.py run    --checkpoint A|B --questions Q --db-root D --schema-dir S --out R [--resume]
  python keen_overall/run.py export --questions Q --out R [--name test]

The two submitted checkpoints differ only in the retrieved training-set examples (CHECKPOINTS below); `run`
requires --checkpoint so that a run can never fall back to an unintended configuration.

Every question is written to R/results.jsonl as soon as it finishes, so a stopped run continues with
--resume from the first unfinished question. A failure belongs to its question (it gets fallback SQL)
except these, which stop the run so that money is not spent on a broken setup:
  - an authentication, credit or region error (HTTP 401/402/403, not OpenRouter's in-flight 402);
  - --breaker consecutive API failures;
  - most recent answers refused by the provider (finish_reason content_filter);
  - the run's cost reaching --max-cost-usd.
The key is read from OPENROUTER_API_KEY only and is never written anywhere.
"""

from __future__ import annotations

import argparse
import json
import multiprocessing as mp
import os
import sqlite3
import statistics
import sys
import threading
import time
import traceback
import urllib.request
from concurrent.futures import FIRST_COMPLETED, ThreadPoolExecutor, wait
from dataclasses import asdict
from pathlib import Path
from typing import Any, Optional

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from keen_overall_v2_4 import agent as A  # noqa: E402

OPENROUTER = "https://openrouter.ai/api/v1"
SEP = "\t----- bird -----\t"
RESULTS = "results.jsonl"
DONE_STATUSES = {"ok", "fallback"}


def log(msg: str) -> None:
    print(time.strftime("%Y-%m-%d %H:%M:%S"), msg, flush=True)


def api_key() -> str:
    key = os.environ.get("OPENROUTER_API_KEY", "").strip()
    if not key:
        raise SystemExit("OPENROUTER_API_KEY is not set")
    return key


def deepseek_key() -> str:
    key = os.environ.get("DEEPSEEK_API_KEY", "").strip()
    if not key:
        raise SystemExit("DEEPSEEK_API_KEY is not set")
    return key


def local_openai_key() -> str:
    # vLLM's OpenAI-compatible server does not require a key, but the OpenAI
    # client requires a non-empty value.
    return os.environ.get("LOCAL_OPENAI_API_KEY", "local").strip() or "local"


def make_llm(cfg: A.AgentConfig):
    if cfg.api_format == "deepseek_anthropic":
        return A.DeepSeekLLM(cfg, deepseek_key())
    if cfg.api_format == "local_openai":
        return A.LLM(cfg, local_openai_key())
    return A.LLM(cfg, api_key())


def get_json(path: str, key: Optional[str] = None) -> dict:
    req = urllib.request.Request(OPENROUTER + path, headers={"Authorization": f"Bearer {key}"} if key else {})
    with urllib.request.urlopen(req, timeout=60) as resp:
        return json.loads(resp.read().decode("utf-8"))


# The submitted checkpoints. Everything not listed here is the AgentConfig default.
#   A: the agent plus 3 retrieved BIRD-train examples per question (output conventions).
#   B: the agent alone (the configuration of the 81.94 dev run).
CHECKPOINTS: dict[str, dict[str, Any]] = {"A": {"examples_k": 3}, "B": {"examples_k": 0}}
DEV_OPTIONS = ("examples_k", "examples_file", "conventions", "rules_file")


def _given(name: str, value: Any) -> bool:
    return value is not None if name == "examples_k" else bool(value)  # --examples-k 0 is an explicit choice


def config_from(args: argparse.Namespace, need_checkpoint: bool = False) -> A.AgentConfig:
    dev = {name: getattr(args, name) for name in DEV_OPTIONS if _given(name, getattr(args, name))}
    if args.checkpoint:
        if dev:
            flags = ", ".join("--" + n.replace("_", "-") for n in dev)
            raise SystemExit(f"{flags}: development options cannot be combined with --checkpoint")
        options = dict(CHECKPOINTS[args.checkpoint])
    elif need_checkpoint and "examples_k" not in dev:
        raise SystemExit("choose the configuration: --checkpoint A or --checkpoint B")
    else:
        options = dev
    api_format = getattr(args, "api_format", "openrouter")
    base_url = getattr(args, "base_url", "").strip()
    if not base_url:
        base_url = (
            "http://127.0.0.1:18082/v1"
            if api_format == "local_openai"
            else "https://openrouter.ai/api/v1"
        )
    max_tokens = int(args.max_tokens)
    plan_max_tokens = 1400
    audit_max_tokens = 2600
    if api_format == "deepseek_anthropic":
        # DeepSeek Flash counts internal thinking tokens against max_tokens.
        max_tokens = max(max_tokens, 8192)
        plan_max_tokens = 6144
        audit_max_tokens = 8192
    return A.AgentConfig(
        api_format=api_format,
        model=args.model,
        base_url=base_url,
        providers=tuple(p for p in args.providers.split(",") if p),
        budget_ladder=tuple(int(b) for b in args.budget_ladder.split(",")),
        reasoning_effort=args.reasoning_effort,
        max_tokens=max_tokens,
        v2_plan_max_tokens=plan_max_tokens,
        v2_plan_retries=int(getattr(args, "v2_plan_retries", 1)),
        v2_plan_retry_max_tokens=int(
            getattr(args, "v2_plan_retry_max_tokens", 12288)
        ),
        v2_audit_max_tokens=audit_max_tokens,
        v2_plan=not bool(getattr(args, "no_v2_plan", False)),
        v2_audit=(
            bool(getattr(args, "v2_audit", False))
            and not bool(getattr(args, "no_v2_audit", False))
        ),
        v2_inloop_verify=not bool(
            getattr(args, "no_v2_inloop_verify", False)
        ),
        v2_inloop_max_repair=int(
            getattr(args, "v2_inloop_max_repair", 2)
        ),
        v2_grain_probes=not bool(getattr(args, "no_v2_grain_probes", False)),
        v2_missing_probes=not bool(getattr(args, "no_v2_missing_probes", False)),
        v2_second_pass=(
            bool(getattr(args, "v2_second_pass", False))
            and not bool(getattr(args, "no_v2_second_pass", False))
        ),
        v2_second_max_tokens=max(max_tokens, 12288),
        v2_second_temperature=float(getattr(args, "v2_second_temperature", 0.6)),
        v2_audit_soft_confidence=float(
            getattr(args, "v2_audit_soft_confidence", 0.88)
        ),
        v2_audit_violation_confidence=float(
            getattr(args, "v2_audit_violation_confidence", 0.78)
        ),
        v2_audit_fallback_confidence=float(
            getattr(args, "v2_audit_fallback_confidence", 0.60)
        ),
        **options,
    )


# --------------------------------------------------------------------------- preflight


def cmd_preflight(args: argparse.Namespace) -> int:
    cfg = config_from(args)
    if cfg.api_format == "local_openai":
        tele = A.new_telemetry()
        try:
            text, finish = A.LLM(cfg, local_openai_key()).complete(
                [{"role": "user", "content": "Reply with exactly the word: OK"}],
                cfg.temperature,
                tele,
            )
            log(f"live local request: finish={finish} text={text.strip()[:20]!r}")
            return 0 if finish == "stop" and text.strip() else 1
        except Exception as exc:  # noqa: BLE001
            log(f"PREFLIGHT FAILED: {type(exc).__name__}: {str(exc)[:300]}")
            return 1
    if cfg.api_format == "deepseek_anthropic":
        key = deepseek_key()
        tele = A.new_telemetry()
        try:
            text, finish = A.DeepSeekLLM(cfg, key).complete(
                [{"role": "user", "content": "Reply with exactly the word: OK"}],
                cfg.temperature,
                tele,
            )
            log(f"live DeepSeek request: finish={finish} text={text.strip()[:20]!r}")
            return 0 if finish == "stop" and text.strip() else 1
        except Exception as exc:  # noqa: BLE001
            log(f"PREFLIGHT FAILED: {type(exc).__name__}: {str(exc)[:300]}")
            return 1
    key = api_key()
    problems = []
    try:
        info = get_json("/key", key).get("data", {})
        credits = get_json("/credits", key).get("data", {})
        balance = float(credits.get("total_credits", 0)) - float(credits.get("total_usage", 0))
        remaining = info.get("limit_remaining")
        spendable = balance if remaining is None else min(balance, float(remaining))
        log(f"key limit_remaining={remaining} account_balance={balance:.2f} spendable={spendable:.2f}")
        if spendable < args.min_credit:
            problems.append(f"spendable credit {spendable:.2f} < --min-credit {args.min_credit}")
    except Exception as exc:  # noqa: BLE001
        problems.append(f"cannot read key/credit info: {exc}")
    try:
        models = {m["id"]: m for m in get_json("/models").get("data", [])}
        model = models.get(cfg.model)
        if model is None:
            problems.append(f"model {cfg.model} is not listed by OpenRouter")
        elif "stop" not in (model.get("supported_parameters") or []):
            problems.append(f"model {cfg.model} does not list `stop` (the client-side clip still applies)")
        else:
            log(f"model {cfg.model} listed; prompt ${model['pricing']['prompt']}/token")
    except Exception as exc:  # noqa: BLE001
        problems.append(f"cannot list models: {exc}")
    try:
        tele = A.new_telemetry()
        text, finish = A.LLM(cfg, key).complete(
            [{"role": "user", "content": "Reply with exactly the word: OK"}], cfg.temperature, tele)
        log(f"live request: finish={finish} text={text.strip()[:20]!r} cost=${tele['cost_usd']:.5f}")
        if finish != "stop" or not text.strip():
            problems.append(f"live request did not finish normally (finish_reason={finish})")
    except Exception as exc:  # noqa: BLE001
        problems.append(f"live request failed: {type(exc).__name__}: {str(exc)[:300]}")
    for p in problems:
        log("PREFLIGHT PROBLEM: " + p)
    log("PREFLIGHT OK" if not problems else "PREFLIGHT FAILED")
    return 0 if not problems else 1


# --------------------------------------------------------------------------- prep


def _prep_one(db_root: str, out: str, db_id: str, queue: Any) -> None:
    try:
        sys.path.insert(0, str(A.VENDOR))
        import generate_mschema as G

        out_path = Path(out)
        config = G.SourceConfig(name=out_path.name, sample_candidates=(), sqlite_root=Path(db_root),
                                description_root=Path(db_root))
        G.generate_one(config, db_id, out_path.parent, top_threshold=5, null_threshold=0.20, strict=True)
        queue.put(("ok", ""))
    except Exception as exc:  # noqa: BLE001
        queue.put(("error", f"{type(exc).__name__}: {exc}"[:500]))


def basic_schema(db_file: Path, db_id: str) -> str:
    """Fallback when the full M-Schema cannot be built in time: tables, columns, types, keys (no statistics)."""

    conn = sqlite3.connect(f"file:{db_file}?mode=ro", uri=True)
    try:
        lines = [f"【DB_ID】 {db_id}", "【Dialect】 SQLite", "【Schema】 (basic: statistics unavailable)"]
        tables = [r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%'")]
        for t in tables:
            lines.append(f"# Table: {t}")
            lines.append("[")
            for cid, name, ctype, notnull, _default, pk in conn.execute(f'PRAGMA table_info("{t}")'):
                flags = ", PK" if pk else ""
                flags += ", Not Null" if notnull else ""
                lines.append(f"  {name}:{ctype or 'UNKNOWN'}{flags}")
            lines.append("]")
        fks = []
        for t in tables:
            for row in conn.execute(f'PRAGMA foreign_key_list("{t}")'):
                fks.append(f"{t}.{row[3]}={row[2]}.{row[4]}")
        if fks:
            lines.append("【Foreign keys】")
            lines += fks
        return "\n".join(lines) + "\n"
    finally:
        conn.close()


def cmd_prep(args: argparse.Namespace) -> int:
    db_root, out = Path(args.db_root).resolve(), Path(args.out).resolve()
    out.mkdir(parents=True, exist_ok=True)
    ids = sorted(p.name for p in db_root.iterdir() if (p / f"{p.name}.sqlite").is_file())
    log(f"prep: {len(ids)} databases under {db_root} -> {out}")
    status = {}
    ctx = mp.get_context("spawn")
    for db_id in ids:
        if (out / f"{db_id}.txt").is_file() and not args.force:
            status[db_id] = "exists"
            continue
        t0 = time.time()
        queue = ctx.Queue()
        proc = ctx.Process(target=_prep_one, args=(str(db_root), str(out), db_id, queue))
        proc.start()
        proc.join(args.timeout_s)
        if proc.is_alive():
            proc.terminate()
            proc.join()
            result = ("timeout", f"over {args.timeout_s}s")
        else:
            result = queue.get() if not queue.empty() else ("error", f"exit code {proc.exitcode}")
        if result[0] != "ok":
            (out / f"{db_id}.txt").write_text(basic_schema(db_root / db_id / f"{db_id}.sqlite", db_id), encoding="utf-8")
        status[db_id] = result[0]
        log(f"prep {db_id}: {result[0]} {result[1]} ({time.time() - t0:.1f}s)")
    (out / "prep_status.json").write_text(json.dumps(status, indent=1))
    bad = [d for d, s in status.items() if s not in ("ok", "exists")]
    log(f"prep done: {len(ids)} databases, basic-schema fallback for {len(bad)}: {bad}")
    return 0


# --------------------------------------------------------------------------- run


def load_questions(path: Path) -> list[dict]:
    data = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(data, list):
        raise SystemExit(f"{path} must be a JSON list")
    return data


def load_done(results: Path) -> dict[int, dict]:
    done: dict[int, dict] = {}
    if results.exists():
        for line in results.open(encoding="utf-8"):
            if line.strip():
                row = json.loads(line)
                done[int(row["index"])] = row  # the last line for an index wins
    return done


def classify_api_error(exc: BaseException) -> Optional[str]:
    """'fatal' for errors that will not go away by retrying, 'api' for other API errors, None otherwise."""

    code = getattr(exc, "status_code", None)
    if code is not None:
        if code in (401, 403) or (
            code == 402 and "in_flight_budget_exhausted" not in str(exc)
        ):
            return "fatal"
        return "api"
    try:
        import openai
    except Exception:  # noqa: BLE001
        return None
    if not isinstance(exc, openai.APIError):
        return None
    code = getattr(exc, "status_code", None)
    if code in (401, 403) or (code == 402 and "in_flight_budget_exhausted" not in str(exc)):
        return "fatal"
    return "api"


def solve(i: int, q: dict, args: argparse.Namespace, cfg: A.AgentConfig, llm: A.LLM) -> dict:
    db_id = q["db_id"]
    db_file = Path(args.db_root) / db_id / f"{db_id}.sqlite"
    tele = A.new_telemetry()
    row: dict[str, Any] = {"index": i, "question_id": q.get("question_id"), "db_id": db_id}
    t0 = time.time()
    episode, meta = None, None
    schema = ""
    contract = None
    plan = None
    plan_error = ""
    try:
        schema = (Path(args.schema_dir) / f"{db_id}.txt").read_text(encoding="utf-8")
        contract = A.v2_answer_contract(q["question"], q.get("evidence") or "")
        if cfg.v2_plan:
            plan, plan_error = A.v2_plan_question(
                llm,
                q["question"],
                q.get("evidence") or "",
                schema,
                contract,
                cfg,
                tele,
            )
        messages, meta = A.build_prompt(q["question"], q.get("evidence") or "", schema, cfg, db_id=db_id)
        if cfg.v2_plan or cfg.v2_audit:
            messages, meta = A.v2_attach_prompt(messages, meta, contract, plan)
        v2_context = None
        if contract is not None and cfg.v2_inloop_verify:
            v2_context = {
                "question": q["question"],
                "evidence": q.get("evidence") or "",
                "schema_text": schema,
                "contract": contract,
                "plan": plan,
            }
        episode = A.run_episode(
            llm,
            messages,
            db_file,
            db_id,
            cfg,
            tele,
            v2_context=v2_context,
        )
        status, error = "ok", ""
    except Exception as exc:  # noqa: BLE001
        kind = classify_api_error(exc)
        status = {"fatal": "api_fatal", "api": "api_error"}.get(kind, "crashed")
        error = f"{type(exc).__name__}: {str(exc)[:500]}"
        if status == "crashed":
            error += "\n" + traceback.format_exc()[-1500:]
    sql, source = A.choose_final_sql(episode, db_file, db_id)
    v2_info: dict[str, Any] = {}
    if contract is not None:
        v2_info = {
            "answer_contract": contract,
            "plan": plan,
            "plan_error": plan_error,
        }
        if episode and episode.get("v2_verification"):
            v2_info["inloop_verification"] = episode["v2_verification"]
        if schema and cfg.v2_second_pass and status == "ok":
            try:
                sql, source, second_info = A.v2_second_pass_and_select(
                    llm,
                    q["question"],
                    q.get("evidence") or "",
                    schema,
                    db_file,
                    db_id,
                    contract,
                    plan,
                    sql,
                    source,
                    cfg,
                    tele,
                )
                v2_info["second_pass"] = second_info
            except Exception as exc:  # noqa: BLE001
                v2_info["second_pass_outer_error"] = (
                    f"{type(exc).__name__}: {str(exc)[:300]}"
                )
        if schema and cfg.v2_audit:
            try:
                sql, source, audit_info = A.v2_audit_and_select(
                    llm,
                    q["question"],
                    q.get("evidence") or "",
                    schema,
                    db_file,
                    db_id,
                    contract,
                    plan,
                    sql,
                    source,
                    cfg,
                    tele,
                )
                v2_info.update(audit_info)
                v2_info["plan"] = plan
                v2_info["plan_error"] = plan_error
            except Exception as exc:  # noqa: BLE001
                v2_info["audit_outer_error"] = f"{type(exc).__name__}: {str(exc)[:300]}"
    if source.startswith("v2_2_second_") or source == "v2_audit_replace":
        status = "ok"
    elif status == "ok" and not source.startswith("final"):
        status = "fallback"
    tele["cost_usd"] = round(tele["cost_usd"], 6)
    row.update(status=status, sql=sql, source=source, error=error, secs=round(time.time() - t0, 1),
               signals=A.final_result_signals(episode, sql), telemetry=tele, prompt_meta=meta,
               episode=episode, v2=v2_info)
    return row


def cmd_run(args: argparse.Namespace) -> int:
    cfg = config_from(args, need_checkpoint=True)
    out = Path(args.out)
    out.mkdir(parents=True, exist_ok=True)
    results = out / RESULTS
    cfg_path = out / "config.json"
    cfg_now = {"checkpoint": args.checkpoint or None, "agent": asdict(cfg),
               "questions": str(Path(args.questions).resolve()),
               "subset_file": str(Path(args.subset_file).resolve()) if args.subset_file else None}
    if results.exists() and not args.resume:
        raise SystemExit(f"{results} exists; pass --resume to continue it, or choose a new --out")
    if cfg_path.exists() and json.loads(cfg_path.read_text()) != json.loads(json.dumps(cfg_now)):
        raise SystemExit(f"--resume with a different configuration than {cfg_path}; choose a new --out")
    cfg_path.write_text(json.dumps(cfg_now, indent=1))
    questions = load_questions(Path(args.questions))
    done = {i: r for i, r in load_done(results).items() if r.get("status") in DONE_STATUSES}
    wanted = range(len(questions))
    if args.subset_file:  # development only: a JSON list of question indices to answer
        wanted = sorted(set(json.loads(Path(args.subset_file).read_text())))
    todo = [i for i in wanted if i not in done][: args.limit or None]
    spent = sum(float(r.get("telemetry", {}).get("cost_usd") or 0) for r in done.values())
    log(f"run: checkpoint={args.checkpoint or '(development options)'} examples_k={cfg.examples_k}; "
        f"{len(questions)} questions, {len(done)} done, {len(todo)} to do, cost so far ${spent:.2f}, "
        f"workers={args.workers}, model={cfg.model}, providers={','.join(cfg.providers)}")
    llm = make_llm(cfg)
    lock = threading.Lock()
    state = {"spent": spent, "consecutive_api": 0, "stop": "", "finished": 0, "recent_refusals": []}

    def record(row: dict) -> None:
        with lock:
            with results.open("a", encoding="utf-8") as f:
                f.write(json.dumps(row, ensure_ascii=False) + "\n")
            state["spent"] += float(row["telemetry"].get("cost_usd") or 0)
            state["finished"] += 1
            refused = row["telemetry"]["finish_reasons"].get("content_filter", 0) > 0
            state["recent_refusals"] = (state["recent_refusals"] + [refused])[-20:]
            if row["status"] == "api_fatal":
                state["stop"] = f"fatal API error: {row['error'][:200]}"
            elif row["status"] == "api_error":
                state["consecutive_api"] += 1
                if state["consecutive_api"] >= args.breaker:
                    state["stop"] = f"{args.breaker} consecutive API failures; last: {row['error'][:200]}"
            else:
                state["consecutive_api"] = 0
            if len(state["recent_refusals"]) >= 10 and sum(state["recent_refusals"]) * 2 > len(state["recent_refusals"]):
                state["stop"] = "most recent answers were refused by the provider (content_filter)"
            if args.max_cost_usd and state["spent"] >= args.max_cost_usd:
                state["stop"] = f"cost ${state['spent']:.2f} reached --max-cost-usd {args.max_cost_usd}"
            if state["finished"] % args.progress_every == 0:
                log(f"progress: {state['finished']}/{len(todo)} finished this session, cost ${state['spent']:.2f}")

    queue = list(todo)
    with ThreadPoolExecutor(args.workers) as pool:
        running = set()
        while queue or running:
            while queue and len(running) < args.workers and not state["stop"]:
                i = queue.pop(0)
                running.add(pool.submit(solve, i, questions[i], args, cfg, llm))
            if not running:
                break
            finished, running = wait(running, return_when=FIRST_COMPLETED)
            for fut in finished:
                record(fut.result())
    summary = summarize(questions, load_done(results), out)
    if state["stop"]:
        log(f"STOPPED: {state['stop']}. Fix the cause, then rerun the same command with --resume.")
        return 2
    log(f"run finished: {json.dumps(summary['status'])} cost ${summary['cost_usd']:.2f}")
    return 0


# --------------------------------------------------------------------------- export / summary


def summarize(questions: list[dict], rows: dict[int, dict], out: Path) -> dict:
    status: dict[str, int] = {}
    source: dict[str, int] = {}
    for r in rows.values():
        status[r["status"]] = status.get(r["status"], 0) + 1
        source[r["source"]] = source.get(r["source"], 0) + 1
    secs = [r["secs"] for r in rows.values()]
    summary = {
        "questions": len(questions), "answered": len(rows), "missing": len(questions) - len(rows),
        "status": status, "sql_source": source,
        "cost_usd": round(sum(float(r["telemetry"].get("cost_usd") or 0) for r in rows.values()), 4),
        "prompt_tokens": sum(int(r["telemetry"].get("prompt_tokens") or 0) for r in rows.values()),
        "completion_tokens": sum(int(r["telemetry"].get("completion_tokens") or 0) for r in rows.values()),
        "api_calls": sum(int(r["telemetry"].get("api_calls") or 0) for r in rows.values()),
        "empty_result": sum(1 for r in rows.values() if (r.get("signals") or {}).get("empty")),
        "secs_p50": statistics.median(secs) if secs else None,
        "secs_p95": sorted(secs)[int(0.95 * (len(secs) - 1))] if secs else None,
    }
    v2_rows = [r.get("v2") or {} for r in rows.values() if r.get("v2")]
    if v2_rows:
        risk_counts: dict[str, int] = {}
        issue_counts: dict[str, int] = {}
        for item in v2_rows:
            for flag in item.get("risk_flags") or item.get("contract_violations") or []:
                risk_counts[flag] = risk_counts.get(flag, 0) + 1
            for check in (item.get("inloop_verification") or {}).get("checks") or []:
                for issue in check.get("issues") or []:
                    code = str(issue.get("code") or "")
                    if code:
                        issue_counts[code] = issue_counts.get(code, 0) + 1
        summary["v2"] = {
            "plan_available": sum(1 for item in v2_rows if item.get("plan")),
            "plan_errors": sum(1 for item in v2_rows if item.get("plan_error")),
            "audit_attempted": sum(1 for item in v2_rows if item.get("audit_attempted")),
            "audit_accepted": sum(1 for item in v2_rows if item.get("accepted")),
            "risk_flag_counts": dict(sorted(risk_counts.items())),
            "inloop_enabled": sum(
                1
                for item in v2_rows
                if (item.get("inloop_verification") or {}).get("enabled")
            ),
            "inloop_retry_questions": sum(
                1
                for item in v2_rows
                if int((item.get("inloop_verification") or {}).get("attempts") or 0) > 0
            ),
            "inloop_total_retries": sum(
                int((item.get("inloop_verification") or {}).get("attempts") or 0)
                for item in v2_rows
            ),
            "inloop_issue_counts": dict(sorted(issue_counts.items())),
        }
    (out / "summary.json").write_text(json.dumps(summary, indent=1))
    return summary


def cmd_export(args: argparse.Namespace) -> int:
    questions = load_questions(Path(args.questions))
    out = Path(args.out)
    rows = load_done(out / RESULTS)
    pred = {}
    missing = []
    for i, q in enumerate(questions):
        row = rows.get(i)
        if row is None:
            missing.append(i)
        sql = (row or {}).get("sql") or A.PLACEHOLDER_SQL
        pred[str(i)] = " ".join(sql.split()) + SEP + q["db_id"]
    path = out / f"predict_{args.name}.json"
    path.write_text(json.dumps(pred, indent=4, ensure_ascii=False))
    summary = summarize(questions, rows, out)
    log(f"exported {len(pred)} predictions -> {path}; missing (placeholder): {len(missing)}; summary {summary['status']}")
    return 0 if not missing else 1


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = ap.add_subparsers(dest="cmd", required=True)

    def agent_flags(p: argparse.ArgumentParser) -> None:
        p.add_argument("--api-format", choices=["openrouter", "deepseek_anthropic", "local_openai"],
                       default="openrouter", help="LLM API adapter")
        p.add_argument("--checkpoint", choices=sorted(CHECKPOINTS), default="",
                       help="submitted configuration: A = with 3 retrieved training examples, B = without")
        p.add_argument("--model", default="anthropic/claude-opus-5.5")
        p.add_argument("--base-url", default="",
                       help="OpenAI-compatible base URL (default depends on --api-format)")
        p.add_argument("--providers", default="anthropic,google-vertex", help="OpenRouter provider order, no fallback")
        p.add_argument("--budget-ladder", default="16000,20000", help="prompt token budgets tried in order")
        p.add_argument("--reasoning-effort", default="")
        p.add_argument("--max-tokens", type=int, default=8192)
        # Development options (not used by the checkpoints; refused together with --checkpoint)
        p.add_argument("--examples-k", type=int, default=None, help="development: retrieved examples per question")
        p.add_argument("--examples-file", default="", help="development: default keen_overall/data/train_examples.jsonl")
        p.add_argument("--conventions", action="store_true", help="development: append the output-conventions note")
        p.add_argument("--rules-file", default="", help="development: text file of rules appended after the question")
        p.add_argument("--no-v2-plan", action="store_true", help="v2 ablation: disable the pre-SQL plan")
        p.add_argument("--v2-audit", action="store_true", help="v2.1 ablation: enable legacy post-hoc LLM audit")
        p.add_argument("--no-v2-audit", action="store_true", help="compatibility: disable legacy post-hoc audit")
        p.add_argument("--no-v2-inloop-verify", action="store_true",
                       help="v2.1 ablation: disable deterministic in-loop verification")
        p.add_argument("--v2-inloop-max-repair", type=int, default=2,
                       help="v2.1: max in-loop verification feedback retries per question")
        p.add_argument("--no-v2-grain-probes", action="store_true",
                       help="v2.2 ablation: disable P1 grain/fan-out feedback")
        p.add_argument("--no-v2-missing-probes", action="store_true",
                       help="v2.2 ablation: disable P1 missing-value feedback")
        p.add_argument("--no-v2-second-pass", action="store_true",
                       help="v2.2 ablation: disable P3 independent second solution")
        p.add_argument("--v2-second-pass", action="store_true",
                       help="v2.2 experimental: enable P3 independent second solution")
        p.add_argument("--v2-second-temperature", type=float, default=0.6,
                       help="v2.2: sampling temperature for the independent second solution")
        p.add_argument("--v2-plan-retries", type=int, default=1,
                       help="v2.1: retry a failed planner JSON request")
        p.add_argument("--v2-plan-retry-max-tokens", type=int, default=12288,
                       help="v2.1: max output tokens for planner retries")
        p.add_argument("--v2-audit-soft-confidence", type=float, default=0.88,
                       help="v2: confidence needed to replace a valid risky SQL")
        p.add_argument("--v2-audit-violation-confidence", type=float, default=0.78,
                       help="v2: confidence needed when a contract violation exists")
        p.add_argument("--v2-audit-fallback-confidence", type=float, default=0.60,
                       help="v2: confidence needed to rescue a fallback/placeholder SQL")

    p = sub.add_parser("preflight"); agent_flags(p)
    p.add_argument("--min-credit", type=float, default=5.0)
    p = sub.add_parser("prep")
    p.add_argument("--db-root", required=True); p.add_argument("--out", required=True)
    p.add_argument("--timeout-s", type=float, default=7200.0); p.add_argument("--force", action="store_true")
    p = sub.add_parser("run"); agent_flags(p)
    p.add_argument("--questions", required=True); p.add_argument("--db-root", required=True)
    p.add_argument("--schema-dir", required=True); p.add_argument("--out", required=True)
    p.add_argument("--workers", type=int, default=8); p.add_argument("--limit", type=int, default=0)
    p.add_argument("--resume", action="store_true"); p.add_argument("--max-cost-usd", type=float, default=0.0)
    p.add_argument("--breaker", type=int, default=5); p.add_argument("--progress-every", type=int, default=25)
    p.add_argument("--subset-file", default="", help="development only: JSON list of question indices to answer")
    p = sub.add_parser("export")
    p.add_argument("--questions", required=True); p.add_argument("--out", required=True)
    p.add_argument("--name", default="test")
    a = ap.parse_args()
    return {"preflight": cmd_preflight, "prep": cmd_prep, "run": cmd_run, "export": cmd_export}[a.cmd](a)


if __name__ == "__main__":
    raise SystemExit(main())
