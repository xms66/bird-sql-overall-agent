# keen_overall v2.2

v2.2 是按 P1/P2/P3 对 v2.1 的语义增强版，固定 DeepSeek Flash，目标是提高聚合粒度、缺失值/条件语义和受控二解裁决能力。它在原多轮工具循环上加四层：

1. **结构化计划增强**
   - 规划必须给出实体粒度和 COUNT/DISTINCT/分母、join fan-out。
   - 明确 NULL、0、负数、空串和占位符的已知/缺失语义。
   - 输出实体默认使用自然语言名称；ID 只用于 join、去重和 tie-break。
   - 区分“different/how many X”的计数单位、预存 total/size、每实体无子行应为0。
   - translation/rules text/真实 publisher/具体 partner account 等内容或标识存在语义。

2. **提交前数据库证据**
   - 缓存列级画像：NULL、空串、数值0、负数、正数、占位符、distinct。
   - 零值共现簇：同表多个数值列零值高度共现时，作为缺失哨兵的统计证据。
   - 只对内容为空/占位符、明确零值缺失、COUNT空串等高风险冲突回传当前轨迹；普通正确题不增加反馈。

3. **三路对比第二解**
   - 只对带风险标签的题调用同一 DeepSeek 生成独立候选。
   - `contrast_grain`：换实体粒度/去重/分母假设。
   - `contrast_missing`：换 NULL/0/空串/占位符与条件边界假设。
   - `contrast_contract`：换名称/度量/LEFT-INNER join/遗漏桥接表假设。
   - 候选必须实际执行；结果与首解相同则保留首解，不调用裁决。
   - P3当前为实验开关 `--v2-second-pass`，默认关闭。全量监控证明自由裁决净伤害，最终版只启用P1和原轨迹检查。

4. **规则与同模型裁决**
   - 只有两条 SQL 都可执行且结果集合不同时才裁决。
   - 给裁决器 Question/Evidence/Answer Contract/Plan/Full M-Schema、列画像、零值簇、fan-out、两条 SQL 和结果摘要。
   - 高精度合同/数据规则优先，其余由保守同模型裁决，默认 KEEP。

## 当前验证

固定30道 v2.1 错题上，最终P1-only版本回补 **14/30（46.7%）**。P3版本最高12/30，裁决净伤害，因此默认关闭。30道v2.1正确题对照中，v2.2为25/30、v2.1复跑同为25/30。

最终全量500题：**417/500（83.40%）**，相对v2.1为回补47、回退30、净增17（p≈0.068）。未达到90分目标，差33题；成本约增加46%。最终结果高于公开Data Analysis Agent的79%，仍低于同模型Kestrel-SQL的88.2%。

## 命令

```bash
export DEEPSEEK_API_KEY="your-key"
python -I keen_overall_v2_2/run.py run \
  --api-format deepseek_anthropic \
  --model deepseek-flash \
  --checkpoint B \
  --questions /path/to/mini_dev.json \
  --db-root /path/to/dev_databases \
  --schema-dir /path/to/mschema \
  --out work/run_v2_2
```

消融参数：`--no-v2-grain-probes`、`--no-v2-missing-probes`、`--v2-second-pass`、`--no-v2-inloop-verify`、`--v2-plan-retries 0`。

详见 [优化记录](OPTIMIZATION_LOG.md)。
