# keen_overall v2.4

v2.4是在v2.3冻结首解重排架构上的P1/P2增强版：不重跑v2.2首轨迹，只对冻结候选生成、执行和确定性选择。

## 新增

### P1：结构化差异特征

在v2.3合同/画像评分基础上新增：

- 题面计数名词→候选`COUNT(DISTINCT)`实体键；
- 排他量词→`NOT EXISTS/EXCEPT/LEFT JOIN ... IS NULL`；
- 明确平局→返回全部并列；
- 递归拆分列表与`instr/having`语义；
- 百分比/比例输出与阈值单位换算；
- as-of最新快照；
- 驱动记录LEFT JOIN保留；
- 计数名词键、存储total/size、completed-years age、canonical card grouping、组合值先按实体去重、all-entity分子、同次检验记录、偿还未结清日期语义等差分特征。

### P2：五类对比候选

同模型每风险题一次生成：

1. `contrast_grain`
2. `contrast_missing`
3. `contrast_contract`
4. `contrast_quantifier`（only/all/no other、tie、per-entity zero、EXISTS/NOT EXISTS）
5. `contrast_temporal_unit`（as-of、local time/date、percent/fraction、stored total、输出类型）

仍不使用自由LLM Judge；候选必须可执行、无新增硬违规且确定性得分严格更高才覆盖冻结首解。

## 结果

- v2.2：417/500（83.40%）
- v2.3：419/500（83.80%）
- **v2.4：423/500（84.60%）**
- 相对v2.3：回补10、误改6、净增4；改选55题，最终41题正确。
- 30道v2.3错题小样本：回补7/30；30道v2.3正确题对照：30/30保持正确。
- 增量调用500次，估算增量费用¥19.19–38.38。

当前尚未达到90分（450），差27题。下一步仍需扩大可验证差异特征的覆盖率并扩大正确候选覆盖。

## 使用

```bash
export DEEPSEEK_API_KEY="your-key"
python -I keen_overall_v2_4/rerank.py \
  --questions /path/to/mini_dev.json \
  --base-results /path/to/v2.3/results.jsonl \
  --db-root /path/to/dev_databases \
  --schema-dir /path/to/mschema \
  --out work/v2_4_rerank \
  --workers 20
```
