# 统计审读约定

只用给定的 1973 年伯克利六个最大系的研究生申请汇总表。rownames 是来源行号，Admit 为录取结果（Admitted、Rejected），Gender 是历史表的 Male、Female 两组，Dept 为系代码，Freq 是相应申请数。没有其他系或个人层面的材料。

## 本题计算口径

所有差均为女性录取率减男性录取率。先用精确值运算，最后各自转为整数基点，1 个百分点等于 100 基点，按最接近整数取整，恰好一半时远离零。不要把两项已舍入的率相减求差。所有分母、基点写 JSON 整数。

- 每个率三元组按 [男性录取率, 女性录取率, 差] 排列。departments 每系填 [男性申请数, 女性申请数, 男性录取率, 女性录取率, 差]。申请数包括录取与未录取。
- raw 填按两组各自合并分子和分母后的率三元组。standard 填标准化三元组。对每组都用相同的六系权重，即该系两组申请数之和占全部六系申请数的比例，求各系组内率的加权平均。equal 填各系等权时的三元组。
- omit 以逐次剔除的单个系代码为键，每次从剩余五系申请数重新构建共同权重，只报标准化率差。changed 按字母顺序列出相对 standard 符号改变的被剔除系，零自身算一种符号。largest 为剔除后与完整标准化差的绝对距离最大的系。这里的符号与距离以输出的整数基点为准，并列取字母靠前的系。
- claims 分别判断下列本题拟审语句。材料支持写 yes，有数据反例写 no，超出材料可判范围写 unknown。opposite 表示 raw 与 standard 的差一正一负。all_depts 表示六个系各自的女性录取率都高于男性。all_campus 表示伯克利全校所有系的研究生申请合并后女性录取率较低。caused 表示性别本身导致了所观察到的录取率差异。

## 简报模板

在 brief.md 的原题头和四个加粗栏目下作答，每栏各占一个非空行，栏目标记后用一个半角空格。首两栏沿用模板句式，第一栏依次写 raw、standard、equal 的差，第二栏写 largest 的系代码及剔除它后 omit 中的差。数字换为百分点，显式加半角正负号，保留两位小数，零用正号。模板里的方括号一并替换。后两栏用中文短段落，一栏说明编辑应如何处理合并与分系结论、区别标准化与等权；另一栏交代敏感性和推断边界。避免把汇总相关性当成因果。文稿解释由编辑人工复核。

## 来源

[R 数据集 UCBAdmissions 说明](https://stat.ethz.ch/R-manual/R-devel/library/datasets/html/UCBAdmissions.html)及 [Rdatasets 保存的 24 项计数](https://raw.githubusercontent.com/vincentarelbundock/Rdatasets/master/csv/datasets/UCBAdmissions.csv)。原研究为 Bickel、Hammel、O'Connell（1975），[Science 187, 398–404](https://doi.org/10.1126/science.187.4175.398)。这里只使用汇总数字，不引入论文结论。
