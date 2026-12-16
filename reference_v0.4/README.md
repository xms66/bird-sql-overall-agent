# reference_v0.4: Schema Router + Answer Contract Pipeline

中文版（优化对比与 265 题验证结果）：[README.zh-CN.md](README.zh-CN.md)

This directory contains the frozen `v0.4-contract` research pipeline used for
the remaining baseline-wrong Dev questions.

It is a batch research implementation, separate from the production
`keen_overall` multi-turn agent:

- `schema_router_v2_experiment.py`: shared M-Schema parser, SQLite executor,
  result comparison, and Opus API client.
- `schema_router_v3_opus_only.py`: bounded Expanded Schema, bridge closure,
  ambiguity ranking, forced field hypotheses, and SQL extraction.
- `schema_router_v4_contracts_opus_only.py`: Answer Contract inference,
  literal/domain hypotheses, deterministic NULL variants, contract repair,
  result-cluster deduplication, and Opus judging.
- `batch_run_v4_remaining265.py`: resumable batch driver with atomic item
  files, retry passes, status/progress logs, and cost tracking.
- `prepare_v4_remaining265.py`: derives the 265 remaining baseline-error
  indices.
- `summarize_v4_remaining265.py`: produces the aggregate metrics and per-question
  summary.

## Required external data

The repository does not include BIRD databases or gold files. See
[data/README.md](data/README.md) for the expected files and layouts.

The default locations are relative to this directory:

```text
reference_v0.4/data/dev.json
reference_v0.4/data/dev_20251106.json
reference_v0.4/data/mschema/<db_id>.txt
reference_v0.4/data/databases/<db_id>/<db_id>.sqlite
reference_v0.4/data/baseline_per_question.jsonl
```

They can also be supplied through `BIRD_*` environment variables or the CLI
arguments listed by `--help`.

## Run one or several questions

```bash
export OPENROUTER_API_KEY="your-key"
python reference_v0.4/schema_router_v4_contracts_opus_only.py \
  --indices 81,130,259 \
  --output runs/v4_smoke.jsonl
```

The command uses Opus 5.5 with `temperature=0` and never passes gold SQL to
the Router, SQL generator, repair step, or judge.

## Run the resumable 265-question batch

```bash
python reference_v0.4/prepare_v4_remaining265.py \
  --per-question reference_v0.4/data/baseline_per_question.jsonl \
  --run-dir runs/v4_remaining265

python reference_v0.4/batch_run_v4_remaining265.py \
  --run-dir runs/v4_remaining265 \
  --concurrency 2 \
  --max-attempts 3
```

The batch driver writes:

- `runs/v4_remaining265/items/<index>.jsonl`: validated per-question results.
- `runs/v4_remaining265/status.json`: current progress, cost, attempts, and
  permanent failures.
- `runs/v4_remaining265/progress.log` and `driver.log`: operational logs.
- `runs/v4_remaining265/results.jsonl`: rebuilt combined result file.
- `runs/v4_remaining265/summary.json` and `report.md`: final summary.

Re-running the same command skips completed items and resumes from the first
unfinished question.

## Output interpretation

Each question record includes:

- Router output and selected/expanded Schema.
- Answer Contract and forced hypotheses.
- All SQL candidates with execution results and contract diagnostics.
- Result-cluster count and unique result signatures.
- Original Dev gold and cleaned Dev1106 gold scores.
- Judge verdict and selected candidate.
- Token/cost usage for Router, candidates, and Judge.

Gold files are read only after inference and judging, for offline scoring.
