# keen_overall v2.1

v2.1 是在 v2 基础上迭代的 DeepSeek 做题 Agent。它保留 v2 的结构化规划、Answer Contract 和原版多轮工具循环，把“最终提交后请第二个 LLM 审计”改为“提交前做确定性检查，并把数据库证据回传当前 Agent”。

## 当前成绩

DeepSeek Flash 在 BIRD Mini-Dev 1024 SQLite 完整 500 题上：

| 版本 | strict EX |
|---|---:|
| v2 | 382/500（76.40%） |
| **v2.1** | **400/500（80.00%）** |

配对变化为 41 道回补、23 道回退、359 道共同正确、77 道共同错误，净增 18 题。两轮是分别调用 API 的运行，变化中包含生成波动，不能把 41 道回补全部归因于单一优化项。

## 做题流程

```text
Question + Evidence + Full M-Schema
  -> 规则生成 Answer Contract
  -> 独立结构化规划；JSON 截断时以更大预算重试 1 次
  -> 原版单轨迹多轮工具调用
       sqlite_query / sqlite_peek / bm25_search_sqlite
  -> Agent 提议 final_answer
  -> 只读执行 SQL + 确定性检查
       执行错误、输出行数/格式、并列排序、空结果条件冲突等
  -> 发现问题：把客观证据作为新的 observation 回传同一轨迹
       当前 Agent 可继续查库、修改 SQL 并重新提交，最多反馈 2 次
  -> 输出最终 SQL
       （旧的后置 LLM 审计默认关闭，可用 --v2-audit 做消融）
```

推理阶段不读取 gold；gold 只用于离线评测。计划中的字面量、连接放大、数值分布和 Schema 桥接探针只作为数据库事实提示，不直接替模型改写 SQL。

## 快速开始

```bash
export DEEPSEEK_API_KEY="your-key"

python -I keen_overall_v2_1/run.py run \
  --api-format deepseek_anthropic \
  --model deepseek-flash \
  --checkpoint B \
  --questions /path/to/mini_dev.json \
  --db-root /path/to/dev_databases \
  --schema-dir /path/to/mschema \
  --out work/run_v2_1
```

常用消融参数：

- `--v2-plan-retries 0`：关闭规划失败重试。
- `--no-v2-inloop-verify`：关闭提交前确定性检查和轨迹内反馈。
- `--v2-audit`：重新启用旧的后置 LLM 审计，默认关闭。

## 优化记录与实验

- [优化记录](OPTIMIZATION_LOG.md)：方法来源、改动位置、50/500 题验证和保留结论。
- [500 题结果报告](experiments/RESULTS_v2_1_DeepSeek_MiniDev500_20261223.md)。
- `experiments/wrong50/`：固定种子分层抽样 50 道原 v2 错题的逐题评测与汇总。
- `experiments/full500/`：500 题配对汇总。
- `scripts/`：抽样、评测和配对比较脚本。

v2.1 组合相对 v2 的配对净增为 18 题，但单机制归因仍需消融：规划可用从 432/500 提升至 498/500，新增可用规划的 66 题仅净增 1；提交前检查 4 道触发题均未回补/回退；同一 v2.1 在相同 50 题两次运行中有 9 题正确性翻转。下一轮应重复运行并分开关规划重试与轨迹内检查。
