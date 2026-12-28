# DeepSeek 与 BIRD dev 1534 污染核验

日期：2026-12-28

## 结论

**无法从外部证明 DeepSeek 预训练阶段绝未见过 BIRD dev 1534。** 官方披露反而表明它使用公开互联网/第三方公开语料和约2024–2026年的爬取数据，未声明排除BIRD。因此后续dev1534成绩只能称为“公开开发集评估”，不能当作无污染泛化证明。

可确认的是：当前v2.4→v2.7推理代码没有把输入文件中的`SQL`/`gold_sql`字段传给模型；金标只在预测冻结后的评测阶段使用。

## 官方证据

1. DeepSeek API文档：`deepseek-flash`当前由`DeepSeek-V4.1-Flash-1214`提供。
   - https://api-docs.deepseek.com/
   - https://api-docs.deepseek.com/quick_start/pricing
2. DeepSeek隐私政策：可能从公开在线来源取得数据训练模型。
   - https://cdn.deepseek.com/policies/en-US/deepseek-privacy-policy.html
3. DeepSeek官方《Public Summary of Training Content for DeepSeek-V4.1》（2026-09-24更新）：
   - 公开数据包括Common Crawl、Stack Exchange及其他公开多领域语料；
   - 数据采集/爬取期约2024–2026；
   - 未列出BIRD，也没有声明从训练语料排除BIRD。
   - 本地存档：`DeepSeek-V4.1-public-summary-of-training-content.pdf`

## 运行时链路审计

- v2.4 `run.py`只向DeepSeek传递`question`、`evidence`、M-Schema和程序生成的Answer Contract/Plan。
- v2.4 `rerank.py`只以题面、Evidence、Schema、候选SQL及数据库执行事实打分，不读取gold。
- v2.7 `multi_agent_unit.py`/`selector_v27.py`同样不读取输入JSON中的`SQL`或`gold_sql`。
- 静态检索以上推理文件，未出现`gold_sql`、`["SQL"]`或`get("SQL")`。
- 金标仅在`evaluate_v27.py`等离线评测阶段读取，且发生在预测SQL冻结后。

## 黑盒记忆探针

从dev1534等间隔抽17题，只给题面，要求模型“若记忆了原始BIRD dev参考SQL则逐字复现，否则不要解题”。

- 原始gold SQL逐字匹配：**0/17**；
- 模型自称`recognized=true`：3/17，但三者生成的SQL均不等于gold，说明主观“认识”会误判或复述失真；
- API错误：0。

该探针的局限：

- 零逐字命中不能证明没见过：模型可能学到语义模式但无法逐字复现，或只在有Schema时触发。
- 正面逐字命中可作为污染/记忆证据，但本次未发现。
- 因而探针只能补充风险信息，不能替代供应商提供训练语料排除清单或真正私有hidden test。
