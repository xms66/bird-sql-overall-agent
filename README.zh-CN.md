# BIRD-SQL Overall Agent（中文版）

本项目是参加 **BIRD-SQL Overall** 榜单的 Text-to-SQL Agent 工作区，模型固定为
Claude Opus 5.5（通过 OpenRouter 调用，Agent + 闭源模型 API 模式）。

仓库包含两个版本：

| 组件 | 版本 | 状态 | 作用 |
|---|---|---|---|
| `keen_overall/` | `v4.1` | 正式提交基线 | 多轮工具调用 Agent，直接跑题并导出 SQL 预测 |
| `reference_v0.4/` | `v0.4-contract` | 已固化的研究参考版 | Schema Router、Answer Contract、强制语义分叉、诊断修复与 Judge |

`reference_v0.4` 尚未合并进正式提交版 `keen_overall`，目前作为验证和筛选优化模块的参考实现。

## 当前版本情况

### 正式跑题版：`keen_overall v4.1`

- 模型：`anthropic/claude-opus-5.5`
- 工具：只读 `sqlite_query`、`sqlite_peek`、`bm25_search_sqlite`
- 最终 SQL 必须实际执行验证
- Checkpoint A（带 3 个 BIRD 训练示例）：Dev EX **83.51**
- Checkpoint B（无额外示例）：Dev EX **81.94**

### 优化参考版：`reference_v0.4`

在 275 道基线错题中剔除 10 题开发集后，对剩余 **265 题**验证：

| 指标 | 原始 Dev gold | 清理版 Dev1106 |
|---|---:|---:|
| 有效题数 | 265 | 226（39 题无清理版 gold） |
| 任一候选正确 | 80/265（30.19%） | 110/226（48.67%） |
| 最终 Judge 正确 | 43/265（16.23%） | 76/226（33.63%） |

当前主要瓶颈是 **Judge 误杀**：原始 Dev 有 37 个正确候选、清理版有 34 个正确候选被丢弃。
详细对比见 [reference_v0.4/README.zh-CN.md](reference_v0.4/README.zh-CN.md)。

## 架构概览

详细说明见 [docs/ARCHITECTURE.md](docs/ARCHITECTURE.md)。

![端到端总体架构](docs/diagrams/01_end_to_end_architecture.png)

v0.4 的核心流程：

```text
Question + Evidence + Full M-Schema
  -> Schema Router + 有界 Expanded Schema
  -> Answer Contract + 语义/桥接/字面量/领域值假设
  -> Opus 多路 SQL 生成
  -> 只读执行 + 契约诊断
  -> 确定性 NULL 变体 / 受控 Opus 修复
  -> 结果簇去重
  -> Opus Judge -> Final SQL
```

推理、修复和 Judge 均不读取 gold SQL；gold 只用于离线评分。

## 目录结构

```text
keen_overall/                 正式跑题 Agent（v4.1）
  run.py                       preflight / prep / run / export
  agent.py                     多轮 Opus Agent 与最终 SQL 选择
  vendor/                      Prompt、SQLite 工具、M-Schema 生成器
  data/train_examples.jsonl    Checkpoint A 使用的 BIRD 训练示例

reference_v0.4/               v0.4 研究参考流水线
  schema_router_v2_experiment.py
  schema_router_v3_opus_only.py
  schema_router_v4_contracts_opus_only.py
  batch_run_v4_remaining265.py
  prepare_v4_remaining265.py
  summarize_v4_remaining265.py
  README.zh-CN.md             相对原版优化与 265 题验证结果

docs/
  ARCHITECTURE.md              系统架构
  VERSION_STATUS.md            当前版本状态
  EXPERIMENTS.md               实验摘要
  diagrams/                    架构图与 Mermaid 源文件
```

## 快速开始：正式跑题 Agent

环境要求：Python 3.11、只读 BIRD SQLite 数据库、OpenRouter API Key。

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

完整参数见 [keen_overall/README.md](keen_overall/README.md)。

## 快速开始：v0.4 参考流水线

v0.4 需要外部 BIRD Dev 文件、M-Schema 和 SQLite 数据库，不随仓库提交。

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

断点续跑批处理：

```bash
python reference_v0.4/prepare_v4_remaining265.py \
  --per-question /path/to/baseline_per_question.jsonl \
  --dev "$BIRD_DEV_PATH" \
  --cleaned "$BIRD_CLEANED_DEV_PATH" \
  --run-dir runs/v4_remaining265

python reference_v0.4/batch_run_v4_remaining265.py \
  --run-dir runs/v4_remaining265
```

## 数据与安全

- 不提交 API key、私钥、`.env` 或任何凭据。
- 不提交 BIRD Test 数据库和私有查询结果。
- `keen_overall/data/train_examples.jsonl` 仅包含 Checkpoint A 所需的 BIRD 训练示例。
- BIRD Dev/Test 数据库和 `dev.json` 需要从外部提供。
- 推理、修复和 Judge 不读取 gold；gold 仅用于离线评分。

## 相关文档

- [reference_v0.4 优化对比与 265 题验证结果](reference_v0.4/README.zh-CN.md)
- [系统架构](docs/ARCHITECTURE.md)
- [当前版本状态](docs/VERSION_STATUS.md)
- [实验摘要](docs/EXPERIMENTS.md)
- [端到端架构图](docs/diagrams/01_end_to_end_architecture.png)
