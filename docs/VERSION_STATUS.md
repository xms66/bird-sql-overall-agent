# 版本状态说明

日期：2026-12-24

## 1. 版本总览

| 版本 | 位置 | 状态 | 用途 |
|---|---|---|---|
| `keen_overall v4.1` | `keen_overall/` | 正式提交基线 | 多轮工具 Agent，能直接跑题并导出预测 |
| `keen_overall v2.1` | `keen_overall_v2_1/` | 当前优化多轮 Agent | 预规划与 Answer Contract + 规划截断重试 + 提交前确定性检查；Mini-Dev 500 为 400/500（80.00%） |
| `keen_overall v2.2` | `keen_overall_v2_2/` | 最新实验版 | 风险门控语义合同、缺失值/零值共现画像、可选P3二解；Mini-Dev 500为417/500（83.40%），未达90目标 |
| `keen_overall v2.3` | `keen_overall_v2_3/` | 可验证重排版 | 冻结v2.2结果，确定性特征选择对比候选；Mini-Dev 500为419/500（83.80%），未达90目标 |
| `keen_overall v2.4` | `keen_overall_v2_4/` | 结构化语义重排版 | 五类对比候选+差分量词/时间/单位特征；Mini-Dev 500为423/500（84.60%） |
| `keen_overall v2.5` | `keen_overall_v2_5/` | 当前多Agent语义求解版 | 真实500/500完成两阶段；Mini-Dev 500为424/500（84.80%），相对v2.4回补2、回退1 |
| `keen_overall v2.6` | `keen_overall_v2_6/` | 可审计确定性选择器 | 独立新鲜全量435/500（87.00%），较v2.5净增11；冻结候选重放450/500仅用于过拟合诊断，不得作为正式预期 |
| `keen_overall v2.7` | `keen_overall_v2_7/` | 合同修复确定性选择器 | MiniDev新鲜候选450/500（90.00%）；完整公开dev1534为961/1534（62.65%），显著分布落差；隐藏test泛化未知 |
| `BIRD-Overall-v0.4-contract` | `reference_v0.4/` | 已固化的研究参考版 | Schema Router、Answer Contract、强制假设、诊断修复与 Judge |

当前正式提交基线仍是 `keen_overall v4.1`。`reference_v0.4` 尚未合并进正式提交包，后续需要通过 W2-W4 的集成和全量回归再决定哪些模块进入生产版本。

## 2. 正式提交版：keen_overall v4.1

- 模型：`anthropic/claude-opus-5.5`，通过 OpenRouter 调用
- 工具：只读 `sqlite_query`、`sqlite_peek`、`bm25_search_sqlite`
- 运行方式：每题最多多轮工具调用，最终 SQL 必须执行验证
- Checkpoint A：带 3 个 BIRD 训练示例，Dev EX **83.51**
- Checkpoint B：无额外示例，Dev EX **81.94**
- 两个 Checkpoint 的主体 Prompt、工具和限制相同，提交时通过 `--checkpoint A/B` 切换
- 1534 题 Dev 的运行时间约 25 分钟（8 workers），成本约 $105-$112
- GPU：不需要；仅需 CPU 和 OpenRouter API

## 3. 多轮优化版：keen_overall_v2_1

- 基座：由 `keen_overall v4.1` 复制，不替换原版单条多轮工具闭环
- 当前评测模型：DeepSeek Flash（`deepseek-flash`，Anthropic Messages 直连）
- 当前评测集：BIRD Mini-Dev 1024 SQLite 完整 500 题
- **当前严格结果准确率：400/500（80.00%）**，相对旧 v2 的 382/500 净增 **18** 题
- 配对变化：两版都正确 359、回补 41、回退 23、都错误 77；两轮分别调用 API，包含生成波动
- 机制：Answer Contract → 独立结构化规划（截断时以更大预算重试）→ 原版工具轨迹 → 提交前只读执行与确定性检查 → 问题作为新 observation 回传同一轨迹；旧后置 LLM 审计默认关闭
- 机制统计：规划可用从 432/500 提升到 **498/500**；大预算规划重试 84 次、成功 80 次；500 题状态为 499 ok、1 fallback
- 提交前检查：4 题触发、共 6 次重试，触发题回补 0、回退 0；尚无独立得分收益证据，下一轮需做开关消融
- 成本：API 调用 2,818→2,499；估算费用约 ¥21.91–43.81→¥17.84–35.67，平均下降约 18.6%
- 完整成绩见 `keen_overall_v2_1/CURRENT_SCORE.md`；方法来源、验证与保留结论见 `keen_overall_v2_1/OPTIMIZATION_LOG.md`

## 4. 研究参考版：v0.4-contract

已固化的新增机制：

1. **有界 Expanded Schema**：额外表最多 3 张；桥接路径最多 2 条边，优先共享父表。
2. **Answer Contract**：基数、yes/no、NULL 策略、稳定 tie-break、实体粒度、姓名前缀。
3. **强制语义分叉**：按歧义组生成不同字段假设，最多 6 条强制候选。
4. **字面量与领域值假设**：first-name 前缀/整词；直接从 M-Schema 的 Observed Domain 匹配题面谓词。
5. **执行诊断与受控修复**：行数、yes/no、NULL 过滤和 tie-break 诊断；确定性 NULL 变体和最多 2 次契约修复。
6. **结果簇去重与统一 Judge**：按执行结果聚类，Judge 只看结果簇代表；推理过程不使用 gold。

## 5. v0.4 当前实测结果

### 10 题开发集（清理版 Dev1106）

两轮连续复跑结果逐题一致：

- 任一候选正确：**9/10**
- 最终 Judge 正确：**9/10**
- 唯一未命中：Dev 908（原始 Dev 与清理版 gold 在度量来源和输出列顺序上冲突）

### 剩余 265 题（275 道基线错题剔除 10 题）

| 指标 | 原始 Dev gold | 清理版 Dev1106 |
|---|---:|---:|
| 有效题数 | 265 | 226（39 题无清理版 gold） |
| 任一候选正确 | 80/265（30.19%） | 110/226（48.67%） |
| 最终 Judge 正确 | 43/265（16.23%） | 76/226（33.63%） |
| 候选上限被 Judge 丢弃 | 37 题 | 34 题 |
| 平均候选数 | 5.38 条/题 | 同左 |
| 候选执行成功 | 1423/1425（99.86%） | 同左 |
| 总成本 | $54.54（约 $0.206/题） | 同左 |

### 当前主要瓶颈

- **Judge / 选择器误杀**：候选池有 80 个原始 Dev 正确答案，但最终只选中 43 个；清理版是 110 选 76。
- **Repair / NULL 覆盖需要门控**：265 题中 `contract_repair` 被 Judge 选中 8 次、NULL 变体选中 1 次，合计 9 次但最终 0 次正确。后续不能默认覆盖 Expanded。
- **Dev 908 的 gold 冲突**：原始 Dev 与清理版 gold 对 `lapTimes.lap` 和输出列顺序要求不同，不适合写题目级硬编码。
- **v0.4 尚未集成正式 Agent**：v0.4 目前使用预计算 M-Schema 做批量试验；正式 `keen_overall` 拥有多轮 `sqlite_query / peek / bm25` 工具循环，二者尚未合并。

## 6. 后续判断标准

- 选择器必须在冻结候选池上先证明净收益，再看全量 Dev/held-out/mutation。
- 修复候选只有在覆盖准确率提升时才允许覆盖 Expanded。
- Conservative 版本不得相对正式基线明显退化。
- Aggressive 版本必须同时通过全量 Dev、held-out、mutation、成本和异常率检查。
- 任何收益只出现在单一 Dev 子集或题目级规则的改动，不进入正式提交。
