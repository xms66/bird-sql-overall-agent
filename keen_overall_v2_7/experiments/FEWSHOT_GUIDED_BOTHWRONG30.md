# v2.7经验Few-shot注入极简单Agent：同30题实验

日期：2026-12-29

## 一、沉淀了什么经验

从公开BIRD train的独立数据库（`social_media`、`book_publishing_company`、`movie_platform`、`retail_complains`，均不属于当前11个dev库）挑选5个可迁移模式，写入`fewshot_examples.py`并注入受约束极简单Agent：

1. **Evidence显式绑定字段优先于自然语言联想**：题面说“unique users seen”，但Evidence绑定到预计算列`Reach`，因此返回`Reach`，而不是想当然`COUNT(DISTINCT UserID)`。示例含真实查询、候选、validation、finish轨迹。
2. **一对多连接后按目标实体去重**：问“多少出版社”，一个出版社可有多本符合价格条件的书，应`COUNT(DISTINCT publisher_id)`而不是数连接后的书名行。
3. **百分比分母是同一目标观察总体**：先按电影过滤rating记录，再对同一rating行集计算分子/分母、REAL除法*100，不提前去重。
4. **题面要求分开的存储字段保持分开输出**：full name由first/middle/last组成时返回三列，不拼接成一个字符串、不加未要求的ID。
5. **极值题按真实度量列排序，只返回所问属性**：`ORDER BY critic_likes DESC LIMIT 1`返回`movie_title`，不额外带度量列。

注入方式仅在system prompt后加入一轮few-shot说明/助手确认，再进入真实问题；仍使用完整M-Schema、同一受约束极简单Agent循环、同一DeepSeek模型与预算。

## 二、同30题结果

| 指标 | 极简基线 | 受约束极简单 | **受约束+few-shot** | forge_v3 |
|---|---:|---:|---:|---:|
| 候选池oracle | 4/30 | 5/30 | **5/30** | 10/30 |
| 自动最终SQL正确 | 4/30 | 5/30 | **5/30** | 6/30 |
| 首版候选严格正确 | 3 | 4 | **5** | 不适用 |
| 候选总数/可执行 | 40/38 | 40/40 | **37/37** | 90/90 |
| 平均候选/题 | 1.33 | 1.33 | **1.23** | 3.0 |
| 修订后新增正确 | Q1080 | Q741 | **无** | 多分支覆盖 |
| API调用 | 154 | 227 | **227** | 147 |
| 输出token | 7.82万 | 18.07万 | **16.82万** | 108.17万 |

few-shot正确题号：`807, 983, 1020, 1375, 1457`。

与受约束无few-shot的`741,807,1080,1375,1457`相比：

- **新增Q983、Q1020**；
- **丢失Q741、Q1080**；
- 总候选池/最终正确数仍5/30；
- 首版即严格正确的题从4增至5，但修订新增正确从1降至0；few-shot把一些正确从“后改对”前移到“首版对”，也带来了反方向的先验偏差。

## 三、逐题机制

### Few-shot有效：最小输出投影

- **Q983**：无few-shot版首版返回`constructor, introduction_website, total_points`三列；few-shot版直接只返回Evidence要求的`constructors.url`，命中金标。它对应示例5“只返回所问属性、不要额外度量列”。
- **Q1020**：无few-shot版返回`player_name, player_api_id`两列；题面只要求API ID。few-shot版直接返回`player_api_id`单列，命中金标。

这两题说明few-shot确实把“精确输出合同”的经验迁移到了新库。

### Few-shot反作用：把示例规则当模板

- **Q741**：few-shot版按`hero_id`分组，找到Spectre并直接验证确认；金标按`superhero_name`分组，把同名Captain Marvel的多条记录合并后成为最大。无few-shot版经过多轮查询与修订，C3改成按name分组后正确。few-shot让模型更早自信停止，却没有提示“同名实体是否合并”的相反风险。
- **Q1080**：题面问“how many players”，few-shot模式2“count entities with DISTINCT”使模型首版用`COUNT(DISTINCT player_api_id)`；但金标计的是符合条件的`Player_Attributes`快照行数`COUNT(*)`。无few-shot版首版恰好按行数正确。说明few-shot中的去重经验被过度泛化，压过了本题按标注者单位计数的可能。

结论不是few-shot完全无效，而是**单侧正例会放大某种标注先验**：它能教模型“少输出辅助列”，也容易教模型“凡问实体必须DISTINCT”，在BIRD混合口径里造成迁移偏差。

## 四、成本与运行稳定性

- 总成功模型调用仍为227次；输出token16.82万，比无few-shot18.07万略低，因为few-shot版平均轮次6.87 vs 7.23、候选37 vs40。
- 输入计费口径（未缓存prompt token + 缓存读取）为24.32万 + 240.56万 = **264.88万**，无few-shot为33.17万 + 203.79万 =236.95万；few-shot增加约11.8%输入token。额外成本主要来自长few-shot前缀每次被重复携带。
- 观测到多次DeepSeek上游`IncompleteRead`/空响应；Q1020/Q1271等耗时914/684秒主要包含网络等待与重试，因此本轮端到端耗时不适合直接归因于few-shot提示，最终已完成30/30并剔除失败重跑。
- 30次validation中29次实际执行并全部判无需修订；Q431耗尽12轮未执行validation，使用最后未验证候选。

## 五、判断与下一步

1. Few-shot对**输出列数/最小投影**是有效的，Q983/Q1020是明确证据。
2. Few-shot对**连接粒度、计数分母、同名实体合并**等双向约定不稳定，容易从“经验”变成“模板偏置”；正例无法覆盖相反情形。
3. 因总数没有提升、输入成本上升且出现Q741/Q1080回退，当前5条few-shot不应直接用于生产，也不值得继续盲加更多同向例子。
4. 更合理的后续：把few-shot压缩成少量**成对对照样例**（同一模式正反例：何时DISTINCT、何时按行计数；何时合并同名、何时按实体ID）只用于输出合同提示；核心候选覆盖仍由少量歧义分支和独立选择承担。

产物：`fewshot_examples.py`、`guided_dynamic_agent.py --fewshot`、`experiments/fewshot_guided_bothwrong30/`。本实验不改变生产v2.7完整dev成绩961/1534。
