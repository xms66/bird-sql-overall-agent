# keen_overall: BIRD-SQL test submission

**Evaluation type: 3, Evaluation via API Call (closed-source LLM).** No GPU and no model weights are needed.

One closed-source LLM, Claude Opus 5.5 (`anthropic/claude-opus-5.5`, called through the OpenRouter API),
answers each question as an agent. Before it gives its final SQL, it runs read-only queries on the local
SQLite database to look at the data and to check its own query. The only outbound network traffic is HTTPS
to `openrouter.ai`.

## Two checkpoints

| | Checkpoint A | Checkpoint B |
|---|---|---|
| Difference | 3 solved examples from the BIRD training set are added to each question, to show BIRD's output conventions | none (the agent alone) |
| Dev EX, 1534 questions (reference runs) | 83.51 | 81.94 |
| Dev prompt tokens per question | 39,100 (measured) | about 38,000 (estimated, see below) |

Everything else is the same: model, OpenRouter providers (`anthropic`, `google-vertex`, no fallback), prompt,
tools and limits. The checkpoint is chosen with `--checkpoint A` or `--checkpoint B`; `run` refuses to start
without it.

Checkpoint A's dev predictions were produced by this zip, installed fresh, with the dev questions in the test
format (`SQL` empty). Checkpoint B's dev predictions come from our earlier run of the same configuration,
made before the code was packaged; the only change since then is the SQLite VM-step limit of the tools,
raised from 15 million to 500 million steps. In checkpoint A's dev run, this mattered for 1 of the 1534
questions (its final query needs more than 15 million steps).

## Requirements

- **Python 3.11** (tested with 3.11.17). Install with:
  `python3.11 -m venv venv && venv/bin/pip install -r keen_overall/requirements.txt`
  (three packages, versions pinned: `openai`, `sqlglot`, `tiktoken`).
- **CPU only.** 8 or more cores; **16 GB RAM recommended** (schema preparation peaked at 6.8 GB on the
  largest BIRD training database). Disk: a few MB per database for the schema summaries and results.
- **Network:** HTTPS to `openrouter.ai` only.
- **Key:** your OpenRouter API key, passed in the environment variable `OPENROUTER_API_KEY`. The code
  never writes it anywhere.
- **Inputs:** `test_databases/<db_id>/<db_id>.sqlite` (the CSV files in `database_description/` are read
  when present; the code also runs without them) and `test.json`.
- **`column_meaning.json` is not needed.** `test_tables.json` is not needed either. The `evidence` field
  is used. The `SQL` field of `test.json` is never read.

## Commands

Run from the directory that contains `keen_overall/` (the directory the zip was extracted into).

```bash
export OPENROUTER_API_KEY=...            # your OpenRouter API key
PY=venv/bin/python
DB=/path/to/test_databases
Q=/path/to/test.json

# 1. Check the key, the credit, the model, and one live request (cost < $0.001)
$PY keen_overall/run.py preflight

# 2. Schema summaries for every database: offline, no API calls; done once, used by both checkpoints
$PY keen_overall/run.py prep --db-root $DB --out work/mschema

# 3. Checkpoint A
$PY keen_overall/run.py run --checkpoint A --questions $Q --db-root $DB --schema-dir work/mschema --out work/run_A
$PY keen_overall/run.py export --questions $Q --out work/run_A --name test

# 4. Checkpoint B
$PY keen_overall/run.py run --checkpoint B --questions $Q --db-root $DB --schema-dir work/mschema --out work/run_B
$PY keen_overall/run.py export --questions $Q --out work/run_B --name test
```

The predictions are `work/run_A/predict_test.json` and `work/run_B/predict_test.json`, in the BIRD format
`{"0": "SQL\t----- bird -----\tdb_id", ...}`, with one entry per question in the order of `test.json`.

The two checkpoints are independent: they can run one after the other or at the same time. Each one sends
8 requests in parallel by default (`--workers`).

## If a run stops

Every finished question is appended to `work/run_X/results.jsonl` at once. Rerun the same `run` command with
`--resume` added: finished questions are skipped and the run continues from the first unfinished one.
`--resume` with settings different from the original run is refused, so one output directory never mixes
the two checkpoints.

A run stops by itself (exit code 2, with the reason in the last log line) only on:

- an authentication, credit or region error (HTTP 401, 402 or 403);
- 5 consecutive API failures;
- most of the recent answers refused by the provider.

Any other failure affects only its own question, which still gets an executable SQL. The fallback order is:
the agent's verified final SQL; its final SQL if it executes; its last query that ran without error;
`SELECT 1`.

Keep `results.jsonl` out of version control or public sharing: it can contain query outputs from private
datasets. The console output and `work/run_X/summary.json` are sufficient for operational diagnostics.

## Time, tokens and cost (measured on the dev set)

- **prep:** about 1 minute for the 11 dev databases (peak memory 1.3 GB). Each database has a 2-hour limit
  (`--timeout-s`); a database that exceeds it gets a basic schema (tables, columns, types, keys, no
  statistics) and the run continues.
- **run:** about 25 minutes of wall clock for the 1534 dev questions with 8 workers (median 6.9 s per
  question, slowest 37 s), about 2 LLM calls per question.
- **Prompt tokens on dev (1534 questions):**
  - checkpoint A: 59,975,000, measured (72% of them are cache reads, which cost 1/20 of normal input);
    cost $112;
  - checkpoint B: about 58.3 million, cost about $105 (estimated: checkpoint A's measured total, times the
    B/A ratio measured on the same 300 dev questions).
- **Expected for the test set (1789 questions):** checkpoint A about 70 million prompt tokens and about $131;
  checkpoint B about 68 million and about $122.
- **Abnormal outputs on dev (checkpoint A):** every question got the agent's verified final SQL; none needed
  a fallback or the `SELECT 1` placeholder. Under the official evaluation, 2 of the 1534 predictions (0.13%)
  were abnormal: 1 timed out and 1 returned an empty result.

## What is sent to the LLM

For each question: the system prompt and two fixed tool demonstrations (`vendor/v4.1/`); a schema summary of
the question's database (tables, columns, types, keys, value statistics, a few sample values, and the column
descriptions from `database_description/` when present); the evidence and the question; for checkpoint A,
3 examples from the BIRD training set. During the episode the agent also receives the results of its own
queries.

The databases are opened read-only (`mode=ro&immutable=1`, `PRAGMA query_only`, and an authorizer that
allows reads only). One query returns at most 200 rows and 4,000 characters, and stops after 30 seconds.
No database file is uploaded or copied.

## Files

| Path | What it is |
|---|---|
| `run.py` | command line: `preflight`, `prep`, `run`, `export`; the two checkpoints (`CHECKPOINTS`) |
| `agent.py` | the agent: prompt, LLM request, turn handling, multi-turn loop, choice of the final SQL, example retrieval |
| `data/train_examples.jsonl` | 6567 question/SQL pairs from the BIRD training set, used by checkpoint A only |
| `vendor/` | vendored copies of supporting modules: prompt builder, read-only SQLite tools, turn parser, prompt files (`v4.1/` is used; `v4/` must exist for the prompt builder to import), schema generator, tokenizer file |
| `VENDOR_MANIFEST.json` | the source and sha256 of every vendored file |
| `requirements.txt` | pinned Python packages |

Notes:

- `agent.py` adapts the vendored files at import time: it pins the prompt directory and the tokenizer path,
  and raises the SQLite VM-step limit of the tools to 500 million (the 30-second limit still applies).
  The default paths written inside `vendor/generate_mschema.py` (`SOURCE_CONFIGS`) are not used: `run.py`
  passes the database directory explicitly.
- The tokenizer file used to measure prompt length (tiktoken `cl100k_base`) ships in
  `vendor/tiktoken_cache/`. Downloads are disabled, so nothing is fetched at run time.
- The package contains no data from the dev or test sets.
- Temperature 0 is sent, but OpenRouter does not apply it to this model, so reruns are not bit-identical.
  Two runs of the same configuration disagree on a few percent of the questions, with nearly the same EX.
