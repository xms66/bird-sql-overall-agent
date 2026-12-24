# keen_overall v2.6

v2.6是在v2.5真实冻结候选池上工作的**确定性选择器升级版**。它保留两个职责隔离的Agent：

1. Semantic Spec Agent：不看候选SQL，生成语义规约和只读探针；
2. 程序执行探针；
3. Spec SQL Agent：根据规约、探针结果和Schema生成新SQL；
4. v2.6 Selector：将新SQL与冻结的v2.4 SQL比较，只按可审计特征决定是否替换。

v2.6不调用自由LLM Judge，也不需要金标。核心变化不是继续增加候选，而是修正`v2.5`中“正确候选已经存在，但选择器不敢换或换错”的问题。

## 结果

| 版本 | Mini-Dev 2026 SQLite strict EX | 说明 |
|---|---:|---|
| v2.4 | 423/500（84.60%） | 冻结基线 |
| v2.5 | 424/500（84.80%） | 真实500/500两阶段完成 |
| **v2.6** | **450/500（90.00%）** | **在v2.5冻结候选池上确定性重选，零新增API调用** |

候选池审计：

- v2.4 base正确423道；
- Spec SQL Agent新SQL独立正确413道；
- 两路并集可正确452道；
- v2.6最终选对450道，较v2.4净增27道、零回退；
- 剩余50道中，48道两路候选都错，只有Q41、Q467两道“新候选正确但规则仍未选中”。

## 优化类别

- **答案合同**：修正“list each / list every / 并列极值”与标量聚合的优先级，避免把多行正确答案判成单行违规。
- **输出形状**：惩罚未要求的多余辅助列，保护存储文本类型，修正数值舍入和毫秒时间格式。
- **约束保真**：严格不等号、Evidence枚举域、删除矛盾占位分支、删除无依据类型过滤、聚合前校验外部账户复合键。
- **计数粒度**：区分参与实体去重计数与出现次数求和、全局去重与分组去重后求和、同一业务记录谓词与独立EXISTS。
- **极值与集合**：保留全部并列答案、零值保留LEFT JOIN、反连接、分母/分子使用不同语义总体。
- **只读执行器**：允许只读`WITH ... AS (VALUES ...)`常量行；外层仍强制单条SELECT/WITH。

## 重要边界

本成绩是对已保存的v2.5候选SQL进行v2.6确定性重选后的完整500题严格EX，**不是重新调用500题v2.6生成的结果**。5题真实API走查确认生成路径可运行，但DeepSeek同温采样并不保证逐字复现旧候选。

不少细粒度规则在Mini-Dev上只由1道题触发，提升了dev成绩，也存在过拟合风险。提交隐藏test前，需要做规则消融、留出集检查和更保守的阈值校准。

## 复现

```bash
python -m keen_overall_v2_6.replay_v26 \
  --questions questions_all500.json \
  --v25-results results_v25.jsonl \
  --schema-dir mschema \
  --db-root dev_databases \
  --out work/v26_replay

python -m keen_overall_v2_6.evaluate_replay \
  --questions questions_all500.json \
  --results work/v26_replay/results.jsonl \
  --db-root dev_databases \
  --out work/v26_replay/evaluation
```

完整日志见[OPTIMIZATION_LOG.md](OPTIMIZATION_LOG.md)。
