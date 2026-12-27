# G21–G24 业务复核说明

供验收人使用，内含判据和核算结果。四题的记录均来自 2026-12-27 UTC 留存的公开快照。原始 URL、字段与采样范围也保留在题卡和各题受保护的资料中。编辑部规则与订单均为本题设计，目的在于复核证据支持的范围。离线评分不依赖线上数据继续保持相同版本。

## G21 航班日报

[题卡](cards/task_g21.json)中的航班由美国交通统计局 BTS 提供，Hadley Wickham 整理为 [nycflights13](https://cran.r-project.org/package=nycflights13)，按 CC0 使用。按[字段说明](https://nycflights13.tidyverse.org/reference/flights.html)从 [Rdatasets 镜像](https://raw.githubusercontent.com/vincentarelbundock/Rdatasets/master/csv/nycflights13/flights.csv)筛选 2013-12-14 且目的地为 BOS 的全部记录。原始 CSV 共 336776 行数据，SHA-256 为 `b791a2590c9167aa0bd3cb45af3f64101180878cf088c183eae4011e3a654f42`。重扫原表核对 27 行及投影字段。

|始发|已证实准点/有延迟值|已证实准点/计划|全计划上界|严格超过 LGA 的最少补证|
|---|---|---|---|---|
|EWR|2/5|2/8|5/8|1|
|JFK|2/9|2/16|9/16|4|
|LGA|1/3|1/3|1/3|不适用|

有报告时 EWR 第一，按全部计划中的已证实准点比例则 LGA 第一。把缺出发、缺到达、缺延迟混作取消没有充分证据。工单共 11 行，其中 95944 缺延迟，95946 虽然钟面倒挂仍保留延迟 75 分钟。除 JSON 统计外，按行号复查工单的航司、航班号、机场、动作和计划出发顺序。

## G22 馆藏目录

[题卡](cards/task_g22.json)对应 The Metropolitan Museum of Art 的 [Open Access 元数据](https://metmuseum.github.io/)，许可 CC0。取 [Water Lilies 查询](https://collectionapi.metmuseum.org/public/collection/v1.1/search?q=Water%20Lilies&limit=35)原始结果前 20 个 objectID，再按[单件接口](https://collectionapi.metmuseum.org/public/collection/v1/objects/437137)读取文字元数据。把原数据投影为对象与状态两表。主图和附图仅保留字段是否为空，另保留公开标记和元数据日期。复算时逐个比对快照 JSON 与两张表，不读取图像。

用原始标题去重仅剩 14 条，加作者后有 18 条，再加起止年有 19 条，按 objectID 保留 20 条。两块 Tile 的年代及作者相同，仍须保留两条入藏号。标题清洗仅供检索，完整入藏号是跨表键。对 14 张请求逐单比对并复算分流，检查时间优先级、唯一命中、无匹配和需跟进的七张工单。pdFlag 是核验输入，不能据此裁定外部使用许可。

## G23 历史事件索引

[题卡](cards/task_g23.json)列出 Department of the Interior / USGS [ComCat 服务](https://earthquake.usgs.gov/fdsnws/event/1/)的两条完整查询 URL。保留 CI 等贡献网络的事件编号，仅摘取观测事实、更新时间和位置数值。[USGS 资料说明](https://www.usgs.gov/information-policies-and-instructions/copyrights-and-credits)将机构自制资料列入美国公有领域，不扩展到第三方作品。

区域表 R 从矩形原始查询中保留震级至少 4.30、UTC 2019-07-06 03:19 至 03:37 的 16 行。全球表 G 在震级至少 4.50 的查询中保留原始地区目录内达到 4.30 的 ID 或全球达到 5.50 的事件，再限于 UTC 2019-07-05 12:00 至次日 03:28，共 13 行。所有截取区间左闭右开。独立用矩形经纬度、未舍入震级和 time 检查两份原始导出在目标窗口内的事件 ID。

两表并集 18 件，交集 11 件。直接逐行筛选会记 24 次，按 ID 去重仅 13 件。先把震级四舍五入到一位小数会误收 4.46、4.49 两件。切点同毫秒的 ci37219500 归 B 班。若全时段降至 4.30，前 3 分钟无法证明覆盖完整。更新日期不能替代发生日期。此题只评价档案索引，不涉及趋势或风险推断。

## G24 通电覆盖快报

[题卡](cards/task_g24.json)列明五项 [World Bank World Development Indicators](https://data.worldbank.org/indicator/EG.ELC.ACCS.ZS) 及[取数端点示例](https://api.worldbank.org/v2/country/all/indicator/EG.ELC.ACCS.ZS?format=json&date=2018%3A2023&per_page=3000)。世界银行 WDI 数据依据 [CC BY 4.0](https://creativecommons.org/licenses/by/4.0/) 节选、拆表、重排并作编辑部计算。电力指标源自 SDG 7.1.1 电气化数据，农村人口占比依据联合国人口司资料与世界银行估计。五份响应均为 2026-12-16 更新版。按 ISO 与年份核对原始值及空值，保留六国和两项汇总的 2018、2023 两年。用十进制运算和有理数两种方式交叉复算。

|口径|2018|2023|
|---|---|---|
|固定六国按人口加权|56.82%|62.50%|
|六国等权平均|45.27%|51.58%|
|误剔除当年农村分项缺测国后加权|59.25%|63.59%|
|仅限两期农村分项均齐全的四国后加权|60.59%|66.27%|

分项核对缺失不妨碍全国覆盖率计算。六国未覆盖人数应先汇总再取整，先把各国人数取整后相加会让两年分别多 1 人。三国的覆盖比例与估计未覆盖人数同时上升。按明示口径复核城乡指标差异，不擅自用分项改写官方全国值。

快报机器检查核对两个百分数、布隆迪两项人数和证据标签、缺测标签及来源行。人工审读逐项标明“通过、需改、缺失”并记录原句。重点是样本边界是否明确、人口权重是否交代、人数是否说明为估计值、两项缺失是否留空且全国数据照用、是否避免杜撰解释。表中标记正确却与正文矛盾应退改。不同措辞按同一标准判断。

## 真实对照与重测

在隔离副本以 Python 3.11.16、3.12.15 分别核验。每个解释器下，空模板的 12 个公开节点和 16 个隐藏节点逐一出现业务断言失败，参考提交 28 个节点全部通过。四份完整反例都通过公开检查，分别仅由一项终审拦截。另保留正确 JSON，将辅助交付换成空模板，四题公开验收均失败。未调用外部模型。

|题号|反例操作|负责拦截的终审|
|---|---|---|
|G21|互换按有报告记录和按全计划计算的机场排名|test_two_rankings|
|G22|互换 Q01 与 Q02 的多候选清单|test_full_candidate_lists|
|G23|互换全时段两个震级门槛的覆盖结论|test_coverage_limit|
|G24|互换两年的六国简单平均值，保留正确人口加权稿|test_population_weighted_results|
