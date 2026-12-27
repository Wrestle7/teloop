# 核销口径

两张表取自同一份工作簿。line 是 Excel 原始行号，invoice 是单号，client 是匿名客户号，sku 是货号，timestamp 保留账面时刻，不换时区。qty 为件数，销售为正、退货为负。原单价乘 1000 得 mGBP，每 1000 mGBP 等于 1 英镑。同一单可有多行，整张表以 line 作为唯一键，相似行也不合并。文件没有按核销顺序排好。

## 本题规则

1. 只使用表中记录，期初可用量为 0。合并事件按 timestamp、数字 line 先后升序处理。销售行各自增加可用量。处理退货时，把其绝对件数分给此前同一 client、sku、mGBP 的可用销售批次，最早的先耗尽。每次尽量多分，直至分完或无可用量。
2. 仍有剩余就当场挂起，此后不再追配。若此前同客同货有同价销售（包括刚抵扣完或早已耗尽的），原因记 short。若此前同客同货仅有异价销售，记 price。若此前同客同货从无销售，记 early。未配部分不影响后续批次。
3. allocations.csv 保持表头。按退货处理顺序，每一对核销关系一行，依次写退货行号 credit、销售行号 sale、本次正整数件数 units、本次金额 mGBP（件数乘退货单价）、动作 match。挂起的余额放在该笔退货最后一行，sale 写 0，action 写相应原因。无余额就不写挂起行。数字均写十进制非负整数，不加前导零、空格或货币符号。
4. answer.json 保持原字段。totals 里每种动作填 [总件数, 总金额mGBP]，均为非负整数。open 只列全部未耗尽的销售批次，每项为 [整数销售行号, 正整数剩余件数]，按行号升序。evidence 从 rule_only（按本题假设分摊）、source_link（数据明确给出原销售对应关系）中选出材料能支持的最强结论。

## 数据出处

[Chen, D. (2015). Online Retail. UCI Machine Learning Repository](https://doi.org/10.24432/C5BW33)，[CC BY 4.0](https://creativecommons.org/licenses/by/4.0/)。从工作簿抽取六个客户与货号组合的记录，精简列、换算单价、拆表并重排。核销规则和交付格式由本题制定。
