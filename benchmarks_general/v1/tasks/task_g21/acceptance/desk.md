# 航线日报复核说明

## 资料

来源为美国交通统计局 BTS，经 Hadley Wickham 整理为 [nycflights13](https://cran.r-project.org/package=nycflights13)，许可 [CC0](https://creativecommons.org/publicdomain/zero/1.0/)。按[字段说明](https://nycflights13.tidyverse.org/reference/flights.html)从 [Rdatasets 公开镜像](https://raw.githubusercontent.com/vincentarelbundock/Rdatasets/master/csv/nycflights13/flights.csv)提取上述日期、目的地为 BOS 的全部 27 行，保留必要字段及原始 rownames。快照日 2026-12-27 UTC。

当地计划和实际钟面按 HHMM 记，可能省略开头的零。dep_time 和 arr_time 分别为实际出发、到达钟面。arr_delay 是到达延迟分钟数，负数为提早。单看钟面没有到达日。空字段表示未报告。以下均为本题日报规则。

## answer.json

沿用顶层键，只填规定字段。行号统一为引号内的原始 rownames。states 的四个数组不计顺序，必须互斥且覆盖全部行。依次判断，首个命中即停。

1. no_departure 缺 dep_time。
2. no_arrival 有 dep_time 但缺 arr_time。
3. no_delay 有实际起降钟面但缺 arr_delay。
4. reported 上述三项齐全。

airports 用始发机场 EWR、JFK、LGA 作键。每项只填以下字段。

|字段|口径|
|---|---|
|planned|计划记录数，包含缺测|
|measured|reported 数|
|on_time|reported 中 arr_delay 严格小于 15 分钟的条数|
|reported_bp|on_time 除以 measured|
|lower_bp|on_time 除以 planned，即全部计划中已证实准点的比例|
|upper_bp|假设每条不在 reported 中的记录最终都能证实准点，全计划比例的上界|
|to_beat_lga|以全部计划为分母，其他未知仍不计准点，至少还需证实几条未知为准点才能严格超过 LGA 的 lower 比率。已超过填 0，不可能填 null，LGA 自身也填 null|

条数用整数。所有后缀 bp 的数均按比例乘 10000 再四舍五入到整数基点。排序和门槛一律用未舍入的比例。ranks 中 reported 按 reported 比率、scheduled 按 lower 比率分别从高到低列机场代码数组，同率按代码升序。

cancellation_proof 判断本表能否直接证明每条缺出发钟面的记录均已取消。可证实填 confirmed，可证伪填 contradicted，无法判定填 unknown。不把情景上界当成事实。

## review.csv

保留表头，按计划出发钟面升序，同钟面按原行号数值升序。只列需要处理的行，每行一次。原样抄录行号、始发机场、航司和航班号。前三类缺测按次序分别填 check_departure、check_arrival、check_delay。另将 reported 中到达钟面早于出发钟面的行列入，填 keep_reported，继续采用已有延迟值。禁止仅凭钟面之差替换、补填延迟。
