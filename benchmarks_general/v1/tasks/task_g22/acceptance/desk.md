# 专题选件工作单

## 资料与限制

大都会艺术博物馆（The Metropolitan Museum of Art）[Open Access 馆藏元数据](https://metmuseum.github.io/)以 [CC0](https://creativecommons.org/publicdomain/zero/1.0/) 提供。2026-12-27 UTC 截取 [Water Lilies 检索](https://collectionapi.metmuseum.org/public/collection/v1.1/search?q=Water%20Lilies&limit=35)前 20 条对象，依 [objectID 端点](https://collectionapi.metmuseum.org/public/collection/v1/objects/437137)取文字字段。仅保留本题需要的信息。

objects 的 objectID 标识对象。与 flags 按完整 accessionNumber 一对一连接，保留括号、逗号与空格。revDate 为 metadataDate 的 UTC 日期。pdFlag 由 isPublicDomain 转成 0 或 1，hasPrimary 和 hasOther 分别表示主图字段和附图列表是否非空。这里仅作字段筛查，不凭这些标记推定授权状态。

下列检索单、核验线和内部处理条件均为本题编务约定。

## 一、从检索单找候选

每条 requests.csv 的非空检索条件需同时满足。空条件不限制，need_other 是处置需求，不参与匹配。

- title 只把半角连字符替换为空格，忽略大小写和多余空白，按完整标题相等匹配。不要删除其他字词或进行词形还原。
- artist 对应 artistDisplayName。作者、入藏号和 objectName 均精确匹配。
- year_inside 落在 objectBeginDate 到 objectEndDate 的闭区间。year_from 只匹配起年。只看这两个数值字段，不据 objectDate 的说明猜年份。公元前年份沿用表内负数。

answer.json 的 requests 按 Q 号作键。值仅含 candidates（无序无重复的 objectID 字符串数组）及 action，按下表从上到下命中第一项就停。不得因素材状态不好而删候选。

|条件|action|
|---|---|
|无候选|none|
|多于一件|clarify|
|revDate 晚于本期核验线 2026-07-01|refresh|
|作者或 objectName 为空|complete|
|pdFlag 或 hasPrimary 为 0|verify|
|need_other 为 1 且 hasOther 为 0|supplement|
|以上均否，可进入内部选件流程|ready|

## 二、检查身份归并

audit 的四个整数各代表把 20 件记录按下列键去重后剩下的记录数。这里一律使用原始字段，不执行检索用的标题清洗。空值按空字符串算。

- title 只看标题。
- with_artist 看标题和作者。
- with_years 看标题、作者、起年与止年。
- objects 看 objectID。

rights 回答“仅凭 pdFlag 为 0，能否确认某一作品在馆外一定禁止使用”。可直接确认填 prohibited，可直接排除填 permitted，现有材料无法判定填 unresolved。沿用模板顶层字段，不增补其他字段。

## 三、联络清单

followup.csv 保留模板表头，仅列唯一匹配且未进入 ready 的选件单。每单一行，Q 号升序，完整保留 objectID、入藏号及英文部门原文。action 与本单一致。CSV 内含逗号的字段用双引号包围。不要真的联系任何人。
