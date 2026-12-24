# keen_overall v2.3

v2.3 是冻结 v2.2 首解后的**可验证重排器**，用于回答“去掉自由LLM裁决后，能否靠确定性的合同和数据库证据安全改选候选”。

## 架构

```text
冻结的v2.2最终SQL
  + Question / Evidence / Full M-Schema / Plan / Answer Contract
  -> 同一DeepSeek一次生成三路对比候选
       contrast_grain / contrast_missing / contrast_contract
  -> 每条SQL物理执行
  -> 可验证特征评分
       - 执行成功/错误
       - single-row、yes/no、tie-break、空结果等硬合同
       - 空串COUNT、缺失值/零值语义冲突
       - 内容/标识存在语义
       - 百分比阈值单位换算
       - as-of日期快照
       - 明确驱动记录保留
       - 否定属性对NULL/未知实体的包含语义
       - 显式distinct单位、预存total/size measure
  -> 只有候选得分严格更高且无新增硬违规才替换
  -> 其余全部保留v2.2首解；无自由LLM Judge
```

## 评测结果

冻结v2.2全量结果作为基线，v2.3重排500题：

- v2.2：417/500（83.40%）
- v2.3：**419/500（83.80%）**
- 回补5、回退3，净增2。
- 共改选17题，改选后7题正确；14题保留原选的正确性。
- 30道v2.2错题小样本回补4/30；30道正确题对照0题被改选。
- 增量估算费用约¥16.25–32.49。

结论：**可验证选择方向能产生正收益，但在高精度规则下召回率低，全量只净增2题；当前远未达到90分。** 自由LLM裁决应保持关闭，下一步应研究更强但仍可验证的结构/值特征。

## 使用

```bash
export DEEPSEEK_API_KEY="your-key"
python -I keen_overall_v2_3/rerank.py \
  --questions /path/to/mini_dev.json \
  --base-results /path/to/v2.2/results.jsonl \
  --db-root /path/to/dev_databases \
  --schema-dir /path/to/mschema \
  --out work/v2_3_rerank \
  --workers 20
```

可在 `--subset-file` 指定固定题号；支持 `--resume`。
