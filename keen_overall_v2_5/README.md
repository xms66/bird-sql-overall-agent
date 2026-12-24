# keen_overall v2.5

v2.5是在冻结v2.4最终SQL上的两阶段、职责隔离多Agent候选生成与确定性重排版本。

## 角色与流程

```text
Question + Evidence + Full M-Schema + Answer Contract
  -> Semantic Spec Agent（不看候选SQL）
       计数单位/键/分母、JOIN驱动、量词、NULL、时间、单位、输出合同
       + 最多3-4条只读探针
  -> 代码执行探针
  -> Spec SQL Agent（只看问题、Schema、规约、探针结果）
       生成一条新的WITH/SELECT SQL
  -> 与冻结v2.4 SQL物理执行+确定性评分
       仅更高分或命中窄规则平分替换，且无新增硬违规才覆盖
```

没有自由LLM Judge。规约Agent不接收候选SQL，降低锚定；SQL Agent只依据显式规约和数据库证据求解；最终替换由可复验规则决定。

## 结果

| 版本 | strict EX |
|---|---:|
| v2.4 | 423/500（84.60%） |
| **v2.5真实500/500完成** | **424/500（84.80%）** |

v2.5相对v2.4：422题共同正确、回补2、回退1、75题共同错误，净增1。全量共替换14题，最终11题正确；回补Q93、Q182，误改Q286。

50道v2.4错题小样本：回补4/50；Spec SQL Agent新SQL独立正确18/48。30道v2.4正确题对照：零改选、30/30保持正确。

最终长程运行500/500均为`status=ok`：主批次497题成功，Q20、Q148、Q267共3题通过紧凑规约兜底补跑成功。累计1018次API调用，估算费用¥14.48–28.97。

## 使用

```bash
export DEEPSEEK_API_KEY="your-key"
python -I keen_overall_v2_5/multi_agent_unit.py \
  --questions /path/to/mini_dev.json \
  --base-results /path/to/v2.4/results.jsonl \
  --db-root /path/to/dev_databases \
  --schema-dir /path/to/mschema \
  --subset-file /path/to/indices.json \
  --out work/v2_5
```
