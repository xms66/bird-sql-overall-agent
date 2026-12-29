# BIRD-SQL Overall Agent（中文版）

本项目是参加 **BIRD-SQL Overall** 榜单的 Text-to-SQL Agent 工作区，模型固定为
Claude Opus 5.5（v4.1/v0.4）或 DeepSeek Flash（v2.1，Anthropic 兼容直连接口）。

仓库包含以下版本：

| 组件 | 版本 | 状态 | 作用 |
|---|---|---|---|
| `keen_overall/` | `v4.1` | 正式提交基线 | 多轮工具调用 Agent，直接跑题并导出 SQL 预测 |
| `keen_overall_v2_1/` | `v2.1` | 优化多轮 Agent | 结构化规划与 Answer Contract、规划截断重试、提交前确定性检查与原轨迹反馈；DeepSeek Flash 在 Mini-Dev 500 题上达到 **400/500（80.00%）** |
| `keen_overall_v2_2/` | `v2.2` | 最新实验版 Agent | 风险门控语义合同、缺失值画像、零值共现簇证据和可选对比二解研究；Mini-Dev 500 实测 **417/500（83.40%）** |
| `keen_overall_v2_3/` | `v2.3` | 可验证重排器 | 冻结v2.2首解，生成对比候选，仅按确定性合同/数据库特征改选，不使用自由LLM Judge；Mini-Dev 500 **419/500（83.80%）** |
| `keen_overall_v2_4/` | `v2.4` | 结构化语义重排器 | 新增量词与时间/单位候选模板及差分语义特征；Mini-Dev 500 **423/500（84.60%）** |
| `keen_overall_v2_5/` | `v2.5` | 多Agent语义求解版 | Semantic Spec Agent + 探针 + Spec SQL Agent + 确定性门控；真实500/500完成两阶段，**424/500（84.80%）** |
| `keen_overall_v2_6/` | `v2.6` | 可审计确定性选择器 | 修正答案合同、SQL差分与执行形状；独立新鲜全量 **435/500（87.00%）**，冻结v2.5候选重放450/500用于诊断过拟合 |
| `keen_overall_v2_7/` | `v2.7` | 合同修复确定性选择器 | MiniDev新鲜候选 **450/500（90.00%）**；canonical公开BIRD dev1534仅 **961/1534（62.65%）**，存在明显分布落差 |
| `reference_v0.4/` | `v0.4-contract` | 已固化的研究参考版 | Schema Router、Answer Contract、强制语义分叉、诊断修复与 Judge |

`reference_v0.4` 尚未合并进正式提交版 `keen_overall`，目前作为验证和筛选优化模块的参考实现。

## 当前版本情况

### 正式跑题版：`keen_overall v4.1`

- 模型：`anthropic/claude-opus-5.5`
- 工具：只读 `sqlite_query`、`sqlite_peek`、`bm25_search_sqlite`
- 最终 SQL 必须实际执行验证
- Checkpoint A（带 3 个 BIRD 训练示例）：Dev EX **83.51**
- Checkpoint B（无额外示例）：Dev EX **81.94**

### 优化多轮 Agent：`keen_overall_v2_1`

- 数据：BIRD Mini-Dev 1024 SQLite 完整 500 题
- 模型：DeepSeek Flash（`deepseek-flash`，Anthropic Messages 直连）
- **strict EX：400/500（80.00%）**，相对 v2 配对净增 **18** 题：回补 41、回退 23、共同正确 359、共同错误 77
- 结构：原版单条多轮工具循环 + 结构化预规划 + Answer Contract + 规划截断重试 + 提交前确定性验收
- 可用规划从 432/500 提升到 498/500；旧后置 LLM 审计默认关闭，API 调用从 2,818 降到 2,499，估算费用平均下降约 18.6%
- 提交前检查在 500 题中仅 4 题触发、6 次重试，触发题回补 0、回退 0；当前尚无独立增益证据，仍需做开关消融
- 详细成绩见 [keen_overall_v2_1/CURRENT_SCORE.md](keen_overall_v2_1/CURRENT_SCORE.md)，方法来源、验证和保留结论见 [keen_overall_v2_1/OPTIMIZATION_LOG.md](keen_overall_v2_1/OPTIMIZATION_LOG.md)

### 最新实验版：`keen_overall_v2_2`

- **strict EX：417/500（83.40%）**，相对 v2.1 配对净增17题：回补47、回退30、共同正确370、共同错误53
- 新增实体/COUNT粒度、内容与标识存在语义、每实体零值默认、缺失值画像和跨列零值共现簇证据
- P3三路对比二解与裁决保留为研究开关，因全量监控中自由裁决净伤害，**默认关闭**
- superhero +15、financial +6、student_club +4；净增统计上仍不确定（McNemar p≈0.068），未达到90分目标
- 详见 [keen_overall_v2_2/CURRENT_SCORE.md](keen_overall_v2_2/CURRENT_SCORE.md) 与 [keen_overall_v2_2/OPTIMIZATION_LOG.md](keen_overall_v2_2/OPTIMIZATION_LOG.md)

### 可验证选择版：`keen_overall_v2_3`

- 冻结v2.2最终SQL，同模型生成三路对比候选；彻底移除自由文本裁决器
- 只有执行/合同/数据库画像等确定性特征严格更高且无新增硬违规时，候选才能覆盖v2.2
- **strict EX：419/500（83.80%）**，相对v2.2回补5、回退3，净增2；改选17题，其中7题最终正确
- 30道v2.2错题小样本回补4/30；30道v2.2正确题对照0题改选；增量估算费用约¥16.25–32.49
- Kestrel-SQL系统实现闭源，公开的是报告、预测与复评脚本；v2.3借鉴其数据库画像、对比候选和确定性验证思路，而非源码

### 结构化语义重排版：`keen_overall_v2_4`

- 冻结v2.3结果，每风险题生成五类对比候选，按确定性差分语义特征重排，仍无自由Judge
- 新增量词模板（only/all/no other/not、并列、实体零值）及时间/单位模板（as-of、local time、百分比/比例、存储total、输出类型）
- **strict EX：423/500（84.60%）**，相对v2.3回补10、回退6、净增4；改选55题，最终41题正确
- 30道v2.3错题小样本回补7；30道正确题对照保持30/30；增量费用约¥19.19–38.38
- 尚未达到90分，仍差27题；下一步需系统化差分特征校准和覆盖补强

### 多Agent语义求解版：`keen_overall_v2_5`

- 语义规约Agent完全不看候选SQL，生成机器可检查规约与只读探针；Spec SQL Agent依据规约、探针结果和Schema重新求解；最后仍由确定性评分器决定是否覆盖v2.4
- **strict EX：424/500（84.80%）**，真实500/500完成两阶段；相对v2.4回补2、回退1、净增1；14次替换中11题最终正确
- 50道v2.4错题中，新SQL独立正确18/48，严格门控安全回补4；30道正确题对照零改选、30/30正确
- 主批次497题成功，Q20、Q148、Q267共3题规约解析失败；经紧凑规约兜底补跑后全部成功，最终500/500全部`status=ok`；累计1018次调用，估算费用¥14.48–28.97

### 可审计确定性选择器：`keen_overall_v2_6`

- 审计真实v2.5候选池：v2.4 base正确423、Spec SQL独立正确413、两路并集正确452，说明瓶颈已主要是“正确候选选不出来”。
- 修正多行/并列极值合同、额外输出列、严格不等号、Evidence枚举域、实体去重计数、同记录谓词、零值保留JOIN以及数值/时间类型；不使用自由LLM Judge，也不读取金标。
- 冻结v2.5候选重放为 **450/500（90.00%）**；独立重新生成500题的真实全量为 **435/500（87.00%）**，500/500完成，较v2.4净增12、较v2.5净增11。47次替换中回补21、回退9、17次两路都错；另有7道正确新SQL未被选中。
- 冻结重放到新鲜全量下降15题，但候选并集仅从452降到451，说明主要风险是选择规则对SQL表面形态过拟合。冻结池27个回补中22个来自单例规则；删除单例规则后仅428/500（85.6%）。因此对外报告以 **87.00%** 为准，90.00%仅作诊断。

### 合同修复确定性选择器：`keen_overall_v2_7`

- 保持与v2.6相同的两次DeepSeek调用预算，不使用自由Judge和题号规则。
- 系统修复多行输出合同优先级、TEXT/数值schema类型、零值LEFT JOIN聚合、同记录谓词连接方向、按需舍入、Evidence枚举允许集、标准反连接，并移除脆弱的列名子串计数奖励。
- 独立新鲜v2.7全量先得到442分，候选并集正确456；对同一批新鲜候选做最终确定性选择后达到 **450/500（90.00%）**，较v2.6新鲜435净增15、相对初版选择零回退。
- 新鲜全量成本1023次调用、估算¥14.65–29.31；最终选择零新增API。失败的同模型多数票/三裁判因对照误改被否决。Mini-Dev仍参与开发迭代，隐藏test泛化不能保证。
- 完整公开dev1534端到端实测：**961/1534（62.65%）**；base 958、新SQL966、并集1027。MiniDev 90%不能外推到完整dev。DeepSeek官方训练披露未声明排除公开BIRD，无法证明预训练未见过；核验与结果在`keen_overall_v2_7/experiments/dev1534_full/`。
- 结构优化新增“执行结果→诊断探针→SQL修复”Agent：固定抽取100道dev1534错题小测恢复22题（完成修复84题中26.2%，另16题因余额/并发限流未完成）；尚无正确题对照，暂不计入总分。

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

keen_overall_v2_1/            优化多轮 Agent（v2.1）
  run.py                      原版 CLI + v2.1 规划/重试/轨迹内检查控制
  agent.py                    多轮 Agent 与 DeepSeek 直连适配
  v2_contract.py              Answer Contract、规划与确定性探针
  taxonomy.py                 评测阶段的错误分层
  CURRENT_SCORE.md            Mini-Dev 500：400/500（80.00%）
  OPTIMIZATION_LOG.md         优化方法、验证结果与保留/消融结论
  experiments/                50 题开发实验与 500 题结果摘要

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

## 快速开始：v2.1 Agent

v2.1 保持原版单条多轮工具闭环，增加结构化计划、Answer Contract、规划失败重试和提交前确定性检查。完整流程与消融参数见 [keen_overall_v2_1/README.md](keen_overall_v2_1/README.md)。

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
- `keen_overall/data/train_examples.jsonl` 与 `keen_overall_v2_1/data/train_examples.jsonl` 仅包含 Checkpoint A 所需的 BIRD 训练示例。
- BIRD Dev/Test 数据库和 `dev.json` 需要从外部提供。
- 推理、修复和 Judge 不读取 gold；gold 仅用于离线评分。

## 相关文档

- [reference_v0.4 优化对比与 265 题验证结果](reference_v0.4/README.zh-CN.md)
- [系统架构](docs/ARCHITECTURE.md)
- [当前版本状态](docs/VERSION_STATUS.md)
- [实验摘要](docs/EXPERIMENTS.md)
- [端到端架构图](docs/diagrams/01_end_to_end_architecture.png)
