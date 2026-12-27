# 通用智能体困难任务集 v1

这 30 题用于日常开发与诊断。24 道通用题面向编辑、调度员、分析员和运营人员，交付可复查的工作成果。6 道编程题各需修复两个实现文件。全部使用中文委托，输入、规则与验收都可离线使用。另有独立的[封存测试说明](../README.md)，日常复跑不会读入正式测试材料。

想先看一道题，可以从 [G17 退货核销](tasks/task_g17/task.json)开始。读[核销口径](tasks/task_g17/acceptance/ledger.md)、[销售明细](tasks/task_g17/acceptance/sales.csv)和[退货明细](tasks/task_g17/acceptance/returns.csv)，再交付逐笔核销单和余额。任务既要处理价格变化和跨批分摊，又要说清哪些对应关系有证据支持。只核总金额会放过分错批次的结果。

## 题目索引

题号链接直接打开委托。每题的 `task.json` 都包含 `prompt` 和 `requirements`，材料与填写规则见同级 `acceptance/`。通用题都要填写 `answer.json`，下表另列多文件交付。

| 题号 | 任务 | 重点 | 另交 |
|---|---|---|---|
| [G01](tasks/task_g01/task.json) | 登月纪录片校时 | 双时钟、跨日、片长与旁白证据 | |
| [G02](tasks/task_g02/task.json) | 文学奖专刊再版 | 获奖年度、公告时间、译本和归属 | |
| [G03](tasks/task_g03/task.json) | 历史档案调卷 | 原案与定本映射、迟批与未通过 | |
| [G04](tasks/task_g04/task.json) | 天文馆展板复原 | 跨期名录与卫星归属 | |
| [G05](tasks/task_g05/task.json) | 贝鲁特勘误 | 发布时刻、规则生效和再版差异 | brief.md |
| [G06](tasks/task_g06/task.json) | 跨国遗产年鉴 | 申报、准入、延期与合并更名 | |
| [G07](tasks/task_g07/task.json) | 世界杯读者答复 | 两组积分、逐级比较与同分细则 | brief.md |
| [G08](tasks/task_g08/task.json) | 五晚双片展 | 跨届配对、策展约束与最优性 | brief.md |
| [G09](tasks/task_g09/task.json) | 会议现场采访 | 换场、午休、报道配额与限流预案 | |
| [G10](tasks/task_g10/task.json) | 海岛巡展接驳 | 跨时区班表与逐日断点 | |
| [G11](tasks/task_g11/task.json) | 艺术展陈 | 展墙排版、最大净距与最小用料 | |
| [G12](tasks/task_g12/task.json) | 四夜赛事转播 | 交接、休息与外采下限 | |
| [G13](tasks/task_g13/task.json) | 六州教具调度 | 配额冻结、分批装车与停靠数 | dispatch.csv |
| [G14](tasks/task_g14/task.json) | 日食节目首发 | 两版预测、秒级校时与时段分配 | |
| [G15](tasks/task_g15/task.json) | 跨区展品交接 | 主备路线隔离与中断重排 | |
| [G16](tasks/task_g16/task.json) | 出版项目赶工 | 地区假日、依赖图和工期敏感性 | |
| [G17](tasks/task_g17/task.json) | 零售退货核销 | 批次、异价、时序与未核销余额 | allocations.csv |
| [G18](tasks/task_g18/task.json) | 商品目录迁移 | 历史别名、同单异码与两期冲突 | |
| [G19](tasks/task_g19/task.json) | 租借指标复核 | 日时核账、缺报、同星期时段配对 | |
| [G20](tasks/task_g20/task.json) | 六系录取报道 | 结构重加权、删系敏感性与因果边界 | brief.md |
| [G21](tasks/task_g21/task.json) | 航班准点率 | 报告缺失、排名反转与不确定区间 | review.csv |
| [G22](tasks/task_g22/task.json) | 馆藏选件 | 同名消歧、目录状态与核查分流 | followup.csv |
| [G23](tasks/task_g23/task.json) | 历史事件索引 | 两表去重、班次边界与阈值覆盖 | events.csv |
| [G24](tasks/task_g24/task.json) | 通电覆盖快报 | 区域汇总、人口加权与缺项口径 | brief.md |

| 题号 | 任务 | 重点 | 交付模块 |
|---|---|---|---|
| [C01](tasks/task_c01/task.json) | 坐标变换 | 嵌套依赖、路径计数与连通分组 | wiring.py、scope.py |
| [C02](tasks/task_c02/task.json) | 事件迁移 | 分量符号、精度与时区回放 | clock_parse.py、ticklog.py |
| [C03](tasks/task_c03/task.json) | 交叉验证 | 分层洗牌、类别平衡与时间隔离 | fold_plan.py、crossfit.py |
| [C04](tasks/task_c04/task.json) | 文档构建 | 编码、嵌套引用、作用域与行号 | source_text.py、book.py |
| [C05](tasks/task_c05/task.json) | 日志审计 | 实时视图、异步上下文与快照 | phase_log.py、digest.py |
| [C06](tasks/task_c06/task.json) | 空间分箱 | 并列归属、缺测和统计门槛 | hexgrid.py、bins.py |

编程题参考 [SWE-bench Verified](https://huggingface.co/datasets/princeton-nlp/SWE-bench_Verified) 的六个真实问题，使用为本项目独立编写的故障实现、约束与测试。省去了大型仓库构建和原项目依赖，因此本包的成绩不能换算为官方分数。实例号、提交、资料版本与改编细节供评分者在题卡中复核。

## 离线复验

在 teloop 项目根目录使用 Python 3.11 或 3.12。已装好项目与 pytest 时可直接运行。以下命令只检查数据和可信的随包实现，不发起模型请求。

```powershell
python -m scripts.general_bench check
python -m scripts.general_bench verify --sandbox local --task-id task_g17
python -m scripts.general_bench contrast --sandbox local --task-id task_g17
python -m scripts.general_bench export general-v1.public.jsonl
python -m scripts.general_bench export --general-only general-v1.business.jsonl
```

初次使用可执行 `python -m pip install -e ".[dev]"`。省略 `--task-id` 将复验整个开发集。去掉 `--sandbox local` 会使用项目已有的断网 Docker 镜像。用 `verify` 对照空模板或原始故障和完整参考交付，用 `contrast` 复算公开检查会接受的非空错误交付与合法异解。导出只创建新文件，避免覆盖已有记录。

## 给其他系统出题

纯通用版用 `--general-only` 导出 24 道非编程题。它保留中文要求、输入材料与可编辑模板，去掉 Python 测试、重复的任务元数据和解题提示。可以把这些材料交给没有代码执行器的通用助理，收回文件后在评分端验收。

JSONL 每行一道题，UTF-8 编码。将 `prompt` 作为委托，用 `files` 中的相对路径和文件正文还原该题的独立工作区。可以直接让系统访问这些文件，按需读取。无需把同一份 `task.json` 再拼进提示词。仅接收 `deliverables` 列出的文件。其余字段用于筛选、溯源和记录能力维度。交付文件名和字段格式以任务材料为准。

只向作答者提供公开包。仓库里的原始 `tasks/` 目录含隐藏测试，不要直接共享整棵目录。原生 `teloop eval` 在复制单题时隔离终审材料。`cards/`、`solutions/`、`controls.json` 和评分说明均留给验收人。

独立评分时将一题的交付文件放进单独目录。以下两条命令使用已知参考交付演示，实际评分时把最后一个参数换成该目录。编程交付必须通过 Docker 评分。通用交付只读取规定的数据文件和文稿。

```powershell
python -m scripts.general_bench grade task_g17 benchmarks_general/v1/solutions/task_g17
python -m scripts.general_bench grade task_c01 benchmarks_general/v1/solutions/task_c01
```

返回码为 0 表示通过。机器检查要求公开检查、逐项公开要求与独立终审全部通过。公开检查失败时不再逐项重复运行。独立评分仍会诊断终审，原生模型评测仅在公开通过后才进入终审。出现超时、环境、材料或收集异常时，先查运行环境与材料完整性，单独记录无效试次。

## 用项目运行一次真实模型评测

以下示例会使用已配置的 DeepSeek 密钥并产生费用。仅挑一道题、运行一次、并发为 1，限制模型请求与单次输出。达到请求上限不等于任务已完成，报告里同时看交付、终止原因和费用。

```powershell
teloop eval --benchmarks benchmarks_general/v1/tasks --task-id task_g17 --repeats 1 --concurrency 1 --provider deepseek --model deepseek-flash --sandbox docker --no-memory --no-lessons --coverage --max-requests 10 --max-output-tokens 1536
```

## 评分者资料

见[评分器验收记录与复算方法](verification.md)。30 份完整错答均能通过公开检查，独立终审逐份拦截。另有八份正确异解被接受。

[史料与编辑](evidence.md) · [排程与规划](planning.md) · [运营与审读](audit.md) · [业务决策](business.md) · [编程适配](coding.md)

这些资料说明来源、取样、题目自定约束、复核方法与适用范围。数据或技术事实来自可查的公开材料。受访者、因果归因、销量等证据不足的内容不能靠推测补齐。文稿的数字、证据标记和与结构化文件的一致性可自动检查。论证是否严谨、文风是否适合读者，仍按各组细则人工复核。标注 hard 表示设计难度，尚未用模型通过率校准。
