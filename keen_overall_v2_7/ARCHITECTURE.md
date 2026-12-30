# keen_overall v2.7 当前架构

更新：2026-12-29

## 1. 架构定位

当前**生产/计分口径**仍是冻结的 v2.7：

- 两阶段同模型生成：Semantic Spec Agent + Spec SQL Agent；
- 确定性规则评分，在冻结v2.4 base与新Spec SQL之间二选一；
- 不在默认路径中使用自由LLM Judge、多候选投票、多Agent分支或动态修复循环。

本目录后续新增的`execution_repair.py`、`candidate_forge.py`、`candidate_forge_v3.py`、`simple_dynamic_agent.py`、`guided_dynamic_agent.py`和few-shot实验均为**旁路研究**，未并入v2.7默认成绩。

## 2. 端到端生产流程

```mermaid
flowchart TD
    Q["Question + Evidence + db_id"] --> S["读取 Full M-Schema / 只读SQLite"]
    Q --> C["规则构造 Answer Contract v2.7\n基数/单行要求/tie等"]
    Q --> P1["Semantic Spec Agent\nDeepSeek Flash"]
    S --> P1
    C --> P1
    P1 --> SP["结构化 semantic spec\n+ 最多4条只读探针"]
    SP --> PE["只读SQLite执行探针\n返回列/行数/最多12行预览/错误"]
    PE --> SOL["Spec SQL Agent\nQuestion+Evidence+Full Schema+Spec+Probe"]
    SOL --> NS["new_sql"]
    BASE["冻结的v2.4 base_sql"] --> SCORE
    Q --> SCORE["确定性成对评分"]
    S --> SCORE
    C --> SCORE
    SP --> SCORE
    NS --> SCORE
    SCORE --> SEL{"choose_v26:\n是否替换base?"}
    BASE --> SEL
    NS --> SEL
    SEL -->|新SQL得分更高且无新增硬违规| OUT1["selected = v2.7_spec_agent"]
    SEL -->|否则保留base| OUT2["selected = v2.7_v2.4_base"]
    OUT1 --> EVAL["冻结预测后离线strict EX\nGold仅在评测阶段读取"]
    OUT2 --> EVAL
```

## 3. 两条候选来源

### A. 冻结的v2.4 base

- 由`--base-results`以JSONL输入；
- 在v2.7本次推理中不重新生成，只作为稳定候选和回退；
- 包含冻结的`sql`以及历史v2规划/执行信息（可用时作为评分上下文）。

因此v2.7不是一个从零重跑的单体Agent，而是**“冻结base + 新鲜Spec/Probe/Solver候选 + 确定性重选”**。

### B. 新鲜v2.7候选

入口：`multi_agent_unit.py`，单题主要过程如下。

#### B1. Answer Contract前置先验

`selector_v27.build_contract_v27(question, evidence)`在生成前构造规则契约：

- `V2.build_answer_contract`推导标量/多行、yes/no、NULL、tie、实体粒度等；
- v2.7补充显式多行措辞优先级，避免`how many`覆盖`for each / one per / list all`；
- 契约只来自题面/Evidence，不含gold。

该契约同时传给Semantic Spec Agent与后续评分，是Prompt/评分共同先验，不是数据库事实。

#### B2. Semantic Spec Agent

模型：DeepSeek Flash（`A.DeepSeekLLM`，`deepseek_anthropic`）。

输入：

- Question、Evidence；
- 规则Answer Contract文本；
- Full M-Schema。

输出JSON：

- `spec`：计数单位、canonical key、grain/DISTINCT、驱动行与连接、过滤/量词、NULL策略、时间语义、单位/舍入、输出形状/tie、风险；
- `probes`：最多4条只读SQLite SELECT。

若主调用JSON截断/解析失败，回退到更短的compact spec prompt与相关Schema，避免单题中断。

#### B3. 探针执行

- 使用`A.v2_execute_sql`，底层为vendored `sqlite_tools`只读沙箱；
- 不接受写操作，有VM step/墙钟/返回行限制；
- 返回`ok/columns/row_count/truncated/sample_rows/error`，最多保留12行预览；
- 探针失败作为结构化错误返回，不会修改数据库。

#### B4. Spec SQL Agent

输入：

- Question、Evidence、Full M-Schema；
- Semantic spec；
- 已执行的探针观察。

不把base SQL放入Prompt，输出一条完整SQLite `WITH/SELECT` `new_sql`。这一步是干净求解分支。

## 4. 评分与选择

入口：`multi_agent_unit.score_pair_v27` → `selector_v27.score_pair_v27` → `selector_v26.choose_v26`。

### 4.1 单候选基础评分

对base与new分别执行同一套确定性评分：

1. `v2_contract`/frozen v2.4基础检查：执行有效性、输出形状、显式NULL/过滤/基数/粒度等；
2. `selector_v26.score_candidate_v26`：
   - 修正后的输出合同/数值类型；
   - ratio使用除法；
   - 多余输出列惩罚；
   - 执行结果与schema信号等。
3. v2.7移除脆弱的列名子串信号（如`count(distinct atom_id)`仅因列名含`counted_noun`得分）。

### 4.2 成对差分加分

仅在base/new存在差异时比较：

- `selector_v26.differential_bonus_v26`：多行/极值并列、严格边界、域值列表、格式、零值保留等SQL差分；
- `selector_v27.pair_bonus_v27`：
  - Sem spec显式`列=值`过滤是否落实，且候选结果非空/非NULL填充；
  - `LEFT JOIN`聚合无需机械COALESCE；
  - 同记录谓词允许目标表在FROM/JOIN任一侧；
  - 首次极值保留完整存储时间；
  - Evidence显式枚举域优先允许值IN列表而非裸不等号；
  - 显式排除优先标准`LEFT JOIN ... IS NULL`反连接；
  - 未要求舍入时保留原始聚合精度；
  - 存储TEXT/数值列的原生输出类型与别名追溯。

这些是**确定性规则特征**，没有自由LLM Judge。但v2.6/v2.4继承了不少题面/表语义相关正则，跨库泛化仍有风险。

### 4.3 替换门控

`choose_v26`只有在以下条件全部满足时用new替换base：

1. 两条SQL规范化后不同；
2. new的硬违规集合是base硬违规集合的子集（不能引入新的严重问题）；
3. new总分高于base，或在同分时通过少量高精度tie规则。

否则保留base。输出记录`base_score/new_score/selection_reason/v27_signals`，便于审计。

## 5. 模块依赖

```mermaid
flowchart LR
    V27M["keen_overall_v2_7.multi_agent_unit"] --> V27S["selector_v27.py"]
    V27M --> V26S["keen_overall_v2_6.selector_v26"]
    V26S --> R["keen_overall_v2_4.v2_contract / frozen scoring"]
    V27M --> A["keen_overall_v2_4.agent: DeepSeek adapter + sqlite sandbox"]
    V27M --> MS["预生成 Full M-Schema"]
    V27M --> DB["原始只读SQLite"]
    V27E["evaluate_v27.py"] --> GOLD["canonical dev gold / Mini-Dev gold"]
    V27M -.生成阶段不读取.-> GOLD
```

| 模块 | 角色 |
|---|---|
| `multi_agent_unit.py` | 生产入口：Spec→Probe→Solver→成对评分→选择 |
| `selector_v27.py` | v2.7输出合同、差分信号与pair bonus |
| `v2_6/selector_v26.py` | 基础评分、v2.6差分特征、替换门控 |
| `v2_4/agent.py`、`vendor/sqlite_tools.py` | DeepSeek适配、只读执行沙箱 |
| `replay_selector.py` | 对既有候选做无API确定性重选/校准 |
| `evaluate_v27.py` | 预测冻结后读取gold做strict EX评测 |

## 6. 当前成绩与边界

### Mini-Dev 2026 SQLite 500

| 口径 | 正确 |
|---|---:|
| v2.4 base | 423/500（84.60%） |
| v2.6独立新鲜全量 | 435/500（87.00%） |
| v2.7初始独立全量 | 442/500（88.40%） |
| **v2.7最终确定性选择** | **450/500（90.00%）** |

新鲜候选池base正确423、新SQL正确418、并集456。初始选择442，最终确定性校准补8、回退0到450；该成绩使用了长期参与迭代的Mini-Dev，存在开发集自适应。

### 完整canonical dev 1534

| 口径 | 正确 |
|---|---:|
| v2.4 base | 958/1534（62.45%） |
| v2.7 Spec新SQL | 966/1534（62.97%） |
| 两路并集 | 1027/1534（66.95%） |
| **v2.7最终选择** | **961/1534（62.65%）** |

573道最终错题拆解：

- 选择差距66：其中58新SQL正确但保留base，8 base正确但被new覆盖；
- 两路均错507：3题金标离线超时、1题候选超时，其余503道可执行双错；
- 双错形态：同形状值不同245、行数不同136、列数不同111、空结果11；
- 502道base/new均可执行的双错题中，381道（75.9%）两路结果完全相同。

结论：v2.7的主要瓶颈已经从“SQL能否执行”转为：

1. 候选覆盖不足/两路重复同一语义判断；
2. 题面/Evidence欠定与BIRD标注口径不一致；
3. 确定性选择器只能在已有候选中二选一，无法补出缺失答案。

## 7. 旁路研究（未进入v2.7默认架构）

| 旁路 | 目的 | 当前证据 | 状态 |
|---|---|---|---|
| `execution_repair.py` | 失败SQL→真实结果→探针→修复 | dev错题100完成84恢复22；16限流失效 | 未并入，缺正确对照 |
| `candidate_forge.py`（forge_v2） | 探索→裁决→锁规约→干净求解→执行审计 | 另一组50错题恢复11/50 | 未并入 |
| `candidate_forge_v3.py` | sqlite_peek画像缓存+歧义分支+独立Validator | 独立分层30双错：候选池oracle10/30，自动6/30；90/90可执行 | 最具候选覆盖潜力，未并入 |
| `simple_dynamic_agent.py` | 完全自由单模型查库→候选→看结果→修订 | 同30题候选池/最终4/30；约10倍快 | 效果不足 |
| `guided_dynamic_agent.py` | 强化题意/取证/终检但仍单模型 | 同30题5/30；Q741靠修订救回 | 效果不足 |
| few-shot注入 | 从独立train沉淀5类经验 | 同30题仍5/30；Q983/Q1020修好，Q741/Q1080因先验回退 | 单侧示例有偏置，不进入生产 |
| `answer_first_v271.py` | 先定答案表→Realizer写SQL复现 | 同30题目标答案1/30正确、SQL复现目标29/30、最终1/30 | Realizer可保留，单目标Answer-First不进入生产 |
| `answer_contract_v272.py` | 先解析答案合同，再求值→Realizer | 同30题目标/最终3/30，新增修复Q63/Q1375，SQL复现仍29/30 | 有效微步；下一步验证交付物作用域与独立样本 |
| `answer_scope_v273.py` | 合同+交付物作用域 | A组5/30、独立B组3/30；仅开发组额外收益 | 不单独生产化 |
| `answer_audit_v274.py` | 合同+作用域+独立Answer Auditor | A/B均无新增正确，调用/输出显著增加 | 自审路线停止 |
| `askdata_minimal_agent.py` | AskData profiling/linking/fewshot/3候选/majority实现 | 同30题候选池4/30、最终3/30，90/90可执行 | 论文方法对照，不进入生产 |
| `understanding_council.py` + `candidate_forge_v3 --multi-understanding` | DeepSeek主审问→GPT‑6.1 Sol反问→Gemini 4 Neon综合Dossier前置forge_v3 | 同30题候选池10→12、最终6→7；OpenRouter$4.18/30；Q1457错误共识回退 | 有真实中等收益，需按风险路由/保留反方分支；未并入生产 |

旁路评测均以“原v2.7错题”为起点，不能直接外推完整dev总分；正式集成前至少需要正确题对照、规则/模块消融和同题头对头。

## 8. 当前冻结建议

- 将`multi_agent_unit.py + selector_v27.py + 当前评分规则`冻结为**production-v2.7**，不再向其中继续叠MinDev规则；
- 对外/对内准确表述：当前完整dev成绩是961/1534，MiniDev450/500是开发集校准结果；
- 下一步若继续研究，应以forge_v3的“证据分支提高候选覆盖”为候选层，以独立分支选择器为下一模块，先证明净增和零/低回退，再决定是否升级为v2.8；
- 在升级发生前，v2.7默认入口和成绩保持不变。
