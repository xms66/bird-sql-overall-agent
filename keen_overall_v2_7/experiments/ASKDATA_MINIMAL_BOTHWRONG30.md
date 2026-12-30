# AskData论文方法在极简Agent上的实现与30题结果

日期：2026-12-30

论文来源：Vladislav Shkapenyuk et al., *Automatic Metadata Extraction for Text-to-SQL*（AskData，BIRD榜单提交方法）。

## 一、论文主方法与实现

AskData榜单提交主线包括：数据库profiling元数据、LLM字段摘要、基于SQL生成的Schema Linking、train相似few-shot、多个SQL候选、SQLglot/坏构造检查修复、执行结果集多数投票。测试库没有query log，论文榜单提交也主要使用profiling alone，因此本实验不引入query log/SQL-to-text。

实现：`askdata_minimal_agent.py`。

| AskData组件 | 本实验实现 |
|---|---|
| Profiling元数据与字段摘要 | 复用已生成的M-Schema作为**fused field profiles**：包含schema描述、NULL/distinct/min/max/domain/top/range观测统计。派生minimal/observed-maximal/full三种字段上下文，未重新用LLM对每库逐字段生成摘要 |
| Focused Schema | 根据题面/Evidence与字段名、描述、已知值域匹配打分，取top字段，尽量保留召回 |
| 五种Schema/Profile变体生成SQL | focused-minimal、focused-maximal、full-minimal、full-maximal、focused-full各生成一条SQL |
| 字面量索引与Schema Linking修正 | 从SQL提取引用字段与字符串literal；在字段值索引中寻找包含literal的字段；若不在当前引用字段中，加入候选字段并让LLM修订SQL，最多2轮。用M-Schema已知Domain/Top/Examples做精确索引，未用近似LSH |
| 字段并集 | 合并五路变体（含literal修订）SQL引用字段作为linked schema；少于10字段时补focused字段 |
| Train相似few-shot | 对BIRD train 11,358题规则literal/number masking，TF-IDF余弦检索top8并附SQL；用规则masking近似论文LLM masking+vector retrieval |
| 多候选 | 在linked schema full profile上生成3个候选；每题确定随机种子打乱字段顺序制造变体 |
| SQL验证与修复 | sqlglot解析+真实SQLite只读执行；检查nullable ascending/min排NULL、nested min/max子查询、投影字符串拼接等坏构造，最多3次修复 |
| 最终选择 | 候选结果转为set；至少2个一致取多数，否则确定随机选一个（与论文一致） |

生成阶段不读gold。

## 二、同一30题结果

| 指标 | **AskData-style极简** | 极简自由Agent | 受约束极简Agent | forge_v3 |
|---|---:|---:|---:|---:|
| 原v2.7 | 0/30 | 0/30 | 0/30 | 0/30 |
| 最终选择严格正确 | **3/30** | 4/30 | 5/30 | 6/30（候选池10） |
| 候选池oracle | **4/30** | 4/30 | 5/30 | **10/30** |
| 候选可执行 | **90/90** | 38/40 | 40/40 | 90/90 |

AskData候选池正确：**807、1020、1375、1457**。  
最终多数投票正确：**807、1375、1457**。

## 三、主要观察

### 1. 多候选有效，但同模型多数票会选错

- 23题三候选结果完全一致，5题2/3一致，2题三方不一致；
- 一致率很高，字段顺序随机化带来的多样性有限，候选共享同一语义误解；
- **Q1020**：C1、C3都返回`player_name, player_api_id`两列；C2只返回题目要求的`player_api_id`。C2是唯一正确候选，但C1/C3两票一致，多数投票选了错误答案。

Set-majority能筛执行分歧，不能解决同一模型对输出合同的共同偏见，甚至压过少数正确候选。

### 2. Schema Linking确实工作，但本次基线已有强metadata

- 每题linked fields：最少4、中位21.5、均值22.7、最多39；
- linked schema长度中位5,752字符、最多10,812；
- literal修订触发4题共9次调用；静态/执行修复触发6题共12次调用；
- 90/90候选可执行，无最终空SQL/解析失败；
- 但本任务给模型的是BIRD Evidence提示+已较完整的profiling M-Schema，原论文中“无hint/full schema理解不足”的空间已被现有metadata吃掉，AskData的schema/metadata收益不明显。

### 3. Train few-shot不能解决标注歧义

检索的是其他train数据库结构示例；模型可学SQL形状，但本题失败主要来自输出约定/聚合口径，train题不共享同一约定。此前few-shot实验已显示单侧正例会把模型带偏（Q741/Q1080），8例AskData式检索也可能强化通用偏好。

### 4. 静态“坏构造”修复不是语义修复

本次修复主要涉及SQL语法、nullable排序、拼接等；大部分题最终仍错在连接路径、分母、标注列或金标冲突。SQLglot能保证结构合法，不能判断“distinct玩家还是快照行数”。

## 四、成本

- 30/30 `status=ok`；
- API调用261次：150次五路linking、90次最终三候选、9次literal修订、12次纠错；
- 输入token73.56万、缓存读取5.27万；输出27.25万；
- 单题中位37.52秒、均值44.88秒、最大130.41秒。

AskData比自由极简Agent更贵，但候选池相同、最终多数投票还少1题；比forge_v3便宜很多但覆盖明显更低。

## 五、判断

1. 实现已覆盖AskData主要流程：多profile Schema Linking、literal字段修正、train retrieval、多候选、SQL验证修复、结果多数投票；但profile摘要复用M-Schema而非重新逐字段LLM生成，检索/值索引也是轻量替代。
2. 在“BIRD Evidence + profiling M-Schema + DeepSeek + 难题双错集”条件下，AskData-style方法没有超过受约束极简Agent（3 vs5最终，4 vs5候选池），远低于forge_v3多假设分支。
3. 若继续忠实追论文，可进一步引入真实LLM字段摘要、embedding检索/相似few-shot；但就现有证据，这条路线不太可能解决最核心的标注口径歧义，不建议生产集成或继续大投入。

产物：`askdata_minimal_agent.py`、`experiments/askdata_bothwrong30/`。
