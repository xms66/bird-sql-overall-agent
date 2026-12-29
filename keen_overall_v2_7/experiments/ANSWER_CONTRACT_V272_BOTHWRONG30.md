# v2.7.2 Answer Contract First：同30题迭代结果

日期：2026-12-29

## 一、为什么做2.7.2

2.7.1逐题诊断显示：30题中29题最终SQL精确复现模型目标答案，但目标答案只有1题正确；目标错误并非全是数值算错，其中**10题是列数/答案表示不一致**：

- Q63已经查到8名管理员、学校和城市，却把first+last拼成一个字符串，金标要求4列；
- Q1375已经查对5名成员，却把first+last拼接，金标要求2列；
- Q1020已经找到正确player_api_id，却额外返回name/rating等；
- Q983已经找到Ferrari与正确URL，却额外带构造商名；
- Q1144等题也出现“输出列由模型自行添加/表示不同”。

于是2.7.2不先改数据库推理，而先解决“最终答案到底应该是什么形状”：

### 新增 Answer Contract Resolver

在Answer Agent之前增加一次独立调用，只确定答案形式、不计算值、不写SQL：

- requested outputs只包含题目真正要求交付的对象；
- Evidence把full name分解为first/last等存储字段时，保留分开列，不拼接；
- 保持原始存储表示，不额外humanize/decoded label；
- 确定标量、单行多列或行集、实体粒度、去重与并列策略；
- 记录Evidence显式字段绑定、公式与推导步骤；
- Answer Agent必须按该契约输出目标答案；若提升的source query有额外/拼接列，必须再查询成契约列；
- Realizer仍只负责精确复现目标。

入口：`answer_contract_v272.py`（调用`answer_first_v271.py --answer-contract-v272`）。

## 二、结果：1/30→3/30

| 指标 | v2.7.1 Answer-First | **v2.7.2 +Answer Contract** |
|---|---:|---:|
| 原v2.7 | 0/30 | 0/30 |
| Answer Agent产出目标 | 30/30 | 30/30 |
| **目标答案本身正确** | **1/30** | **3/30（10.0%）** |
| SQL复现目标 | 29/30 | 29/30 |
| 最终SQL正确 | 1/30 | **3/30** |
| 候选池oracle | 1/30 | **3/30** |

正确题号：

- v2.7.1：`807`；
- v2.7.2：`63, 807, 1375`。

新增修复：

- **Q63**：契约把管理员full name拆回`AdmFName1, AdmLName1`，并保留`School, City`，共4列；新查询/Realizer严格复现8行，命中金标。
- **Q1375**：契约把full name拆为`first_name, last_name`两列；5行成员答案命中金标。
- Q807保持正确。

证明：**先明确答案合同确实可以挽救“内容已对但表示/列数错”的题。**

## 三、仍未解决的目标错误

### 1. Contract Resolver本身仍有输出范围误判

- **Q1020**：题面只要求`Indicate the player's api id`，2.7.2契约却输出`player_name, player_api_id`两列；模型把“Which player...”的实体名也当作交付物。
- **Q983**：题面问“Which Italian constructor got highest point? Give its introduction website?”；契约输出`name, url`，金标只要求`url`。模型把识别实体的名称也纳入答案。
- **Q1457**：契约列正确为`first_name,last_name,phone`，但Answer Agent对“cost > AVG(cost)”的推导/查询逻辑错误，目标为空。

下一版2.7.3可专攻**交付物作用域**：`Indicate/Give/State X`通常只交付X；前置Which/Who问句用于限定对象，不一定作为输出。需用新的样本验证，避免在当前30题上逐题拟合。

### 2. 剩余大量错误是标注口径冲突，不是契约列数

- Q231模型按题面交付bond_type+是否致癌，金标只返回raw bond_type `'-'`；
- Q271模型给出yes/no，金标返回端点原子明细；
- Q1144契约只交付finishing/curve两列，金标额外附player id；
- Q1338模型给yes/no或boolean，金标逐条返回approved值；
- Q741/Q1080分别卡在“同名合并 vs ID”“distinct玩家 vs 快照行数”的标注单位；
- Q182/Q1260等在“实体去重 vs 记录行计数”上相反。

这些不能靠继续收紧输出合同解决，且不应为了当前30题硬编码方向。

### 3. 目标来源变化

- v2.7.1：executed_query 17题（1正确），explicit_answer13题（0正确）；
- v2.7.2：executed_query 24题（3正确），explicit_answer6题（0正确）。

Answer Contract使模型更多通过可执行查询构造目标，直接口算/猜rows从13降到6，方向正确；模型显式口算答案仍全部错误。

## 四、成本

- API调用：126次（v2.7.1 104次；多一次契约调用/题及少量额外查询）；
- prompt token 35.44万 + 缓存读取94.99万；输出9.95万；
- 单题中位12.47秒、均值17.08秒（v2.7.1中位7秒、均值18.3秒）；
- 新查询34条，成功33条；Realizer30次首轮全部产出SQL。

## 五、当前判断与下一步

1. 2.7.2是有效微步：目标正确1→3，新增两题均由答案表示/列契约修复，SQL仍能高保真复现。
2. 但3/30仍远低于forge_v3候选池10/30；单目标答案推理继续受标注口径与单假设限制。
3. 当前30题已经被多个版本反复使用，继续在同一批上调提示词/规则存在过拟合风险。下一版2.7.3若验证，应：
   - 先固定“交付物作用域”通用规则（不写题号/库名）；
   - 在**未参与本轮调参的独立双错样本**上验证；
   - 同时统计语义正确性人工抽检，区分模型错误与金标冲突。
4. 暂不升级2.8，不改变生产v2.7完整dev961/1534。

产物：`answer_contract_v272.py`、`experiments/answer_contract_bothwrong30/`。
