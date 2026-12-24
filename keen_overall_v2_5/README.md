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
| **v2.5** | **427/500（85.40%）** |

v2.5相对v2.4：423题共同正确、回补4、回退0、73题共同错误，净增4。全量共替换13题，最终11题正确；回补题为Q93、Q182、Q267、Q481。

50道v2.4错题小样本：回补4/50；Spec SQL Agent新SQL独立正确18/48。30道v2.4正确题对照：零改选、30/30保持正确。

工程限制：477/500规约/求解成功，22题规约JSON截断、1题求解JSON失败；失败时保留v2.4，不影响已正确结果，但限制覆盖。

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
