# 例会口径

daily.csv 为日表，hours.csv 为小时表。instant 仅在各自表内是唯一记录号，两表按 dteday 关联。沿用数据中的当地日历日和 hr（0 至 23），不换时区。casual、registered、cnt 分别为非注册租借、注册租借、合计租借的次数，同一人多次租借按次数计。

## 本题规则

1. 复核所给的九个日期。reconciled 按日表 instant 升序列出通过勾稽的日期编号。勾稽要求日表和已有小时记录逐行满足分群相加等于合计，且日表三项分别等于已有小时的对应和。complete 另列一天中 24 个小时各出现一次的日期编号，仍按日表 instant 升序。独立判断这两项。
2. panels 以三个目标日的日表 instant 作为字符串键。各取同星期往前 14 天和 7 天的日表 instant 填 controls，早的在前。对每组取三个日期共同有记录的小时。样本中每个交集都是非空连续段，span 写 [首小时, 末小时]，含两端。不要将缺失的小时补零。
3. 所有三元数组的顺序均为 [casual, registered, cnt]。observed 是该交集中目标日的三项合计 T，reference_pair 是相同小时内两个对照日的三项合计 B。change_bp 逐项比较 T 与对照均值 B/2，计算 (2T/B − 1) × 10000，单位基点。例会的双高峰包含 7、8、9、16、17、18 六个整点小时。若交集覆盖全部六小时，rush_bp 填仅在这六小时内按同法合计后算出的变化三元数组，否则整个字段填 null。
4. pooled_bp 先把三组各自窗口的 T 按项相加，再把 B 按项相加，最后用同一公式计算三项变化。所有计数、编号和基点写 JSON 整数。变化在最终一步四舍五入到整数，恰好半数时向远离零方向舍入。本题参与比较的各分母均为正。
5. interpretation 从中选一个最强且有依据的陈述。observed_only 表示合并变化仅描述匹配的观测时段，all_hours 表示它是三个完整日对全天的比较，cause_known 表示仅靠两表便能判定变化原因。

## 数据出处

[Fanaee-T, H. (2013). Bike Sharing. UCI Machine Learning Repository](https://doi.org/10.24432/C5W894)，[CC BY 4.0](https://creativecommons.org/licenses/by/4.0/)。抽取 2012 年 10 月 15–17 日、22–24 日、29–31 日的记录，保留原表编号与计数，省略其他列。本题另定配对规则和发布口径。
