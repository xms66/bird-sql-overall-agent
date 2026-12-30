# keen_overall v2.7

v2.7保持与v2.6相同的两阶段DeepSeek流程和API预算：Semantic Spec Agent + 探针 + Spec SQL Agent + 确定性选择。本轮不采用自由LLM Judge，也不增加每题专用规则。

当前生产架构、模块边界、评分流程与旁路实验状态见[ARCHITECTURE.md](ARCHITECTURE.md)。

## 最终成绩

| 版本/口径 | Mini-Dev 2026 SQLite strict EX |
|---|---:|
| v2.4 base | 423/500（84.60%） |
| v2.5真实全量 | 424/500（84.80%） |
| v2.6独立新鲜全量 | 435/500（87.00%） |
| **v2.7新鲜候选池 + 最终选择器** | **450/500（90.00%）** |
| **v2.7完整BIRD dev1534** | **961/1534（62.65%）** |

完整过程：

1. v2.7先在v2.6的65道错题上新鲜生成，答对15题，达到小测预期。
2. v2.7独立全量跑完500/500 `status=ok`；初始选择器442分，但新SQL正确418、base正确423，两路并集正确456，表明选择差距仍可修复。
3. 对这批全新v2.7候选做无API的确定性选择校准，最终450分；相对初始442回补8、回退0。相对v2.4净增27，相对v2.6净增15。
4. 新鲜全量成本：1023次API调用，估算¥14.65–29.31；最终选择校准零新增调用。

## 系统性优化

- 恢复显式多行输出合同优先级，避免`How many`覆盖`for each / one row per / broken down by / list them all`。
- 输出类型与schema对齐：存储TEXT保留文本类型；INTEGER/REAL字段及别名返回数值类型。
- “无成员计0”的LEFT JOIN聚合不强制COALESCE；COUNT/AVG对NULL连接键本身即可得到0正确语义。
- 同记录谓词允许目标表在FROM或JOIN任一侧，不依赖连接方向。
- 未要求舍入时保留最终聚合精度。
- Spec中显式`列=值`过滤的落实度评分；排除ID/code/name/time查找键，并拒绝空结果或NULL填充候选。
- Evidence枚举域采用允许值IN列表，避免`<>`混入域外脏值。
- 显式排除优先标准`LEFT JOIN ... IS NULL`反连接，而非GROUP/HAVING COUNT=0。
- “首次达到极值记录”保留原始完整日期时间；移除旧版按列名子串奖励COUNT(DISTINCT)的脆弱信号。

这些规则按SQL语义、输出类型和集合操作设计，没有新增题号或表名硬编码。但仍需诚实说明：v2.6继承的若干领域规则仍在，不能声称数学意义上“保证不过拟合”；验证仍以Mini-Dev开发集为主，隐藏test前应做规则分组消融和留出复验。

## 完整dev1534复验

在canonical BIRD dev1534、11个原始数据库和重新生成的M-Schema上完成端到端评估：961/1534（62.65%）；base 958、新SQL 966、并集1027，说明MiniDev高分离完整dev仍有很大泛化落差。公开dev可能被预训练收录，无法证明未见过；详见[experiments/DEV1534_EVALUATION.md](experiments/DEV1534_EVALUATION.md)。

## 失败实验（未进入生产）

在同模型DeepSeek上尝试了4种独立求解角色、结果集多数票和三裁判集成。260条试跑SQL把65道v2.6错题的候选并集扩到47题，但：

- 严格多数票只恢复12题；
- 对照65道原正确题出现4次全错覆盖；
- 三种裁判单独在错题上可恢复28–32题，却分别在对照上误改11、11、10题；
- 即使三裁判全票一致，对照上仍有系统性共同错误。

因此该路线因对照回归被否决，未用于最终v2.7成绩。

## 执行反馈修复扩展

新增独立`execution_repair.py`：对已判错SQL展示真实执行结果，要求DeepSeek high reasoning定位缺陷、申请最多2条只读探针并修复。固定抽样的dev1534错题100中，原v2.7为0/100；84题完成修复后恢复22题（总恢复22%，完成样本26.2%），16题因DeepSeek余额/并发限流未完成。尚无正确题对照，暂不并入默认分数；详见[experiments/DEV1534_WRONG100_REPAIR.md](experiments/DEV1534_WRONG100_REPAIR.md)。

## 候选生成闭环forge_v2小测

新增独立`candidate_forge.py`：对失败题进行数据库探针探索、竞争解释裁决、结构化规约锁定、不看原失败SQL的干净求解，以及真实执行结果审计和必要修复。固定抽取50道dev1534错题（排除上一轮100题），原v2.7为0/50；新闭环50题全部完成且SQL可执行，严格EX恢复11/50（22.0%）。共254次API调用，单题中位89.2秒。执行审计50次均判`keep`；39道未恢复中相当部分为金标/Evidence口径冲突或输出形态歧义。该模块尚未并入v2.7默认路径，缺少正确题对照，不改变完整dev961/1534的当前成绩；详见[experiments/DEV1534_WRONG50_FORGE_V2.md](experiments/DEV1534_WRONG50_FORGE_V2.md)。

## forge_v3：证据画像与歧义分支候选

新增`candidate_forge_v3.py`与`evaluate_forge_v3.py`。v3移除单一locked spec和硬编码Answer Contract：Explore提出竞争解释，Adjudicate结合持久化`sqlite_peek`画像与沙箱探针逐项裁决，对数据不可判定且会改变结果/输出形态的约定保留最多4个分支，独立Validator按Question/Evidence/真实执行检查并由Clean Solver逐分支生成SQL。

在排除此前小测的独立分层30道双错题上，原v2.7为0/30；v3候选池oracle恢复10/30（33.3%），自动主分支6/30，90/90候选可执行，平均每题3分支。说明候选覆盖方向有效，同时暴露新瓶颈是分支裁决/选择（候选池已有10个正确仅自动选对6）。该版仍为独立实验，不并入v2.7默认分数；详见[experiments/DEV1534_BOTHWRONG30_FORGE_V3.md](experiments/DEV1534_BOTHWRONG30_FORGE_V3.md)。

## 极简动态Agent对照

`simple_dynamic_agent.py`只保留Question/Evidence/完整Schema及DeepSeek自主`query→candidate→看真实结果→修改或finish`循环，不设规约模板/分支/Validator。在同一30题上候选池oracle仅4/30、自动4/30，但输出token仅为v3约7%、中位时延12.6秒（约10倍加速）。只有7/30最终SQL发生修订，仅Q1080由后续修订新增正确。说明结构约束确实增加了成本，也实质改善了候选覆盖；下一步值得探索轻量动态循环与少量证据分支的中间路线。详见[experiments/SIMPLE_DYNAMIC_BOTHWRONG30.md](experiments/SIMPLE_DYNAMIC_BOTHWRONG30.md)。

## 受约束极简单Agent

`guided_dynamic_agent.py`保持单模型自主决策，在提示词中强化题意拆解、目的性查库、真实观察原则，并要求每个候选执行后完成结构化`validate`才能`finish`。同30题候选池/最终均5/30（自由基线4、forge_v3候选池10/最终6）；40/40候选可执行，输出18.1万token、中位16.1秒。Q741由修订新增正确、Q1080首版由错变对，但31次自检30次直接通过，提示词纪律无法替代独立反证与候选多样性。详见[experiments/GUIDED_DYNAMIC_BOTHWRONG30.md](experiments/GUIDED_DYNAMIC_BOTHWRONG30.md)。

## v2.7经验Few-shot

`fewshot_examples.py`从独立BIRD train库沉淀5类v2.7经验：Evidence字段绑定、实体去重、百分比分母、全名分开输出、极值最小投影；通过`guided_dynamic_agent.py --fewshot`注入。同30题候选池/最终仍5/30，Q983/Q1020因输出合同提示由错变对，但Q741/Q1080因单侧先验回退；首版正确4→5，修订新增正确1→0，输入token增加约11.8%。few-shot能教最小投影，但容易把DISTINCT/分组示例当模板，需要成对正反例而非继续堆同向例子。详见[experiments/FEWSHOT_GUIDED_BOTHWRONG30.md](experiments/FEWSHOT_GUIDED_BOTHWRONG30.md)。

## v2.7.1 Answer-First实验

`answer_first_v271.py`尝试先由Answer Agent确定目标答案，再由Realizer生成SQL精确复现。同30双错题目标答案本身仅1/30正确，SQL复现目标29/30，最终/候选池1/30。它证明“答案已定→写SQL”基本不是瓶颈，单目标提前收敛反而锁死上游语义错误；保留Realizer作为答案复现/验证器，不适合作为生产替代。详见[experiments/ANSWER_FIRST_V271_BOTHWRONG30.md](experiments/ANSWER_FIRST_V271_BOTHWRONG30.md)。

## v2.7.2 Answer Contract First

`answer_contract_v272.py`在2.7.1之前增加Answer Contract Resolver，只确定最终答案列/存储表示/标量或行集/粒度/公式绑定，再让Answer Agent求值。同30题目标答案正确1→3/30，新增修复Q63（first/last分开+school/city）与Q1375（first_name/last_name分开），Q807保持；executed_query目标24题，显式口算降至6题且仍全错。SQL复现目标29/30；下一步2.7.3聚焦“Give/Indicate/State X只交付X”的交付物作用域，并需在独立样本验证。详见[experiments/ANSWER_CONTRACT_V272_BOTHWRONG30.md](experiments/ANSWER_CONTRACT_V272_BOTHWRONG30.md)。

## Answer-First v2.7.3/v2.7.4与饱和结论

在独立B组30题验证：纯v2.7.1为0/30，v2.7.2 Answer Contract为3/30，确认合同解析真实可泛化。v2.7.3交付物作用域在A组3→5但B组仍3；v2.7.4同模型Answer Auditor在A/B均无新增正确却显著涨价。Realizer始终约29/30复现目标，剩余错误集中在单假设无法覆盖的标注约定与金标冲突。单目标Answer-First路线已饱和；保留Answer Contract/Realizer作为组件，不再做单路2.7.5微调。详见[experiments/ANSWER_FIRST_SATURATION_V271_V274.md](experiments/ANSWER_FIRST_SATURATION_V271_V274.md)。

## AskData论文方法极简实现

`askdata_minimal_agent.py`按AskData实现五路profile schema linking、literal索引修订、train top8 few-shot、三候选、SQLglot/执行/坏构造修复和结果多数投票。同30题候选池oracle4/30、最终3/30，90/90可执行；Q1020正确候选被两票错误多数压过，23/30三候选完全一致。说明在已有Evidence+M-Schema条件下，AskData主要收益空间已被现有metadata吃掉，且多数票不能解决共同语义偏见。详见[experiments/ASKDATA_MINIMAL_BOTHWRONG30.md](experiments/ASKDATA_MINIMAL_BOTHWRONG30.md)。

## forge_v3多模型题意议会

`understanding_council.py`在forge_v3前置DeepSeek主审问→GPT‑6.1 Sol反方反问→Gemini 4 Neon综合Dossier，保留全部动态探针/分支/Solver/Validator。同30题候选池oracle10→12、自动最终6→7；新增Q63/Q431覆盖，Q983/Q1338选对，但Q1457因三模型错误full-name拼接共识回退。OpenRouter约$4.18/30题，总token+13%，耗时中位134.7→240.7秒。说明追问/反问有真实中等收益，但需按风险路由并保留反方分支，不能当锁定合同。详见[experiments/MULTI_MODEL_UNDERSTANDING_COUNCIL_BOTHWRONG30.md](experiments/MULTI_MODEL_UNDERSTANDING_COUNCIL_BOTHWRONG30.md)。

## 入口

- 生产生成：`python -m keen_overall_v2_7.multi_agent_unit ...`
- 确定性重选：`python -m keen_overall_v2_7.replay_selector ...`
- 金标评测：`python -m keen_overall_v2_7.evaluate_v27 ...`
- 失败题候选闭环：`python -m keen_overall_v2_7.candidate_forge ...`
- 证据画像与歧义分支候选：`python -m keen_overall_v2_7.candidate_forge_v3 ...`
- v3候选池评测：`python -m keen_overall_v2_7.evaluate_forge_v3 ...`
- 极简动态Agent：`python -m keen_overall_v2_7.simple_dynamic_agent ...`
- 极简动态Agent评测：`python -m keen_overall_v2_7.evaluate_simple_dynamic ...`
- 受约束极简单Agent：`python -m keen_overall_v2_7.guided_dynamic_agent ...`
- 受约束极简单Agent+few-shot：`python -m keen_overall_v2_7.guided_dynamic_agent --fewshot ...`
- Answer-First实验：`python -m keen_overall_v2_7.answer_first_v271 ...`
- Answer-First评测：`python -m keen_overall_v2_7.evaluate_answer_first_v271 ...`
- v2.7.2 Answer Contract First：`python -m keen_overall_v2_7.answer_contract_v272 ...`
- v2.7.3 交付物作用域：`python -m keen_overall_v2_7.answer_scope_v273 ...`
- v2.7.4 Answer Audit：`python -m keen_overall_v2_7.answer_audit_v274 ...`
- AskData-style极简Agent：`python -m keen_overall_v2_7.askdata_minimal_agent ...`
- forge_v3多模型题意议会：`python -m keen_overall_v2_7.candidate_forge_v3 --multi-understanding ...`
