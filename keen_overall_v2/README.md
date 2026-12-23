# keen_overall v2

v2 基于原版 `keen_overall` 复制而来，原版目录保持不变。

v2 不替换原有的单条多轮工具路径，而是在同一次做题流程中加入四层改进：

1. **计划—执行—审计**
   - 先由一次独立的 gold-free 规划调用生成结构化清单：实体、过滤条件、连接、聚合粒度、输出列、排序/tie-break、NULL/格式、歧义和数据库探测建议。
   - 规划结果与 Answer Contract 一起追加到原版 Agent 问题消息末尾，不改变原始 M-Schema、工具协议和多轮循环。
   - Agent 执行完原版 episode、选出候选最终 SQL 后，再对高风险题进行独立语义审计。

2. **轻量 Answer Contract**
   - 单行/标量输出约束；
  - 多行/分组输出优先于 “how many” 的单行推断（如 `for each`、`list them all`）；
   - yes/no 输出格式；
   - 禁止题面未声明的 `IS NOT NULL`；
   - 并列极值稳定 tie-break；
  - 实体级 `DISTINCT` 防重复提示（覆盖 count、percentage、average/mean 等实体聚合）；
   - first-name 前缀匹配；
  - “as one line” 文本换行清理；
  - `known/valid` 与 `bought/used/active` 数值分布检查（识别 0/负值哨兵）；
  - 低基数列领域值先查真实值，再决定多表反连接解释。

3. **高风险题独立审计**
   - 触发信号包括：fallback/placeholder、执行错误、空结果、单行契约不满足、yes/no 缺失、未声明 NULL 过滤、缺少 tie-break、实体去重风险，以及聚合/排序/否定/长规格题。
   - 未触发风险时沿用原版最终 SQL。
   - 审计默认 `keep`；只有给出具体问题、达到置信度阈值、修订 SQL 可执行且不引入新的硬契约违规时，才替换原 SQL。
   - 修订后的来源标记为 `v2_audit_replace`，其余保持原版来源。

4. **错误分层**
   - `taxonomy.py` 提供 post-hoc 错误分类：gold/题面歧义、Schema/连接、聚合/粒度、输出契约/格式、数据值/规范化、其他语义过滤、执行错误。
   - 该模块只在评测阶段使用 gold，不进入 Agent 推理。

## v2 当前做题流程

```text
题面 / Evidence / 完整 M-Schema / 官方数据库
        │
        ▼
1. 规则推导 Answer Contract（纯规则、无 gold）
        │
        ▼
2. 独立预规划：实体、过滤、连接、聚合粒度、输出列、
   排序/tie-break、NULL/格式、歧义、数据库探测建议
        │  （规划失败可降级，仅使用 Answer Contract）
        ▼
3. 将 Answer Contract + 结构化 plan 追加到原版 Agent 问题消息
   （原版 system prompt、M-Schema、工具协议、checkpoint 保持不变）
        │
        ▼
4. 原版单条多轮工具轨迹
   sqlite_query / sqlite_peek / bm25_search_sqlite
   查真实数据 → 试 SQL → 看观察结果 → 自己修改 → final_answer
        │
        ▼
5. choose_final_sql
   final_verified → final_executed → final_unverified → last_query → placeholder
        │
        ▼
6. 执行最终 SQL + 风险诊断
   fallback/占位、执行错误、空结果、行数契约、yes/no、
   未声明 NULL 过滤、tie-break、实体重复、格式、活动语义等
        │
        ├─ 无风险 → 直接提交原版 SQL
        │
        └─ 高风险 → 7. 独立语义审计（默认 keep）
                     只有 issue 明确、置信度达标、修订 SQL 可执行、
                     且不引入新硬契约违规时，才替换原 SQL
        │
        ▼
8. 写出 results.jsonl（含最终 SQL、来源、v2 contract/plan/risk/audit）
   → strict EX 评测
   → taxonomy.py 做 post-hoc 错误分层
```

关键约束：

- 推理阶段没有 gold；gold 只用于最后评分和错误分析。
- 原版仍然是**单条多轮工具轨迹**，不是 v4 的并行多候选 + 裁决。
- 预规划、Answer Contract 和独立审计都是围绕原版轨迹增加的约束层；v2 不替换原版查库、试 SQL、看结果再修正的闭环。
- 原版最终 SQL 具有优先级；审计只有在高风险且证据充分时才允许改写。

## 优化点总结

| 优化点 | 解决的问题 | 在流程中的位置 | 当前判断 |
|---|---|---|---|
| 结构化预规划 | 复杂题遗漏输出列、连接、粒度或探测步骤 | 原版 Agent 之前 | 有效；DeepSeek 10 题中规划成功 9/10 |
| Answer Contract 注入 | 单行/多行冲突、yes/no、NULL、tie-break、实体粒度、格式规则缺失 | 原版 Agent 之前 | 当前最有效；直接改变原版工具轨迹的探索和 SQL |
| 多行契约优先级 | `how many` 误压过 `for each / list them all` | 契约推导 | 修复 Q156 的单行误判 |
| 实体级聚合防重复 | 一对多 join 重复实体，放大平均值/计数 | 契约 + 规划 + 审计 | 修复 Q172 的平均身高重复计算 |
| one-line 文本清理 | 文本返回值含换行，不满足单行输出 | 契约 + 风险检查 | 修复 Q52 |
| known/activity 数值检查 | 把 `0` 当作已知值或把“存在行”当作真实活动 | 契约 + 规划探测建议 | 修复 Q371，并帮助 Q156 使用 `Consumption > 0` |
| 风险触发独立审计 | 防止 fallback、空结果、错误口径直接提交 | 原版最终 SQL 之后 | 触发 10/10，但接受替换 0/10；当前是保守安全层，尚待校准 |
| 错误分层 | 把浮点精度、gold 缺陷和真实 Agent 错误混在一起 | 评测阶段 | 已将 Q0 浮点末位差异标为 `numeric_precision_or_gold` |
| DeepSeek 直连适配 | OpenRouter 额度不可用时继续验证结构 | 模型调用层 | 跑通原版文本工具协议；DeepSeek 思考 token 计入输出上限，自动提高主循环/规划/审计上限 |

### 当前 10 题验证结果

在 Mini-Dev 10 道基线错题上（样本按 Opus 基线做错筛选）：

| 系统 | strict EX |
|---|---:|
| Opus 基线 Agent | 0/10 |
| Opus v4（模型不同，仅作参照） | 6/10 |
| DeepSeek 原版 Agent（关闭 v2） | 5/10 |
| **DeepSeek Agent v2** | **9/10** |

同一 DeepSeek 模型下 v2 提升 4 题。需要注意：

- 9/10 是小样本结果，不代表完整 500 题；
- 审计触发 10/10、接受替换 0/10，因此提升主要来自**规划 + Answer Contract 直接约束原版 Agent**，不是事后审计改写；
- 唯一失败 Q0 是 strict EX 浮点末位精度差异，已归类为 `numeric_precision_or_gold`。

### 全部 55 道基线错题补充结果

在 Mini-Dev 500 题中基线 Agent 做错的全部 55 题上，DeepSeek v2 为 **29/55**，原版 v1 为 **25/55**，净增 **4 题**；同题仅 v2 正确 9 题、仅 v1 正确 5 题。v2 规划成功 44/55、审计触发 53/55、接受替换 1/55（替换后仍错），收益同样主要来自规划 + Answer Contract。详见 `CURRENT_SCORE.md`。

### Mini-Dev 完整 500 题结果

DeepSeek v2 完成完整 500 题，strict EX 为 **382/500（76.40%）**；Opus 基线 Agent 为 445/500（89.00%），Opus v4 为 404/500（80.80%）。其中基线错 55 题为 29/55，基线对 445 题为 353/445。规划成功 432/500、审计触发 485/500、接受替换 13/500。详情见 `CURRENT_SCORE.md` 与 `minidev_full500_results/report.md`。

## 真实 DeepSeek 做题示例：Mini-Dev Q371

以下内容来自真实运行结果：

```text
运行：`<run-dir>/results.jsonl`
数据集：BIRD Mini-Dev 1024 SQLite
question_id：371
db_id：superhero
difficulty：challenging
模型：deepseek-flash（Anthropic Messages 直连）
```

### 题目与 Evidence

```text
Question:
For the article I'm writing on heroic female characters, I'd like a physique stat for the trivia
box: what is the average weight in kilograms of female superheroes whose alignment is good? Only
count superheroes whose weight is known. Please round the result to two decimal places.

Evidence:
Alignment: the superhero's moral category, e.g. good, bad, neutral.
```

### 1. v2 Answer Contract

真实结果中的关键字段：

```json
{
  "cardinality": "scalar",
  "single_row_required": true,
  "yes_no_output": false,
  "avoid_unstated_null_filter": true,
  "entity_grain_hint": false,
  "known_value_check": true,
  "activity_measure_check": false
}
```

因为题目说了 **“Only count ... known”**，契约额外要求先检查 `weight_kg` 的真实分布，而不是直接把 `IS NOT NULL` 当作“已知”。

### 2. DeepSeek 结构化 plan（节选）

```json
{
  "filters": [
    "gender.gender = 'Female'",
    "alignment.alignment = 'Good'",
    "weight_kg must represent a known weight; determine the exact encoding after inspecting NULL, zero, and negative values"
  ],
  "db_probes": [
    "Inspect counts of NULL, zero, negative, and positive weight_kg values",
    "List distinct zero/negative values and compare with other missing measurements"
  ]
}
```

### 3. 原版 Agent 的真实工具轨迹

第一轮，DeepSeek 先用只读 `sqlite_query` 检查筛选人群的 `weight_kg` 分布：

```sql
SELECT COUNT(*) AS total_rows,
       SUM(s.weight_kg IS NULL) AS n_null,
       SUM(s.weight_kg = 0) AS n_zero,
       SUM(s.weight_kg < 0) AS n_neg,
       SUM(s.weight_kg > 0) AS n_pos,
       MIN(s.weight_kg) AS min_w,
       MAX(s.weight_kg) AS max_w
FROM superhero s
JOIN gender g ON s.gender_id = g.id
JOIN alignment a ON s.alignment_id = a.id
WHERE g.gender = 'Female' AND a.alignment = 'Good';
```

真实 observation：

```json
{"columns":["total_rows","n_null","n_zero","n_neg","n_pos","min_w","max_w"],
 "rows":[[164,16,32,0,116,0,473]],"row_count":1}
```

第二轮，为了确认 `0` 是否是占位值，DeepSeek 检查全表零体重与身高缺失/为 0 的共现情况：

```sql
SELECT SUM(weight_kg = 0) AS w_zero_all,
       SUM(weight_kg = 0 AND (height_cm = 0 OR height_cm IS NULL)) AS w_zero_h_missing,
       COUNT(*) AS total,
       (SELECT COUNT(*) FROM hero_attribute ha WHERE ha.hero_id = s.id) AS dummy
FROM superhero s;
```

真实 observation：

```json
{"columns":["w_zero_all","w_zero_h_missing","total","dummy"],
 "rows":[[172,150,750,6]],"row_count":1}
```

DeepSeek 据此判断：`weight_kg = 0` 大量伴随身高缺失/为 0，是未知值的哨兵编码，因此“known weight”应写成 `weight_kg > 0`。

### 4. 最终 SQL 与执行结果

```sql
SELECT ROUND(AVG(s.weight_kg), 2) AS average_weight_kg
FROM superhero s
JOIN gender g ON s.gender_id = g.id
JOIN alignment a ON s.alignment_id = a.id
WHERE g.gender = 'Female'
  AND a.alignment = 'Good'
  AND s.weight_kg > 0;
```

真实 observation：

```json
{"columns":["average_weight_kg"],"rows":[[70.76]],"row_count":1}
```

原版 Agent 的最终验证记录：`verified_call = 3`，来源 `final_verified`。

### 5. 独立审计结果

```json
{
  "audit_attempted": true,
  "risk_flags": [
    "aggregation_or_ranking",
    "format_or_formula_sensitive",
    "negation_or_exclusion",
    "numeric_known_value_check"
  ],
  "decision": "keep",
  "confidence": 0.93,
  "accepted": false,
  "reason": "weight_kg > 0 appropriately excludes NULL and zero sentinel values for known weight"
}
```

审计器认为候选 SQL 已经正确处理了 NULL 与零值语义，因此保留原 SQL，没有进行事后改写。

### 6. 对照结果

同一个 DeepSeek 模型、同一道题：

```text
DeepSeek v1（无 v2）：
  WHERE ... AND s.weight_kg IS NOT NULL
  结果：55.46（错；把 32 条 weight_kg = 0 的哨兵值当成已知体重）

DeepSeek v2（规划 + Answer Contract + 审计）：
  WHERE ... AND s.weight_kg > 0
  结果：70.76（对；与 gold 一致）
```

本例题的收益来自**前置契约 + 规划促使 Agent 先查真实数据分布**；独立审计只确认并保留了已经正确的 SQL。

## 命令行

与原版 `run.py` 用法相同：

```bash
python -I keen_overall_v2/run.py run \
  --checkpoint B \
  --questions mini_dev_sqlite.json \
  --db-root /path/to/dev_databases \
  --schema-dir /path/to/mschema \
  --out /path/to/run
```

可用于消融的额外参数：

- `--no-v2-plan`：关闭预规划；
- `--no-v2-audit`：关闭风险评估后审计；
- `--v2-audit-soft-confidence`：原 SQL 无明显违规时的替换阈值；
- `--v2-audit-violation-confidence`：存在契约违规时的替换阈值；
- `--v2-audit-fallback-confidence`：fallback/placeholder 的救援阈值。

`results.jsonl` 中每题新增 `v2` 字段，包含 Answer Contract、结构化 plan、风险标记、审计结论、原始/修订 SQL 的执行摘要和是否接受替换；`summary.json` 汇总 plan、audit 与风险标记统计。

## DeepSeek 直连

在不改变 Agent 协议和策略的前提下，v2 增加了 Anthropic Messages 适配器：

```bash
export DEEPSEEK_API_KEY=...
python -I keen_overall_v2/run.py run \
  --api-format deepseek_anthropic \
  --model deepseek-flash \
  --checkpoint B \
  --questions mini_dev_sqlite.json \
  --db-root /path/to/dev_databases \
  --schema-dir /path/to/mschema \
  --out /path/to/run
```

- 直连地址：`https://api.deepseek.com/anthropic/v1/messages`
- 模型：`deepseek-flash`
- 复用原版 `<tool_call>/<final_answer>` 文本协议与查库工具
- DeepSeek 的思考 token 计入输出上限，因此调用层自动保证主循环不少于 8192、规划 6144、审计 8192 tokens
- 直连接口不返回费用字段，`cost_usd` 记为 0

## 评测说明

本仓库保留 v2 的核心运行代码、vendor 资产、训练示例与 500 题结果摘要。环境专用的完整评测脚本、逐题原始输出和内部模型对照未打包；`taxonomy.py` 保留，用于对失败题进行 post-hoc 错误分类。
