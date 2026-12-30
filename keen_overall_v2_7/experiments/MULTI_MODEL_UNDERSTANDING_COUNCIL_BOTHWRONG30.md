# forge_v3 多模型题意议会：同30题对照实验

日期：2026-12-30

## 一、设计

在forge_v3的Explore/Adjudicate之前加入三模型题意议会，动态数据库探针、分支Solver、Validator全部保留：

1. **DeepSeek Flash high — 主审问者**
   - 拆解输出交付物/表达形式、实体粒度、驱动总体/连接、过滤/量词、聚合分母、时间、NULL/哨兵、并列/LIMIT；
   - 区分Question/Evidence明确要求与真实歧义；
   - 对每个歧义提出具体“追问”，给出可检验SQL选项和数据库如何作答。
2. **GPT-6.1 Sol — 反方审查/反问者**
   - 不接受主审假设，攻击输出合同、行粒度、连接、分母、DISTINCT、时间边界、未覆盖条件；
   - 提出反事实问题：“如果题意实际是X，结果是否会改变、如何用数据库验证？”
   - 回答主审的澄清问题中哪些已由Evidence确定、哪些必须做数据探针。
3. **Gemini 4 Neon — 题意裁决者**
   - 综合主审/反方意见，形成最终Understanding Dossier：
     task restatement、requested deliverables、confirmed requirements、被否决假设、
     unresolved ambiguities+options+recommended DB checks、Evidence bindings/formulas、
     must_verify、out_of_scope_traps。
   - Dossier作为Explore/Adjudicate强先验，但不是锁定合同：真实探针仍可推翻。

实现：`understanding_council.py`；forge入口：`candidate_forge_v3.py --multi-understanding`。

三模型调用均使用完整JSON校验。烟测发现Gemini 4 Neon在4K输出预算下会截断综合JSON，旧解析会误取嵌套字段；因此综合预算提升至8K，并强制完整顶层JSON，截断时改用DeepSeek+GPT两方完整输出的规范fallback。最终30题无fallback、无解析失败。

## 二、同30题结果

| 指标 | 原forge_v3 | **forge_v3+多模型题意议会** |
|---|---:|---:|
| 目标样本 | 30 | 30 |
| 最终`status=ok` | 30 | **30** |
| 原v2.7 | 0/30 | 0/30 |
| **候选池oracle** | **10/30** | **12/30（40.0%）** |
| **自动最终SQL正确** | **6/30** | **7/30（23.3%）** |
| 最终候选可执行 | 90/90 | **91/91** |
| 平均分支数 | 3.0 | 3.03 |
| 至少产生一个不同于旧SQL的结果 | 27/30 | 27/30 |

### 候选池新增/损失

- 新增覆盖：**Q63、Q431**；
- 损失覆盖：无（原10题全部保留）；
- 候选池oracle：10→12，净增2（相对+20%）。

### 自动选择新增/回退

- 新增选对：**Q983、Q1338**；
- 新回退：**Q1457**；
- 最终正确：6→7，净增1。

Q63正确分支B3、Q431正确分支B2仍未自动选中，说明议会提升候选覆盖后，分支selector仍是独立瓶颈。

## 三、议会做对了什么

### 1. 把“题目实际要交付什么”提前问清楚

- Q983：主审与反方明确指出题面只要求introduction website，prior SQL多带constructor name是失败风险；Gemini裁决把`constructors.url`单列列为主选项，Dossier直接压缩为单分支，最终一次选对。原forge_v3候选池有正确B0，但自动选了错误B1。
- Q1338：议会对每个expense是否approved、应返回逐项记录还是单一yes/no提出反问，最终分支B0被Validator选中，自动从错变对。
- Q63：议会追问“full name是否应拆开”“行政人员是否含第2/3槽”等；分支池覆盖到正确B3（原始字段分列），候选池新增。

### 2. 通过反事实问题扩大未决解释

Q431原forge_v3未覆盖正确解释；GPT反方对`isForeignOnly`否定、translation表与foreign_data表、set ID等口径进行反问，DeepSeek/Gemini保留多个分支，正确分支B2进入候选池。

### 3. 澄清后减少无效后续取证

下游forge阶段token明显减少：

- Reconcile触发题：11→7；
- 第二轮探针：26→17；
- Solve/Validate输入context显著缩短。

Dossier一旦把题意说清，后续Agent不再需要反复生成大量假设/探针。

## 四、议会带来的新风险

### Q1457回退：错误共识会污染整个解题链

题面要求full name和phone，Evidence明确full name=first_name,last_name。原forge_v3保留分开列B1并选对；加议事后，Dossier把full_name解释成拼接字符串，生成B1/B3为`first_name || ' ' || last_name`，最终仍选B1却变成错误列。正确分支B0/B2仍在候选池，但selector被议会有偏Dossier影响。

说明多模型不是自动真理：

- 三个模型可能共同把自然语言中的“full name”理解成拼接字符串，覆盖Evidence的存储列约定；
- Dossier作为Explore/Adjudicate强先验时，可能把错误解释传播到全部下游阶段；
- 议会应输出“需保留的反方观点”并强制后续分支保留，而不只是给一个综合结论。

## 五、成本与延迟

| 指标 | 原forge_v3 | 加议会 |
|---|---:|---:|
| API调用 | 147 | **227** |
| Prompt token | 1,260,430 | **1,429,804** |
| Completion token | 1,081,670 | **1,222,410** |
| Cache读取 | 173,183 | **639,616** |
| Prompt+Completion合计 | 234.2万 | **265.2万（+13.2%）** |
| 单题耗时中位 | 134.7秒 | **240.7秒** |
| 单题均值 | 170.5秒 | **243.9秒** |

题意议会自身：

- 阶段耗时均值约100.5秒/题（范围73–140秒）；
- DeepSeek主审：117,864 prompt +109,105 completion；
- GPT-6.1 Sol反方：198,021 prompt +40,427 completion，OpenRouter费用 **$0.899/30题**；
- Gemini 4 Neon裁决：271,147 prompt +164,640 completion（其中大量隐藏reasoning token），费用 **$3.283/30题**；
- OpenRouter合计约 **$4.18/30题**，平均$0.139/题；DeepSeek token另计。

值得注意的是：议会新增约90万token，但下游Explore/Adjudicate/Solve/Validate/Reconcile因Dossier澄清减少约59万token（-25%），所以总token只增加13%。即“前置多想”部分替换了“后面乱探”，但当前净成本仍更高。

## 六、结论

1. **加强多模型题意理解确实有价值**：候选池10→12，自动6→7；新增Q63/Q431覆盖、Q983/Q1338选中，说明追问/反问能发现单模型遗漏的交付物、连接和解释。
2. **收益中等但真实**：+2 candidates / +1 selected，不是数量级提升；不能替代selector和候选分支机制。
3. **错误共识风险必须控制**：Q1457说明议会不能作为不可推翻的锁定合同；Dossier应是提示，并保留反方备选，Validator仍需按Question+Evidence独立核验。
4. **成本需要按题路由**：完整议会每题多约100秒、总token+13%、OpenRouter约$4.18/30题。生产化应只对长Schema、低置信度、历史分歧大或高成本错误题启用；简单明确题直接走单模型。
5. 目前为独立研究路径，不并入生产v2.7，不改变完整dev961/1534。

产物：`understanding_council.py`、`candidate_forge_v3.py --multi-understanding`、`experiments/council_bothwrong30/`。
