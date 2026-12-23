# BIRD Mini-Dev 2026：v2.1 成绩评估、数据质量调研与下一步

日期：2026-12-23
范围：BIRD Mini-Dev 2026 SQLite，500 题；DeepSeek Flash（`deepseek-flash`）；v2.1。

## 1. 结论

1. **400/500（80.00%）是有效成绩，不是跑错版本或评测造数。** 500 题与 Hugging Face 当前 2026 修订版逐题一致，11 个 SQLite 数据库的 SHA-256 全部与 2026 官方 fixture 清单一致；评测采用与官方相同的执行结果集合相等规则。
2. **80 分对 DeepSeek 是较强的 Agent 成绩，但距离顶尖仍有明显空间。** 当前榜单页的 Mini-Dev 2026 SQLite 栏中，最强公开系统为 95.00%，裸 Claude Opus 5.5 为 90.00%，裸 DeepSeek-V4.1-Flash 为 61.00%；公开的 Kestrel-SQL + 同一 DeepSeek 为 88.20%，Data Analysis Agent + DeepSeek 为 79.00%。v2.1 高于裸 DeepSeek 19 个百分点、略高于一个公开 DeepSeek Agent，但落后 Kestrel 8.2 个百分点。
3. **若目标是“模型+Agent”总榜名次，模型仍是当前最大单因素。** 同数据上内部 Opus 5.5 基线 Agent 为 445/500（89.00%），比 DeepSeek v2.1 高 45 题；公开系统用 Opus 5.5 做出 95.00%。DeepSeek 可以走成本性能和自研 Agent 路线，但当前 80 分不足以支撑“直接第一”。
4. **v2.1 作为整体有正向证据，但单机制归因不成立。** 相对 v2 为 41 道回补、23 道回退，净增 18；配对差值 95% CI 约 +0.48 至 +6.72 个百分点，精确 McNemar p≈0.033。成本同时下降约 18.6%。这是值得保留的组合结果，但主要还是“关掉低收益后置审计 + 保留规划/验收链路 + 正常生成波动”的合计。
5. **Mini-Dev 2026 整体比旧版可信，但不能当隐藏测试。** 当前版做过人工复核、修正歧义输出合同和参考 SQL、替换实例并移除了泄露解题路径的提示；500 题全是公开 dev，榜单为公开资源提交的 PR 汇总，不是独立隐藏测试。反复用它调参会过拟合。
6. **下一步应主攻聚合粒度与 NULL/条件语义，并把实验从“单次总分对比”升级为“冻结基线、重复运行、按机制消融”。** 当前 100 道错误中，四类最差的数据库贡献了 55 道。

## 2. 成绩是否有效

- 官方当前数据修订：`5b256b5a9c17478f06ed6912612e9a14d17065c8`；SQLite JSONL SHA-256 为 `926af2a0...54a2606`，本地哈希完全一致。
- 11 个 SQLite 数据库哈希与 OpenCrab 报告的 2026 官方 fixture 清单全部一致，包括更新后的 `toxicology.sqlite`。
- 官方 `evaluation_ex.py` 对结果列表做 `set(predicted)==set(gold)`：行顺序和重复次数不影响结果，列顺序属于 tuple，浮点无容差。v2.1 的 400 分按同一规则执行。
- 复算 500 道 gold 全部可执行且非空；400 道正确题中不存在“集合相等但多重集不同”的情况，因此忽略了重复行并未抬高本次分数。
- 400/500 的二项 95% 置信区间约 **76.27%–83.27%**。不要把这 500 题的小数点后两位当作精确真实能力。

## 3. 80 分在外部体系中的位置

以下 SQLite 栏均为当前 Mini-Dev 2026，页面查询日期 2026-12-23。榜单是公开资源提交，口径与运行预算不完全一致，只能作参照。

| 系统 | 模型 | SQLite EX | 说明 |
|---|---|---:|---|
| OpenCrab | Claude Opus 5.5 | 475/500（95.00%） | 当前 Mini-Dev 榜首；多次候选、值分布探针、执行/跨方言核验 |
| 官方固定 Prompt 基线 | Claude Opus 5.5 | 450/500（90.00%） | 裸模型参照 |
| Kestrel-SQL | DeepSeek-V4.1-Flash（`deepseek-flash`） | 441/500（88.20%） | 同模型公开 Agent，报告已发布预测文件 |
| 内部 Opus 基线 Agent | Claude Opus 5.5 | 445/500（89.00%） | 本项目同数据基线 |
| **本团队 v2.1** | DeepSeek Flash | **400/500（80.00%）** | SQLite-only，自评，费用约 ¥17.84–35.67 |
| Data Analysis Agent | DeepSeek-V4.1-Flash | 395/500（79.00%） | 交付 472 题，28 题未完成计错 |
| 官方固定 Prompt 基线 | DeepSeek-V4.1-Flash | 305/500（61.00%） | 裸模型参照 |

同模型与 Kestrel 的分库对比更有指导意义：

| 数据库 | 本团队 v2.1 | Kestrel-SQL | Kestrel 领先 |
|---|---:|---:|---:|
| superhero | 28/50 | 46/50 | **+18** |
| financial | 33/46 | 42/46 | **+9** |
| student_club | 25/37 | 33/37 | **+8** |
| european_football_2 | 23/31 | 29/31 | **+6** |
| formula_1 | 49/55 | 52/55 | +3 |
| california_schools | 40/49 | 42/49 | +2 |
| codebase_community | 25/31 | 27/31 | +2 |
| debit_card_specializing | 12/14 | 13/14 | +1 |
| card_games | 58/69 | 55/69 | -3（我们领先） |
| thrombosis_prediction | 76/86 | 72/86 | -4（我们领先） |
| toxicology | 31/32 | 30/32 | -1（我们领先） |

v2.1 并非全面落后：在 card_games、thrombosis_prediction、toxicology 三项反而更好。superhero、financial、student_club、european_football_2 四项合计落后 **41** 题（18+9+8+6），正好等于总差距，其余数据库净差为 0；这四项也占本团队全部 100 题错误的 **55%**。下一步应从这四库和聚合/条件语义入手，而不是全库平均用力。

## 4. v2.1 改动是否有效

### 4.1 可以确认的事实

- 旧 v2：382/500；v2.1：400/500；净增 18。
- 配对：359 都对、41 回补、23 回退、77 都错。正确性在两次运行间变化了 64/500。
- API 调用 2818→2499；估算费用 ¥21.91–43.81→¥17.84–35.67。
- 可用规划 432→498；规划重试 84 次、成功 80 次。
- 旧后置 LLM 审计：触发 485、接受替换 13；关闭后调用数和费用均下降。
- 提交前确定性检查：4 题触发、6 次反馈；触发题回补 0、回退 0。

### 4.2 不能确认的因果

- **规划重试不是已证明的主因。** 66 道“旧无规划、新有规划”题中回补 9、回退 8，只净增 1；旧新都有规划的 432 题净增 16。重试成功覆盖的 80 题净增 3（回补 11、回退 8）。
- **提交前检查没有得分证据。** 4 道触发题两版都错；它增加了 6 次交互，但没有证明能拦住实际错误或改善最终 SQL。
- **API 生成有题级波动。** 同一 v2.1 配置在两批独立运行中都覆盖的 50 题：一次 12/50、一次 13/50；9/50 的正确性发生翻转（4 题从对变错、5 题从错变对）。temperature=0 也没有产生逐题确定性。
- 因而 +18 是“整个 v2.1 包相对 v2 的一次配对结果”，统计上偏正向，但不能写成“某机制独立贡献 +X”。旧日志中“规划重试是最明确增益来源”的表述过强，已在本调研后修订。

## 5. Mini-Dev 2026 数据质量

### 5.1 优点

- 官方根 README 说明 2026 版经过社区反馈与系统性 human-in-the-loop 审核，修正了参考 SQL、澄清歧义输出合同、替换实例，并删除泄露 schema links/query plans/answers 的提示。
- 三方言各 500 题对齐同一 question_id；官方 manifest 记录 1500 条 gold 全可执行且非空，跨方言 493 条结果在 0.001 内一致，7 条经 owner 批准为合法差异，无新增未批准差异。
- 500 道官方 SQLite gold 本题复核均非空可执行，只有 2 道 gold 含重复行；评分是公开开发集的严格执行匹配，适合做快速迭代。

### 5.2 局限与风险

1. **实际难度分布与旧 README 不一致。** 官方仓库 README 旧段仍写 Simple/Moderate/Challenging=30%/50%/20%，但当前 JSONL、官方 HF manifest 以及 Kestrel/Data Analysis Agent 报告一致显示为 **8/32/460（1.6%/6.4%/92%）**。因此 MiniDev 2026 主要是高难题集；不能把 80% 外推到通用简单/中等题。
2. **公开 dev，不是 held-out。** 榜首报告明确承认已多轮查看 MiniDev、调整 pipeline；高分代表公开开发能力与工程成熟度，不等于隐藏 Overall test。最终提交前需保留未用于调参的审计集。
3. **数据库与题型不均衡。** thrombosis 86 题、card_games 69、formula_1 55，而 debit_card_specializing 仅 14；总分被大题量库主导。v2.1 分库从 56.00%（superhero）到 96.88%（toxicology），80 的聚合掩盖了大波动。
4. **严格 EX 对浮点运算顺序敏感。** Q0、Q120 的数学等价式只差约 1e-15/1e-16，官方严格 EX 仍判错。可以在内部同时报告“语义近似正确”，但官方分数不能自行加容差。
5. **仍有少量残余歧义，但远少于自动分类声称的 17 题。** 我把自动标成 `gold_or_question_ambiguity` 的全 17 题逐题查看：至少 13 题可明确归因于 Agent 错（如名/ID、COUNT DISTINCT、0 当缺失、NULL 阈值、CASE 条件等）；Q62、Q220、Q318、Q464 有真实口径空间，其中 Q318 最明显。另有 2 道浮点精度题。当前 taxonomy 的“SQL 粗特征相同→疑似 gold 错”会把不同谓词/字面量也误归 gold，不能直接把 17 当 benchmark 错误率。

## 6. 下一步计划

### P0：先修正测量与版本纪律（1–2 天）

1. 修正优化记录：明确 v2.1 的 +18 是包级结果；规划重试保留为可靠性改动，提交前检查暂不作为已验证收益。记录 50 题重复运行翻转率。
2. 固定评测夹具：记录 question JSONL、11 个 DB SHA-256、官方 evaluator commit/规则、30s timeout。任何分数必须带这些哈希。
3. 在调整前从当前 500 题冻结一个分层审计集（例如 100 题，覆盖 11 DB、四类主要错误、简单/中等全保留），日常只看其余 400；审计集只在里程碑做一次验收。最终名次仍以官方 Overall hidden test 为准。
4. 把失败分类改为可审计标签：聚合粒度/去重、NULL/缺失值、条件 CASE、输出实体、Schema/连接、浮点严格匹配、真实题面歧义；每个标签可回看例子，移除自动 `gold_suspect` 推断。

### P1：主攻聚合粒度和 NULL/条件语义（第 1 周）

- 题目证据：100 道错题中聚合 44、输出契约/格式 26、Schema/连接 11、可疑 gold/数值 19。聚合 44 中 SQL 特征差异涉及 DISTINCT 24、聚合函数 19、GROUP BY 15；输出 26 中涉及 NULL 策略 11、CASE 8。这里很多是语义错误，不是排版。
- 对 superhero/financial/student_club/european_football_2 四库的 55 道错题逐题标注根因，优先处理“按实体去重/一对多 fan-out”“NULL/0/空串是未知还是有效值”“CASE 与阈值边界”“输出名称而非 ID”。
- 先做两个小而准的机制实验，不同时叠加：
  - **Grain/DISTINCT 判别**：从题面明确实体单位（different X、per X、average per entity），比较主键/候选键/连接基数和 `COUNT(*)` vs `COUNT(DISTINCT entity)` 的差异，把具体行数/重复例子回传当前 Agent。
  - **NULL/缺失值画像**：对 known/missing/recorded/valid 等词触发语义画像（NULL、0、负值、空串、占位符），不是只做通用 `IS NOT NULL` 检查。
- 当前 in-loop 检查先降为 shadow 记录；拿不到净收益就不进入默认路径。

### P2：用受控 A/B 判断机制价值（第 2 周）

- 在同一批固定题、同一模型、相同输出预算下至少比较：A=仅规划失败重试；B=A+提交前检查；C=B+一个新增机制（grain 或 NULL 二选一）。每个候选至少两次独立运行，报告均值、逐题翻转、回补/回退与成本。
- 晋级门槛：在审计集上均值净增为正，两个重复运行都不能明显为负，且不拖累任一重点数据库超过 2 题；否则回滚。不要再用单次 500 题净增直接归因给一个模块。
- 若保留 Kestrel 作为目标线：同模型先追到 420–430/500（84%–86%）是现实的中期里程碑；88.2% 是强基线，95% 是使用更强模型和更重流程后的上限参照。

### P3：低置信度二解与执行分歧核验（第 3–4 周，前提 P1/P2 有效）

- Kestrel 的高分关键不是“多模型投票”，而是列级数据库画像、候选执行结果分组、在分歧上做轻量只读探针。OpenCrab 也是对 500 题都生成第二解，只对 38 个结果不一致题做同模型核验。
- 我们之前 v4 泛化多候选+LLM Judge 失败，因此只对 P1 识别的高风险子集（约 10%–20%）生成第二解；先把两个执行结果、差异行和探针事实摆出来，再让原模型裁决。先离线验证选择器净收益，再决定是否全量。
- 在 SQLite 稳定到目标线前，不把精力分散到全量方言翻译；若 Overall 排名是硬目标，另开模型路线评估：用 Opus 5.5 保持 89%+，DeepSeek 作为成本/自研 Agent 路线，两条线分别设目标。

## 7. 判定标准

- **官方/对外总分**：只报告 Mini-Dev 当前哈希上的 strict EX；不把自评80写成 Overall test 80。
- **是否保留优化**：看固定题集的配对均值、回补/回退、重点库变化、API/费用、题级翻转率；单看一次总分不够。
- **是否值得投入第二解**：仅在错误库和错误类型上证明净增，且成本不超过当前方案的可接受倍数。
- **是否申报/汇报成绩**：MiniDev 可写“公开开发集400/500”，同时披露公开性、SQLite-only、模型与日期；不得写成隐藏测试或榜单排名。

## 8. 主要依据

- BIRD 官方榜/说明：<https://bird-bench.github.io/>（Mini-Dev 2026 表、当前修订）
- 官方 Mini-Dev 仓库：<https://github.com/bird-bench/mini_dev/tree/1c49a375e76c471e218564da3f4617513d33e371>
- 官方数据卡与 manifest：<https://huggingface.co/datasets/birdsql/bird_mini_dev/tree/5b256b5a9c17478f06ed6912612e9a14d17065c8>
- OpenCrab + Opus 95.00% 报告：<https://github.com/AlexAI-MCP/opencrab-bird-minidev/blob/aaa51fa8db39f74747e21b48512a37bb73416326/opus-2026/README.md>
- Kestrel-SQL + DeepSeek 88.20% SQLite：<https://github.com/tang-new/kestrel-sql-benchmarks>
- Data Analysis Agent + DeepSeek 79.00%：<https://github.com/Zafer-Liu/Data-Analysis-Agent/blob/9329abeb78cb1b3ab7a28470c130482f2f892f64/benchmarks/bird-mini-dev-2026-sqlite/README.md>
- 本地评测：`keen_overall_v2_1/experiments/`；服务器原始运行 `mini_dev2026_full500_v2_1_deepseek/`。
