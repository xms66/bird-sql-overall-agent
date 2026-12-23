# v2.2 + DeepSeek Flash：Mini-Dev 500 最终评测

日期：2026-12-23

口径：BIRD Mini-Dev 2026 SQLite 当前修订版，官方 strict EX；Agent不读取gold。

## 总分与配对

| 指标 | v2.1 | v2.2最终 |
|---|---:|---:|
| strict EX | 400/500（80.00%） | **417/500（83.40%）** |
| API调用 | 2499 | 2708 |
| 估算费用 | ¥17.84–35.67 | ¥26.02–52.04 |
| 完成状态 | 499 ok，1 fallback | 497 ok，3 fallback |

配对：370题都正确、47题回补、30题回退、53题都错，净增17。McNemar p≈0.068，差值95%区间约-0.03至+6.83pp。

## 分库变化

回补集中在superhero +15、financial +6、student_club +4、thrombosis +1、codebase +1；回退为card_games -3、european_football_2 -3、california_schools -1、debit_card -1、formula_1 -1、toxicology -1。

## 机制

- 最终版默认关闭P3自由裁决，保留 `--v2-second-pass` 实验开关。
- 原轨迹检查触发13题、15次重试；其中7道回补、1道回退，集中于missing semantics和空串计数。
- 规划可用476/500（v2.1为498），长合同增加规划失败；重试260次、成功212次。
- 最终失败分层：aggregation_or_grain 43、output_contract_or_format 21、gold_or_question_ambiguity 13、schema_or_join 3、numeric_precision_or_gold 3。

## 结论

v2.2是当前最高实测版本，但相对v2.1的+17统计上不确定、成本更高，尚未达到90分目标，差33题。建议作为候选开发版保留；正式提交仍需判断模型/Agent路线。
