# keen_overall v2.4 优化记录

更新：2026-12-24

## 起点

- v2.3冻结重排：419/500，81道错题；其中32道现有候选池含正确SQL，49道没有。
- 方向：只提升确定性选择特征的覆盖率，以及补高风险语义候选模板，不放宽自由LLM Judge。

## P1：可验证差异特征

| 特征 | 方式 | 小样本/全量 |
|---|---|---|
| 题面计数名词→COUNT DISTINCT键 | `counted_noun`从“how many/number of X”抽取，候选键名匹配 | Q320等；全量回补包括聚合类 |
| 排他量词 | only/no other/not → NOT EXISTS/anti-join | 小样本Q359/344等 |
| 显式平局 | ties→多行返回 | 最终未保留泛化加分，避免误伤正确题 |
| 列表拆分 | comma list/item + recursive/instr | 长尾控制 |
| 百分比/比例单位 | 0.18%→0.0018、ratio输出 | Q5/Q42等 |
| as-of快照 | in force/as of→date<=/ROW_NUMBER | Q176等 |
| 驱动记录保留 | same enrollment record→LEFT JOIN | Q42 |
| 存储total、年龄、canonical card、去重汇总、all-entity分子、同次检验、日期定义active | 差分规则只在候选具备且base不具备时加分 | Q79/Q134/Q288/Q464/Q467/Q481/Q436/Q206等 |

默认保留v2.3；只有候选严格更高分且无新增硬违规才替换。

## P2：五类候选

在原有grain/missing/contract外，新增：

- `contrast_quantifier`：only/all/no other、tie、per-entity zero、EXISTS/NOT EXISTS；
- `contrast_temporal_unit`：as-of、local time/date、percent/fraction、stored total、输出类型。

30道v2.3错题中，生成正确候选覆盖了13/30；新temporal_unit和quantifier策略多次出现在正确候选中。

## 结果

- v2.3：419/500（83.80%）
- v2.4：**423/500（84.60%）**
- 配对：回补10、回退6、净增4。
- 改选55题，最终41题正确。
- 小样本错题30题：7题回补；正确题30题：30/30保持正确。
- 增量调用500次；估算增量费用¥19.19–38.38。

## 反思

1. 可验证特征方向继续正向，但当前规则仍显零散，捕获10题回补同时产生6题误改，净增只有4。
2. 五路候选提高了生成覆盖，但选择器仍是主要瓶颈；下一阶段应建设候选差异特征矩阵和离线校准，而不是继续叠加局部关键词。
3. 距离90分仍差27题。继续靠手工规则难以稳定达到；需要系统化特征/选择器学习，以及对没有正确候选的错题补强首解语义模板。
