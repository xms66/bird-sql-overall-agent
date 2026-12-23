# keen_overall v2 当前成绩

更新日期：2026-12-23  
评测运行日期：2026-12-21

## 1. 当前总分

配置：`keen_overall_v2` + DeepSeek Flash（`deepseek-flash`，Anthropic Messages 直连）

数据集：BIRD Mini-Dev 1024 SQLite 完整 500 题  
评测口径：strict EX（结果集合完全一致）

| 系统 | 正确数 | strict EX |
|---|---:|---:|
| Opus 基线 Agent（Checkpoint B） | 445/500 | 89.00% |
| Opus v4 | 404/500 | 80.80% |
| **DeepSeek Agent v2** | **382/500** | **76.40%** |

当前 v2 的完整 500 题成绩为 **382/500 = 76.40%**。

> 注意：Opus 基线与 DeepSeek v2 使用的是不同模型，跨模型的 12.60 个百分点差异不能全部归因于 v2 架构本身。同模型对照见下方 55 题子集。

## 2. 同模型与子集结果

- Mini-Dev 500 中 Opus 基线做错的 55 题：DeepSeek v2 为 **29/55**，DeepSeek 原版 v1 为 **25/55**，同模型净增 **4 题**；
- 55 题中两边都正确 20，仅 v2 正确 9，仅 v1 正确 5，两边都错误 21；
- 10 道基线错题开发集：DeepSeek v2 为 **9/10**，DeepSeek v1 为 **5/10**。

55 题子集和 10 题样本说明 v2 在相同 DeepSeek 模型下有增益；但它们不是完整 500 题的 v1/v2 对照。

## 3. v2 机制统计（完整 500 题）

| 指标 | 数量 |
|---|---:|
| 已完成 | 500/500 |
| 规划成功 | 432/500 |
| 规划失败后降级继续 | 68/500 |
| 风险审计触发 | 485/500 |
| 审计接受替换 | 13/500 |
| 任务完成状态 | 499 ok，1 fallback，无未完成 API 错误 |

有效增益主要来自 **预规划 + Answer Contract 注入原版工具循环**；独立审计目前是保守安全层，不是主要收益来源。

## 4. 失败分层

| 类别 | 数量 |
|---|---:|
| correct | 382 |
| aggregation_or_grain | 52 |
| output_contract_or_format | 29 |
| gold_or_question_ambiguity | 18 |
| schema_or_join | 15 |
| numeric_precision_or_gold | 4 |

剩余主要问题是聚合粒度/去重（52）、输出契约/格式（29）和 Schema/连接（15）。

## 5. 成本

- DeepSeek API 调用：2,818 次
- 缓存未命中输入：7,097,295 tokens
- 缓存命中输入：23,094,528 tokens
- 输出：3,586,540 tokens
- 按 DeepSeek Flash 定价估算：约 **¥21.91–¥43.81**（空闲至高峰）

## 6. 结果文件

- 汇总：`minidev_full500_results/summary.json`
- 紧凑报告：`minidev_full500_results/report.md`
- 核心运行说明：`README.md`

完整的逐题原始输出和环境专用评测脚本未包含在 GitHub 仓库中。
