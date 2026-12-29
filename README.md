# BIRD-SQL Overall Agent

中文版：[README.zh-CN.md](README.zh-CN.md)

Text-to-SQL agent workspace for the **BIRD-SQL Overall** leaderboard, using a
closed-source LLM API (`anthropic/claude-opus-5.5` through OpenRouter and
`deepseek-flash` through the DeepSeek Anthropic-compatible endpoint).

This repository contains the following related versions:

| Component | Version | Status | Purpose |
|---|---|---|---|
| `keen_overall/` | `v4.1` | Production / submission baseline | Multi-turn tool-using agent that solves a question and returns a verified SQL statement |
| `keen_overall_v2_1/` | `v2.1` | Optimized multi-turn agent | Structured planning, Answer Contract, bounded plan retry, and deterministic pre-final verification inside the original tool loop; **400/500 (80.00%)** on Mini-Dev 500 with DeepSeek Flash |
| `keen_overall_v2_2/` | `v2.2` | Latest experimental agent | Risk-gated semantic contracts, missing-value profiles, zero-cluster sentinel evidence, and optional contrastive second-pass research; **417/500 (83.40%)** on Mini-Dev 500 |
| `keen_overall_v2_3/` | `v2.3` | Verifiable reranker | Freezes v2.2 answers, generates contrastive candidates, and selects only by deterministic contract/database features without a free-form LLM judge; **419/500 (83.80%)** |
| `keen_overall_v2_4/` | `v2.4` | Structured semantic reranker | Adds quantifier and temporal/unit candidate templates plus differential semantic features; **423/500 (84.60%)** |
| `keen_overall_v2_5/` | `v2.5` | Multi-agent semantic solver | Semantic Spec Agent + probe execution + Spec SQL Agent + deterministic gate; true 500/500 two-stage completion, **424/500 (84.80%)** |
| `keen_overall_v2_6/` | `v2.6` | Audited deterministic selector | Re-selects Spec SQL candidates by corrected answer contracts, SQL deltas and execution shape; **435/500 (87.00%)** fresh full run; frozen v2.5 replay was 450/500 and diagnoses candidate-shape overfitting |
| `keen_overall_v2_7/` | `v2.7` | Contract-repaired deterministic selector | **450/500 (90.00%)** on Mini-Dev SQLite fresh candidates; **961/1534 (62.65%)** on canonical public BIRD dev1534; large distribution gap remains |
| `reference_v0.4/` | `v0.4-contract` | Frozen research reference | Schema Router, answer contracts, forced hypotheses, execution diagnostics, result clustering, and Opus judging |

`reference_v0.4` is not yet merged into the production `keen_overall` agent.
It is the current reference implementation used to evaluate and prioritize
the next production improvements.

## Current status

### Production agent (`keen_overall v4.1`)

- Model: `anthropic/claude-opus-5.5` via OpenRouter
- Tools: read-only `sqlite_query`, `sqlite_peek`, `bm25_search_sqlite`
- Checkpoint A (3 BIRD-train demonstrations): **83.51 Dev EX**
- Checkpoint B (no demonstration examples): **81.94 Dev EX**
- Every accepted SQL is executed before submission.
- The checkpoint is selected with `--checkpoint A` or `--checkpoint B`.

### v2.1 agent (`keen_overall_v2_1`)

- Dataset: BIRD Mini-Dev 1024 SQLite, full 500 questions
- Model: `deepseek-flash` via DeepSeek Anthropic-compatible endpoint
- **Strict EX: 400/500 (80.00%)**, a paired net gain of **18** over v2
  (41 recovered, 23 regressed, 359 both correct, 77 both wrong).
- Keeps the original single multi-turn tool loop, adds a larger-budget retry
  for truncated planner JSON, and runs deterministic checks before a proposed
  `final_answer`; failed checks return database evidence to the same trajectory.
- Available plans increased from 432/500 to 498/500. API calls fell from 2,818
  to 2,499 and estimated cost fell by about 18.6% after disabling the legacy
  post-hoc LLM audit by default.
- The in-loop verifier triggered on 4 questions (6 retries), with 0 recoveries
  and 0 regressions among triggered questions; an ablation is still required.
- See [keen_overall_v2_1/CURRENT_SCORE.md](keen_overall_v2_1/CURRENT_SCORE.md)
  and [keen_overall_v2_1/OPTIMIZATION_LOG.md](keen_overall_v2_1/OPTIMIZATION_LOG.md).

### v2.2 experimental agent (`keen_overall_v2_2`)

- **Strict EX: 417/500 (83.40%)**, +17 over v2.1 in a paired run
  (47 recovered, 30 regressed, 370 both correct, 53 both wrong).
- Adds explicit entity/COUNT grain, content and identifier existence semantics,
  per-entity zero defaults, missing-value profiles, and cross-column zero-cluster
  evidence. P3 contrastive second pass is retained but disabled by default after
  negative selection results.
- Large gains on `superhero` (+15), `financial` (+6), and `student_club` (+4);
  net gain is statistically uncertain (McNemar p≈0.068) and the 90% target was
  not reached.
- See [keen_overall_v2_2/CURRENT_SCORE.md](keen_overall_v2_2/CURRENT_SCORE.md)
  and [keen_overall_v2_2/OPTIMIZATION_LOG.md](keen_overall_v2_2/OPTIMIZATION_LOG.md).

### v2.3 verifiable reranker (`keen_overall_v2_3`)

- Freezes the v2.2 final SQL and generates three contrastive candidates with
  the same DeepSeek model. There is no free-form judge.
- Candidates replace v2.2 only when objective execution/contract/profile
  features give a strictly higher score with no new hard violation.
- **Strict EX: 419/500 (83.80%)**, +2 over v2.2 (5 recovered, 3 regressed,
  414 both correct, 78 both wrong). It changed 17 rows, of which 7 became
  correct.
- A 30-question v2.2-wrong sample recovered 4; a 30-question v2.2-correct
  control changed 0 rows. Incremental cost was about ¥16.25–32.49.
- Kestrel-SQL's system implementation is closed source; only reports,
  predictions and replay scripts are public. v2.3 borrows the general ideas of
  database profiling, contrastive candidate synthesis and deterministic
  verification, not its code.

### v2.4 structured semantic reranker (`keen_overall_v2_4`)

- Freezes v2.3 answers, generates five contrastive candidate types, and
  selects with deterministic differential features; no free-form judge.
- Adds quantifier (`only/all/no other/not`, ties, per-entity zero) and
  temporal/unit (`as-of`, local time, percent/fraction, stored total, output
  type) candidate templates plus counted-noun and semantic-delta features.
- **Strict EX: 423/500 (84.60%)**, +4 over v2.3 (10 recovered, 6 regressed,
  413 both correct, 71 both wrong). It changed 55 rows, of which 41 remained or
  became correct.
- A 30-question v2.3-wrong sample recovered 7; a 30-question v2.3-correct
  control remained 30/30 correct. Incremental cost was ¥19.19–38.38.
- The 90% target remains unmet by 27 questions.

### v2.5 multi-agent semantic solver (`keen_overall_v2_5`)

- Freezes v2.4, uses a Semantic Spec Agent that never sees candidate SQL,
  executes its read-only probes, then a Spec SQL Agent solves from the
  specification and observations. The final replacement decision remains
  deterministic; there is no free-form judge.
- **Strict EX: 424/500 (84.80%)** after all 500 questions completed both
  Agent stages, +1 over v2.4 (422 both correct, 2 recovered, 1 regressed,
  75 both wrong). Fourteen rows were replaced, of which 11 were correct.
- On 50 v2.4-wrong questions, the Spec SQL Agent's new SQL was independently
  correct on 18/48 parsed cases; strict gating recovered 4. A 30-question
  v2.4-correct control had no replacements and remained 30/30 correct.
- The initial batch completed 497 cases; compact-spec fallback retried the
  remaining 3 (Q20, Q148 and Q267), all succeeded, and the final deduplicated
  run has 500/500 `status=ok`.
  Cumulative calls were 1,018 and estimated cost ¥14.48–28.97.

### v2.6 audited deterministic selector (`keen_overall_v2_6`)

- Audits the authentic v2.5 candidate pool: v2.4 base correct on 423, the
  independent Spec SQL correct on 413, and their oracle union correct on 452.
- Fixes high-impact selection errors: multi-row/tie cardinality contracts,
  extra output columns, strict inequalities, evidence enum domains, distinct
  entity counting, same-record predicates, zero-preserving joins and exact
  numeric/time types. No free-form judge and no gold at selection time.
- The frozen v2.5 candidate replay reaches **450/500 (90.00%)**, but an
  independent fresh full run reaches **435/500 (87.00%)**: 500/500 completed,
  423 base-correct, 405 new-SQL-correct, 451 candidate-union-correct, and
  final 435 after 21 recoveries and 9 regressions (+12 over v2.4, +11 over
  v2.5).
- The 15-question gap between frozen replay and fresh generation is caused
  mainly by selector sensitivity to SQL surface form, not coverage: the
  candidate union changes by only one question. Of 27 frozen replays gains,
  22 come from single-case rules; removing them gives 428/500 (85.60%). The
  fresh **87.00%** is the reported score and the 90.00% replay is diagnostic.

### v2.7 systematic contract repair (`keen_overall_v2_7`)

- Keeps the same two DeepSeek stages and API budget. No free judge and no
  question-ID rules.
- Fixes general selection defects: explicit multi-row output precedence,
  native TEXT/numeric output types, zero-preserving LEFT JOIN aggregates,
  same-record predicates independent of JOIN direction, requested-only
  rounding, evidence-domain complements, standard LEFT JOIN anti-joins, and
  brittle column-name substring rewards.
- On the fresh v2.7 candidate pool, the final selector scores
  **450/500 (90.00%)**, +15 over fresh v2.6 and +27 over v2.4, with zero
  regressions relative to the initial v2.7 selection.
- The initial fresh v2.7 run completed 500/500 but scored 442; candidate
  union reached 456. Final deterministic selection replayed the same fresh
  candidates with no additional API calls (1,023 calls, ¥14.65–29.31).
- Same-model self-consistency and three-judge ensembles were tested and
  rejected because they caused 4–11 regressions on a 65-question correct
  control. Mini-Dev remains development data; hidden-test generalization is
  not guaranteed.
- Canonical public dev1534 end-to-end evaluation: **961/1534 (62.65%)**;
  base 958, new SQL 966, union 1027. This large drop from Mini-Dev shows the
  90% score does not transfer to the full dev distribution. Public-dev
  pretraining exposure cannot be ruled out; audit and results are under
  `keen_overall_v2_7/experiments/dev1534_full/`.
- Structural execution-repair pilot on a fixed sample of 100 dev1534
  v2.7-wrong questions recovered **22/100** after 84 successful repairs
  (26.2% among completed cases); 16 were unfinished because of API balance
  and concurrency limits. Correct-question controls and gating are still
  required before production use.

### Reference optimization pipeline (`v0.4-contract`)

Evaluated on the remaining **265 baseline-wrong Dev questions** (275 baseline
errors minus the 10-question development set):

| Metric | Original Dev gold | Cleaned Dev1106 gold |
|---|---:|---:|
| Evaluated questions | 265 | 226 available |
| Any candidate correct | 80/265 (30.19%) | 110/226 (48.67%) |
| Final judged answer correct | 43/265 (16.23%) | 76/226 (33.63%) |
| Cost | $54.54 total (~$0.206/question) | Same candidate pool |

The main finding is that candidate generation is no longer the primary
bottleneck: the current judge selected only 43 of 80 recoverable original-Dev
answers and 76 of 110 recoverable cleaned-Dev answers. Selector improvement is
the top priority in the next iteration.

See [docs/VERSION_STATUS.md](docs/VERSION_STATUS.md) for full metrics and
known limitations.

## Architecture

See [docs/ARCHITECTURE.md](docs/ARCHITECTURE.md) for the detailed description
and the three diagram files in [docs/diagrams](docs/diagrams).

![End-to-end architecture](docs/diagrams/01_end_to_end_architecture.png)

The production agent is a multi-turn, verification-first tool loop. The v0.4
reference adds an explicit contract-and-hypothesis layer:

```text
Question + Evidence + Full M-Schema
  -> Schema Router + bounded Expanded Schema
  -> Answer Contract + semantic/bridge/literal/domain hypotheses
  -> Opus multi-route SQL generation
  -> read-only execution + contract diagnostics
  -> deterministic NULL variant / gated contract repair
  -> result-cluster deduplication
  -> Opus judge -> final SQL
```

Gold SQL is never provided to inference, repair, or judging; it is used only
for offline scoring.

## Repository layout

```text
keen_overall/                 Production BIRD Overall agent (v4.1)
  run.py                      preflight / prep / run / export
  agent.py                    multi-turn Opus agent and final SQL selection
  vendor/                     Prompt builder, SQLite tools, M-Schema generator
  data/train_examples.jsonl   BIRD-train examples used by Checkpoint A

keen_overall_v2_1/            Optimized multi-turn agent (v2.1)
  run.py                      same CLI, plus v2.1 plan/retry/in-loop checks
  agent.py                    multi-turn agent + DeepSeek direct adapter
  v2_contract.py              Answer Contract, plan, and deterministic probes
  taxonomy.py                 post-hoc failure classification
  CURRENT_SCORE.md            Mini-Dev 500 score: 400/500 (80.00%)
  OPTIMIZATION_LOG.md         Methods, validation, and keep/ablation decisions
  experiments/                50-question development and 500-question results

reference_v0.4/               Frozen Schema Router / contract reference pipeline
  schema_router_v2_experiment.py
  schema_router_v3_opus_only.py
  schema_router_v4_contracts_opus_only.py
  batch_run_v4_remaining265.py
  prepare_v4_remaining265.py
  summarize_v4_remaining265.py

docs/
  ARCHITECTURE.md
  VERSION_STATUS.md
  EXPERIMENTS.md
  diagrams/

.env.example
.gitignore
requirements.txt
```

## Quick start: production agent

Requirements: Python 3.11, read-only BIRD SQLite databases, and an OpenRouter
API key.

```bash
python3.11 -m venv .venv
. .venv/bin/activate
pip install -r requirements.txt
export OPENROUTER_API_KEY="your-key"

python keen_overall/run.py preflight
python keen_overall/run.py prep \
  --db-root /path/to/test_databases \
  --out work/mschema

python keen_overall/run.py run \
  --checkpoint B \
  --questions /path/to/test.json \
  --db-root /path/to/test_databases \
  --schema-dir work/mschema \
  --out work/run_B

python keen_overall/run.py export \
  --questions /path/to/test.json \
  --out work/run_B \
  --name test
```

More command details are in [keen_overall/README.md](keen_overall/README.md).

## Quick start: v2.1 agent

The v2.1 agent keeps the original tool protocol and adds planning, Answer
Contract, planner retry, and deterministic pre-final verification. See
[keen_overall_v2_1/README.md](keen_overall_v2_1/README.md) for the full flow and
ablation flags.

```bash
export DEEPSEEK_API_KEY="your-key"
python -I keen_overall_v2_1/run.py run \
  --api-format deepseek_anthropic \
  --model deepseek-flash \
  --checkpoint B \
  --questions /path/to/mini_dev.json \
  --db-root /path/to/dev_databases \
  --schema-dir /path/to/mschema \
  --out work/run_v2_1
```

## Quick start: v0.4 reference pipeline

The reference pipeline expects external BIRD Dev files, M-Schema files, and
SQLite databases; these are intentionally not committed to this repository.
Place them under `reference_v0.4/data/` or pass the path arguments directly.

```bash
export OPENROUTER_API_KEY="your-key"
export BIRD_DEV_PATH=/path/to/dev.json
export BIRD_CLEANED_DEV_PATH=/path/to/dev_20251106.json
export BIRD_MSCHEMA_ROOT=/path/to/mschema
export BIRD_DB_ROOT=/path/to/databases

python reference_v0.4/schema_router_v4_contracts_opus_only.py \
  --indices 81,130,259 \
  --output runs/v4_smoke.jsonl
```

For the resumable batch runner:

```bash
python reference_v0.4/prepare_v4_remaining265.py \
  --per-question /path/to/baseline_per_question.jsonl \
  --dev "$BIRD_DEV_PATH" \
  --cleaned "$BIRD_CLEANED_DEV_PATH" \
  --run-dir runs/v4_remaining265

python reference_v0.4/batch_run_v4_remaining265.py \
  --run-dir runs/v4_remaining265
```

## Data and security

- No API keys, private keys, or `.env` files are tracked.
- No BIRD test databases or private query results are included.
- `keen_overall/data/train_examples.jsonl` and
  `keen_overall_v2_1/data/train_examples.jsonl` contain BIRD-train question/SQL
  examples required by Checkpoint A.
- BIRD Dev/Test databases and `dev.json` must be supplied externally.
- Inference and repair never receive gold SQL. Gold is only used in offline
  evaluation.

## Roadmap

The immediate engineering focus is:

1. Ablate v2.1 planner retry against the in-loop verifier to isolate the source
   of the +18 net gain and reduce generation variance.
2. Improve the dominant remaining failures in aggregation/grain and output
   contracts without expanding the high-recall post-hoc auditor.
3. Selector and judge improvements for the separate v0.4 research pipeline.

See [docs/VERSION_STATUS.md](docs/VERSION_STATUS.md) and
[docs/EXPERIMENTS.md](docs/EXPERIMENTS.md).
