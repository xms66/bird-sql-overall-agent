#!/usr/bin/env python3
"""Resumable background runner for Schema Router v4 on the remaining 265.

Each question runs in an isolated subprocess so that one API/parse failure
cannot corrupt the whole batch. Validated item files are atomically committed,
and status/progress files are updated after every completion.
"""

from __future__ import annotations

import argparse
import json
import os
import shutil
import subprocess
import sys
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime, timezone
from pathlib import Path
from typing import Any


def utc_now() -> str:
    return datetime.now(timezone.utc).isoformat()


def atomic_write_json(path: Path, payload: Any) -> None:
    tmp = path.with_name(path.name + f".{os.getpid()}.tmp")
    tmp.write_text(
        json.dumps(payload, ensure_ascii=False, indent=2),
        encoding="utf-8",
    )
    os.replace(tmp, path)


def read_openrouter_key(env_file: Path | None = None) -> str:
    value = os.environ.get("OPENROUTER_API_KEY", "").strip()
    if value:
        return value
    candidates: list[Path] = []
    if env_file is not None:
        candidates.append(env_file)
    candidates.extend(
        [
            Path.cwd() / ".env",
            Path.home() / ".config" / "bird-sql" / ".env",
        ]
    )
    for candidate in candidates:
        if not candidate.is_file():
            continue
        for line in candidate.read_text(encoding="utf-8").splitlines():
            if line.startswith("OPENROUTER_API_KEY="):
                parsed = line.split("=", 1)[1].strip().strip('"').rstrip("\r")
                if parsed:
                    return parsed
    raise RuntimeError(
        "OPENROUTER_API_KEY is not set and no .env file was found"
    )


def usage_cost(usage: dict[str, Any]) -> float:
    try:
        return float(usage.get("cost") or 0.0)
    except Exception:
        return 0.0


def record_cost(record: dict[str, Any]) -> float:
    total = 0.0
    for usage in record.get("router_usage", []) or []:
        total += usage_cost(usage)
    for candidate in record.get("candidates", []) or []:
        total += usage_cost(candidate.get("usage", {}))
    total += usage_cost(record.get("judge_usage", {}))
    return total


def parse_item_file(path: Path, index: int) -> dict[str, Any] | None:
    if not path.exists():
        return None
    try:
        records = [
            json.loads(line)
            for line in path.read_text(encoding="utf-8").splitlines()
            if line.strip()
        ]
    except Exception:
        return None
    for record in records:
        if (
            record.get("index") == index
            and "error" not in record
            and record.get("judge_parse_ok") is True
            and record.get("candidates")
        ):
            return record
    return None


def attempt_count(attempt_dir: Path, index: int) -> int:
    return len(list(attempt_dir.glob(f"{index}_attempt*.log")))


def run_one(
    index: int,
    run_dir: Path,
    router_script: Path,
    env: dict[str, str],
    timeout_seconds: int,
) -> dict[str, Any]:
    items_dir = run_dir / "items"
    tmp_dir = run_dir / "tmp"
    attempts_dir = run_dir / "attempts"
    for directory in (items_dir, tmp_dir, attempts_dir):
        directory.mkdir(parents=True, exist_ok=True)

    existing = parse_item_file(items_dir / f"{index}.jsonl", index)
    if existing is not None:
        return {
            "index": index,
            "ok": True,
            "skipped": True,
            "record": existing,
            "attempt": attempt_count(attempts_dir, index),
            "elapsed_seconds": 0.0,
            "error": "",
        }

    attempt = attempt_count(attempts_dir, index) + 1
    tmp_output = tmp_dir / f"{index}_attempt{attempt}.jsonl"
    if tmp_output.exists():
        tmp_output.unlink()
    log_path = attempts_dir / f"{index}_attempt{attempt}.log"
    command = [
        sys.executable,
        str(router_script),
        "--indices",
        str(index),
        "--workers",
        "1",
        "--output",
        str(tmp_output),
    ]
    started = time.time()
    error = ""
    return_code = None
    try:
        with log_path.open("w", encoding="utf-8") as log_stream:
            completed = subprocess.run(
                command,
                env=env,
                stdout=log_stream,
                stderr=subprocess.STDOUT,
                timeout=timeout_seconds,
                check=False,
            )
            return_code = completed.returncode
    except subprocess.TimeoutExpired:
        error = f"timeout_after_{timeout_seconds}s"
    except Exception as exc:
        error = f"{type(exc).__name__}: {exc}"

    elapsed = round(time.time() - started, 2)
    record = parse_item_file(tmp_output, index) if tmp_output.exists() else None
    if return_code == 0 and record is not None:
        target = items_dir / f"{index}.jsonl"
        os.replace(tmp_output, target)
        return {
            "index": index,
            "ok": True,
            "skipped": False,
            "record": record,
            "attempt": attempt,
            "elapsed_seconds": elapsed,
            "error": "",
        }

    if not error:
        if return_code not in (0, None):
            error = f"return_code_{return_code}"
        elif tmp_output.exists():
            error = "output_missing_valid_record"
        else:
            error = "output_file_missing"
    if tmp_output.exists():
        failed_copy = attempts_dir / f"{index}_attempt{attempt}.jsonl"
        shutil.move(str(tmp_output), str(failed_copy))
    return {
        "index": index,
        "ok": False,
        "skipped": False,
        "record": None,
        "attempt": attempt,
        "elapsed_seconds": elapsed,
        "error": error,
    }


def rebuild_combined(run_dir: Path, indices: list[int]) -> int:
    items_dir = run_dir / "items"
    records = []
    for index in indices:
        record = parse_item_file(items_dir / f"{index}.jsonl", index)
        if record is not None:
            records.append(record)
    target = run_dir / "results.jsonl"
    tmp = run_dir / f"results.{os.getpid()}.tmp"
    with tmp.open("w", encoding="utf-8") as stream:
        for record in records:
            stream.write(json.dumps(record, ensure_ascii=False, default=str) + "\n")
    os.replace(tmp, target)
    return len(records)


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument(
        "--run-dir",
        default=str(
            Path.cwd() / "runs" / "schema_router_v4_remaining265"
        ),
    )
    parser.add_argument(
        "--router-script",
        default=str(
            Path(__file__).resolve().parent
            / "schema_router_v4_contracts_opus_only.py"
        ),
    )
    parser.add_argument(
        "--summarizer",
        default=str(
            Path(__file__).resolve().parent
            / "summarize_v4_remaining265.py"
        ),
    )
    parser.add_argument("--env-file", default="")
    parser.add_argument("--concurrency", type=int, default=2)
    parser.add_argument("--max-attempts", type=int, default=3)
    parser.add_argument("--retry-wait", type=int, default=45)
    parser.add_argument("--timeout", type=int, default=1800)
    args = parser.parse_args()

    run_dir = Path(args.run_dir)
    run_dir.mkdir(parents=True, exist_ok=True)
    indices = [
        int(item)
        for item in json.loads(
            (run_dir / "indices.json").read_text(encoding="utf-8")
        )
    ]
    router_script = Path(args.router_script)
    if not router_script.exists():
        raise SystemExit(f"Missing router script: {router_script}")

    env = os.environ.copy()
    env["OPENROUTER_API_KEY"] = read_openrouter_key(
        Path(args.env_file) if args.env_file else None
    )
    env["PYTHONIOENCODING"] = "utf-8"

    started_at = utc_now()
    completed_records: dict[int, dict[str, Any]] = {}
    attempts: dict[str, int] = {}
    for index in indices:
        record = parse_item_file(run_dir / "items" / f"{index}.jsonl", index)
        if record is not None:
            completed_records[index] = record
        attempts[str(index)] = attempt_count(run_dir / "attempts", index)

    status_path = run_dir / "status.json"
    progress_path = run_dir / "progress.log"
    status: dict[str, Any] = {
        "state": "starting",
        "pid": os.getpid(),
        "started_at": started_at,
        "updated_at": started_at,
        "finished_at": None,
        "total": len(indices),
        "completed": len(completed_records),
        "remaining": len(indices) - len(completed_records),
        "permanent_failures": {},
        "attempts": attempts,
        "concurrency": args.concurrency,
        "max_attempts": args.max_attempts,
        "total_cost_usd": round(
            sum(record_cost(record) for record in completed_records.values()), 6
        ),
        "last_index": None,
        "last_error": "",
    }
    atomic_write_json(status_path, status)

    def log_progress(message: str) -> None:
        line = f"[{utc_now()}] {message}"
        print(line, flush=True)
        with progress_path.open("a", encoding="utf-8") as stream:
            stream.write(line + "\n")

    log_progress(
        f"driver_start total={len(indices)} already_completed={len(completed_records)}"
    )

    permanent_failures: dict[str, str] = {}
    pending = []
    for index in indices:
        if index in completed_records:
            continue
        if attempts.get(str(index), 0) >= args.max_attempts:
            permanent_failures[str(index)] = (
                f"max_attempts_already_reached_{attempts.get(str(index), 0)}"
            )
        else:
            pending.append(index)
    status["permanent_failures"] = permanent_failures
    atomic_write_json(status_path, status)
    last_combined_rebuild = len(completed_records)

    for pass_number in range(1, args.max_attempts + 1):
        if not pending:
            break
        status["state"] = (
            "running" if pass_number == 1 else f"retrying_pass_{pass_number}"
        )
        status["pass"] = pass_number
        status["updated_at"] = utc_now()
        atomic_write_json(status_path, status)
        log_progress(
            f"pass_start pass={pass_number} pending={len(pending)}"
        )
        failed_this_pass: list[int] = []
        failure_errors: dict[int, str] = {}
        with ThreadPoolExecutor(max_workers=args.concurrency) as pool:
            futures = {
                pool.submit(
                    run_one,
                    index,
                    run_dir,
                    router_script,
                    env,
                    args.timeout,
                ): index
                for index in pending
            }
            for future in as_completed(futures):
                result = future.result()
                index = int(result["index"])
                attempts[str(index)] = max(
                    attempts.get(str(index), 0), int(result["attempt"])
                )
                status["attempts"] = attempts
                status["last_index"] = index
                status["updated_at"] = utc_now()
                if result["ok"] and result["record"] is not None:
                    record = result["record"]
                    completed_records[index] = record
                    status["completed"] = len(completed_records)
                    status["remaining"] = len(indices) - len(completed_records)
                    status["total_cost_usd"] = round(
                        sum(
                            record_cost(item)
                            for item in completed_records.values()
                        ),
                        6,
                    )
                    status["last_error"] = ""
                    log_progress(
                        "item_done "
                        f"index={index} attempt={result['attempt']} "
                        f"elapsed={result['elapsed_seconds']}s "
                        f"completed={status['completed']}/{status['total']} "
                        f"old_any={bool(record.get('old_any_correct'))} "
                        f"old_judge={bool(record.get('old_judge_correct'))} "
                        f"clean_any={bool(record.get('cleaned_any_correct'))} "
                        f"clean_judge={bool(record.get('cleaned_judge_correct'))} "
                        f"cost={record_cost(record):.4f}"
                    )
                else:
                    failed_this_pass.append(index)
                    failure_errors[index] = str(result["error"])
                    status["last_error"] = f"{index}: {result['error']}"
                    log_progress(
                        "item_failed "
                        f"index={index} attempt={result['attempt']} "
                        f"elapsed={result['elapsed_seconds']}s "
                        f"error={result['error']}"
                    )
                atomic_write_json(status_path, status)
                if len(completed_records) - last_combined_rebuild >= 10:
                    rebuild_combined(run_dir, indices)
                    last_combined_rebuild = len(completed_records)

        pending = []
        for index in failed_this_pass:
            if attempts.get(str(index), 0) >= args.max_attempts:
                permanent_failures[str(index)] = failure_errors.get(
                    index, "failed"
                )
            else:
                pending.append(index)
        status["permanent_failures"] = permanent_failures
        status["updated_at"] = utc_now()
        atomic_write_json(status_path, status)
        if pending and pass_number < args.max_attempts:
            log_progress(
                f"pass_end failed={len(failed_this_pass)} "
                f"retry_wait={args.retry_wait}s"
            )
            time.sleep(args.retry_wait)

    rebuild_combined(run_dir, indices)
    status["completed"] = len(completed_records)
    status["remaining"] = len(indices) - len(completed_records)
    status["permanent_failures"] = permanent_failures
    status["finished_at"] = utc_now()
    status["updated_at"] = status["finished_at"]
    status["state"] = (
        "completed" if not permanent_failures and len(completed_records) == len(indices)
        else "completed_with_errors"
    )
    atomic_write_json(status_path, status)
    log_progress(
        f"driver_finished state={status['state']} "
        f"completed={status['completed']}/{status['total']} "
        f"permanent_failures={len(permanent_failures)} "
        f"cost={status['total_cost_usd']:.4f}"
    )

    summarizer = Path(args.summarizer)
    if summarizer.exists():
        subprocess.run(
            [
                sys.executable,
                str(summarizer),
                "--run-dir",
                str(run_dir),
            ],
            check=False,
        )


if __name__ == "__main__":
    main()
