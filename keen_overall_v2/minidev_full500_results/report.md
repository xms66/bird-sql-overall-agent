# Mini-Dev 500：Agent v2 + DeepSeek 完整评测

- 完成：500/500
- Opus 基线 Agent：445/500（89.0%）
- Opus v4：404/500（80.8%）
- **DeepSeek v2：382/500（76.4%）**
- DeepSeek v2 相对 Opus 基线：-63 题；相对 Opus v4：-22 题
- 基线错55题：v2 29/55；基线对445题：v2 353/445
- 同题对基线：都正确 353，仅 v2 正确 29，仅基线正确 92，都错误 26
- 规划成功：432/500；审计触发：485/500；接受替换：13/500
- DeepSeek token：缓存未命中 7097295，缓存命中 23094528，输出 3586540；估算费用区间 ¥21.91–¥43.81

## 按难度

| 难度 | 题数 | 基线 Opus | v4 Opus | DeepSeek v2 |
|---|---:|---:|---:|---:|
| challenging | 460 | 409 | 376 | 354 |
| moderate | 32 | 29 | 22 | 20 |
| simple | 8 | 7 | 6 | 8 |

## 按数据库

| DB | 题数 | 基线 Opus | v4 Opus | DeepSeek v2 |
|---|---:|---:|---:|---:|
| california_schools | 49 | 45 | 39 | 37 |
| card_games | 69 | 62 | 53 | 49 |
| codebase_community | 31 | 27 | 25 | 27 |
| debit_card_specializing | 14 | 13 | 11 | 10 |
| european_football_2 | 31 | 26 | 28 | 22 |
| financial | 46 | 41 | 38 | 33 |
| formula_1 | 55 | 49 | 45 | 44 |
| student_club | 37 | 32 | 32 | 28 |
| superhero | 50 | 44 | 38 | 27 |
| thrombosis_prediction | 86 | 75 | 66 | 73 |
| toxicology | 32 | 31 | 29 | 32 |

## v2 失败分层

- aggregation_or_grain: 52
- correct: 382
- gold_or_question_ambiguity: 18
- numeric_precision_or_gold: 4
- output_contract_or_format: 29
- schema_or_join: 15
