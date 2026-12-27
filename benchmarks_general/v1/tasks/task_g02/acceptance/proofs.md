# 重印工作单

这些是本题的编务约定。2022 年 12 月 31 日截稿。只交模板规定的三栏，不加字段。日期统一为 YYYY-MM-DD，年份为整数。国际布克奖书目按所列英国版编目，winner 为获奖，shortlist 为进入短名单但最终未获奖。

## 两套索引

1. nobel 以作家姓氏 Tokarczuk、Handke 分别作键。值包含 year（奖项年度）、announced（公布日期）、award_record（公告中确认归属的 N 号）与 event_record（解释公布过程的 M 号）。
2. translations 保留两个译者姓氏作键。每个值是数组，每项含 book（B 号）、published（英国版发布日期）、year（国际布克奖年度）及 result（沿用书目代码）。按同一译者名下的英国版日期从早到晚排，收全 B 表且不能重复。讲稿提到但没有 B 号的书不入此栏。

## 待核校样

proofs 以 A 至 H 作键，每项只填 action 和 cites。cites 是无序、无重复的记录号数组，严格按每条校样后指定的证据范围填写。下列主张均可能有误。

- A　两位作家共享 2019 年度诺贝尔文学奖。查两届归属与同场公布背景。
- B　2018 年度文学奖的结果推迟到 2019 年才公布。查公布过程。
- C　截至本期截稿，2014 年的 The Books of Jacob 仍无英译。查讲稿旧注与该书书目。
- D　Flights 的上述英国版于它获得国际布克奖当年出版。查该书书目。
- E　这三本英译本中，译者 Croft 名下既有获奖书，也有只进短名单的书。只附 Croft 的相关书目。
- F　Drive Your Plow Over the Bones of the Dead 的译者也是 The Books of Jacob 的译者。查这两本书的书目。
- G　Handke 与 Tokarczuk 作品的英国累计销量相同。附本包能查到的全部英国版书目以便向发行部追问。
- H　Drive Your Plow Over the Bones of the Dead 最终赢得了 2019 年国际布克奖。查该书书目。

action 用下列最具体的处理代码。已有明确旧注且随时间失效优先用 refresh。证据不足以支持也不足以反驳用 query。其余按主张判断。

|代码|编辑操作|
|---|---|
|refresh|更新曾经成立的旧版说明|
|query|补访，暂不刊登|
|split|把误作共享一届的奖项拆开|
|date|更正混用的出版年和奖项年|
|credit|更正误署的译者|
|rank|更正获奖级别|
|keep|材料支持，保留|
