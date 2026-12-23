# 系统架构说明

当前仓库包含三个做题系统：

1. **正式提交 Agent**：`keen_overall v4.1`，多轮工具 Agent，负责真正跑题。
2. **优化多轮 Agent**：`keen_overall_v2_1`，在原版单条工具循环上增加预规划、Answer Contract、规划截断重试和提交前确定性检查。
3. **研究参考流水线**：`reference_v0.4`，用于验证 Schema Router、Answer Contract、强制假设、修复和 Judge，候选模块验证后再合并到正式 Agent。

## 1. 正式 Agent：keen_overall v4.1

```text
Question + Evidence + db_id
  -> 加载只读 SQLite 和预生成 M-Schema
  -> 构造 v4.1 system prompt + 2 个固定工具示例
  -> Opus 5.5 多轮工具循环
       - sqlite_query：只读执行 SQL
       - sqlite_peek：查看列值、类型、分布
       - bm25_search_sqlite：搜索真实存储值
  -> Opus 根据 observation 修复
  -> 最终 SQL 必须曾原样执行成功
  -> 导出 predict_<name>.json
```

核心约束：

- SQLite 以只读方式打开，限制查询预算和返回行数。
- 最终 SQL 必须经过实际执行验证。
- 支持断点续跑、并发 worker、异常熔断和结果回退。
- 默认 Checkpoint A 使用 3 个 BIRD 训练示例；Checkpoint B 不使用示例。

## 2. 优化多轮 Agent：keen_overall_v2_1

v2.1 保持原版的单条多轮工具闭环，不替换查库和验证流程；新增内容围绕规划、提交前检查和原轨迹修复：

```text
Question + Evidence + Full M-Schema
  -> 纯规则推导 Answer Contract
  -> 独立 gold-free 规划调用：实体/过滤/JOIN/粒度/输出/探测建议
       （JSON 截断/解析失败时以更大输出预算重试 1 次）
  -> Answer Contract + 结构化 plan 追加到原版问题消息
  -> 原版单条多轮工具轨迹
       sqlite_query / sqlite_peek / bm25_search_sqlite
  -> choose_final_sql
  -> final_answer 前：只读执行 + 确定性检查
       执行错误 / 空结果 / 行数 / yes-no / tie-break / 格式等
  -> 不通过：把客观数据库证据作为新的 observation 回传同一轨迹
       当前 Agent 可继续查库、修改 SQL 并重新提交，最多反馈 2 次
  -> 输出最终 SQL（旧后置 LLM 审计默认关闭，可用 --v2-audit 消融）
  -> results.jsonl + strict EX + taxonomy.py 错误分层
```

当前 500 题结果：DeepSeek Flash 配 v2.1 为 **400/500（80.00%）**，相对旧 v2 的 382/500 配对净增 18 题（回补 41、回退 23）。规划可用从 432/500 提升到 498/500；API 调用从 2818 降到 2499。提交前检查触发 4 题但触发题回补/回退均为 0，仍需开关消融。详见 `keen_overall_v2_1/CURRENT_SCORE.md` 与 `keen_overall_v2_1/OPTIMIZATION_LOG.md`。

## 3. v0.4 参考流水线

![端到端架构](diagrams/01_end_to_end_architecture.png)

整体流程：

```text
离线准备
  SQLite + Full M-Schema + Dev/Dev1106 + 基线结果
        |
题级路由
  Opus Schema Router
  -> required tables/columns
  -> ambiguity candidates
        |
Schema 构造
  Minimal Schema  + Bounded Expanded Schema (≤3 extra tables, bridge ≤2 hops)
        |
语义控制层
  Answer Contract + Hypothesis Planner
  - semantic ambiguity
  - bridge path
  - literal prefix/token
  - observed domain value
        |
多路 SQL 生成
  A: Expanded
  B: Minimal
  F1..F6: forced hypotheses
  所有路由共享 Answer Contract，Opus 5.5，temperature=0
        |
执行与诊断
  readonly SQLite execution
  -> result signature
  -> contract diagnostics
  -> deterministic NULL variant / gated Opus repair (≤2)
        |
结果选择
  result-cluster deduplication
  -> Opus Judge (contract + full M-Schema + clusters)
  -> final SQL
        |
离线评分
  Original Dev gold / cleaned Dev1106 gold（仅评分）
```

### 3.1 Answer Contract 与假设规划

![Answer Contract 与假设规划](diagrams/02_contract_hypothesis_generation.png)

- Answer Contract 从题面和 Evidence 推导：基数、yes/no、NULL 过滤策略、tie-break、实体粒度、first-name 前缀。
- 假设规划器生成四类结构：语义歧义字段、桥接路径、字面量匹配方式、Observed Domain 领域值。
- 同一题的不同候选共享同一个 Answer Contract，避免每个候选随意改变输出口径。

### 3.2 执行、修复、聚类与裁决

![执行与裁决](diagrams/03_execution_judge_selection.png)

- 所有候选在只读 SQLite 上执行并生成结果签名。
- 诊断器记录行数、yes/no、未声明 NULL 过滤和稳定排序违规。
- NULL 变体是确定性 AST 变换；契约修复由 Opus 完成，且受最大次数限制。
- Judge 只看去重后的结果簇代表，避免相同执行结果靠多候选获得多数票。

## 4. 数据与控制边界

- `reference_v0.4` 的 Router、生成器、修复器和 Judge 都不读取 gold SQL。
- gold 只在推理完成后用于离线评分。
- 所有外部数据路径通过环境变量或命令行参数配置，不提交到仓库。
- 批处理控制面提供原子落盘、断点续跑、状态文件、成本统计和失败重试。
- 架构图源文件位于 `docs/diagrams/`，包括 PNG 和 Mermaid `.mmd`。

## 5. 当前分离与集成缺口

| 能力 | keen_overall v4.1 | keen_overall v2.1 | reference_v0.4 | 后续动作 |
|---|---|---|---|---|
| 多轮 sqlite_query/peek/BM25 | 有 | 有（继承原版） | 未接入批量候选 | 合并到低置信度/空结果类型化修复 |
| Schema Router / 双路 | 无独立阶段 | 无独立阶段 | 有 | 在正式 Agent 前增加可选路由层 |
| Answer Contract | 主要是 Prompt 规则 | 前置结构化契约 | 结构化契约 | 验证后统一到正式生成 |
| 多候选与结果簇 | 单轨迹 | 单轨迹 | 有 | 先改进选择器，再按置信度启用多候选 |
| 提交前验收/反馈 | 最终 SQL 需执行 | 确定性检查并将证据回传原轨迹；旧后置审计默认关闭 | Judge + 受控修复 | 对规划重试与轨迹内检查做开关消融 |
| 断点续跑/成本 | 有 | 有（继承原版） | 有 | 统一运行配置与观测格式 |
| 双 Checkpoint | 有 A/B | 有（继承原版） | 尚未生成 | 第一月末尾冻结 Conservative/Aggressive |

## 6. 论文与方案对应

- AskData：字段语义、Schema Linking、候选检查、结果集比较。
- Agentar-Scale-SQL：多样化生成、迭代修复、Tournament Selection。
- SIRIUS-SQL：互补候选、Execution-Grounded Lifecycle、Confidence-Gated Selection。
- XiYan-SQL / RSL-SQL：full/filtered Schema 与 Schema Filter。
- ReToolSQL：verification-first 工具循环与执行共识。

详细适配评估见 `docs/EXPERIMENTS.md` 与当前版本状态文档。
