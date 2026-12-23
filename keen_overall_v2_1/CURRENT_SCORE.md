# keen_overall v2.1 当前成绩

更新日期：2026-12-23

模型：DeepSeek Flash（`deepseek-flash`，Anthropic Messages 直连）

数据集：BIRD Mini-Dev 1024 SQLite，完整 500 题

口径：strict EX 结果集合一致

## 总分

| 系统 | 正确数 | strict EX |
|---|---:|---:|
| v2 | 382/500 | 76.40% |
| **v2.1** | **400/500** | **80.00%** |

## 配对变化

| 项目 | 题数 |
|---|---:|
| 两版都正确 | 359 |
| v2 错、v2.1 对（回补） | 41 |
| v2 对、v2.1 错（回退） | 23 |
| 两版都错 | 77 |

净增 `41 - 23 = 18` 题。两轮是两次 API 运行，41/23 中包含模型生成波动。

## 机制统计

| 指标 | v2 | v2.1 |
|---|---:|---:|
| 正常完成 | 499 ok，1 fallback | 499 ok，1 fallback |
| 可用规划 | 432/500 | **498/500** |
| 规划重试 | 无 | 84 次尝试，80 次成功 |
| 后置 LLM 审计触发/替换 | 485 / 13 | 默认关闭 |
| 提交前检查触发 | 无 | 4 题触发，6 次重试；回补 0、回退 0 |
| API 调用 | 2818 | **2499** |
| 估算费用（空闲–高峰） | ¥21.91–43.81 | **¥17.84–35.67** |

## v2.1 剩余失败分层

| 类别 | 数量 |
|---|---:|
| aggregation_or_grain | 44 |
| output_contract_or_format | 26 |
| gold_or_question_ambiguity | 17 |
| schema_or_join | 11 |
| numeric_precision_or_gold | 2 |

完整依据见 [OPTIMIZATION_LOG.md](OPTIMIZATION_LOG.md)、[500 题结果报告](experiments/RESULTS_v2_1_DeepSeek_MiniDev500_20261223.md) 与 [成绩/数据质量复核](experiments/EVALUATION_AND_DATA_QUALITY_20261223.md)。
