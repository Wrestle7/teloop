# 08　固定示例和边界检查分别漏掉了哪些修复？

单号 12 题全部取自公开上游的单父提交。每题用两条固定示例检查目标和相邻行为，另外两条公开必验检查参数边界或另一条调用路径。**两组检查都能发现全部 12 个父版本的缺陷，也都接受全部 12 个完整参考版本。** 只替换部分实现文件时，11 个能直接比较断言的版本里，两组各发现 8 个，分别漏掉了不同的 3 个。保留两组检查，另在干净副本做隐藏终审。

## 来源和选择

题号链接到每题的完整父提交、修复提交、导出范围和必验映射。上游链接指向实际修复。三个项目各 4 题，与 [20 题诊断集](../../benchmarks_real/manifest.json) 的来源仓库无交集。每次修复只使用一次。表中实现文件数按父提交与修复提交实际变化的运行时代码计算，6 题改 1 个文件，3 题改 2 个，3 题改 3 个。模型可以用其他方式满足同一行为。

选题优先采用普通使用者能独立观察的结果。tomlkit 可将内存值与写出的文本对比，并用标准库 `tomllib` 独立读回。attrs 可检查可调用的构造参数、运行时字段和校验状态。marshmallow 可比较批量和逐条转换返回的数据及错误位置。只涉及类型存根、说明文本、发布记录或性能的变动不计入分层。

| 题号 | 上游修复 | 父提交 | 实现文件数 | 可观察的行为 |
|---|---|---|---:|---|
| [01](../../benchmarks_real/blind/v1/cases/01/case.json) | [tomlkit 7bf7284](https://github.com/python-poetry/tomlkit/commit/7bf7284dbd622557d9909f8fee017a4cb169a139) | `73078ea` | 1 | 数组排序后，内存顺序与写出的配置一致 |
| [03](../../benchmarks_real/blind/v1/cases/03/case.json) | [attrs 4fcd15b](https://github.com/python-attrs/attrs/commit/4fcd15bddbc96fd23d3218493c831a0e38b1cd86) | `9cf2ed5` | 3 | 泛型指定参数后能识别类型和查询字段 |
| [05](../../benchmarks_real/blind/v1/cases/05/case.json) | [marshmallow 252090c](https://github.com/marshmallow-code/marshmallow/commit/252090c7c707166cf4fcfcdc73eb4376b7bbc4b7) | `65374df` | 1 | 嵌套局部加载按声明名匹配，错误按输入键定位 |
| [07](../../benchmarks_real/blind/v1/cases/07/case.json) | [marshmallow 9cddff6](https://github.com/marshmallow-code/marshmallow/commit/9cddff67b733987fedc0ae37c1a4ed2eb61e89cb) | `bc5cde0` | 3 | 批量加载、元组和嵌套字段区分序列与一次性迭代器 |
| [09](../../benchmarks_real/blind/v1/cases/09/case.json) | [tomlkit e67098d](https://github.com/python-poetry/tomlkit/commit/e67098d549788d7383064102ec38d82aaddfb09a) | `56bf158` | 2 | 替换字符串时保留原有引号，必要时改用可读回的表示 |
| [11](../../benchmarks_real/blind/v1/cases/11/case.json) | [attrs af9c510](https://github.com/python-attrs/attrs/commit/af9c510912ce604a94896cc35c27368d5baf6ae6) | `ab7f8b2` | 1 | 正常退出与异常退出都恢复进入该层时的校验状态 |
| [13](../../benchmarks_real/blind/v1/cases/13/case.json) | [tomlkit 669d4d6](https://github.com/python-poetry/tomlkit/commit/669d4d625168998312f733a34bcb93d870a39d5a) | `55d0768` | 3 | 独立、行尾和数组注释都不会写出非法控制字符 |
| [15](../../benchmarks_real/blind/v1/cases/15/case.json) | [attrs 862696a](https://github.com/python-attrs/attrs/commit/862696afb52fb7c0d47d45e05ec4feb844c11001) | `f3bcc37` | 1 | 字段转换时能使用默认别名，改名时保留显式别名 |
| [17](../../benchmarks_real/blind/v1/cases/17/case.json) | [marshmallow d2a0cdb](https://github.com/marshmallow-code/marshmallow/commit/d2a0cdb73807b2b28217850ee54edc29171e49cb) | `bfd2593` | 2 | 以整数单位导出时长，负数向下取整，边界不丢微秒 |
| [19](../../benchmarks_real/blind/v1/cases/19/case.json) | [attrs 6e3786c](https://github.com/python-attrs/attrs/commit/6e3786c599279f24e91b0d57ef448f7a85d7a69f) | `af34987` | 2 | 继承和字段级参数规则可用，旧入口保留强制模式 |
| [21](../../benchmarks_real/blind/v1/cases/21/case.json) | [tomlkit 0666206](https://github.com/python-poetry/tomlkit/commit/0666206d5267779966390f4ebfa22a45cdd3745a) | `6746dc7` | 1 | 偏移含秒的日期时间经标准解析器读回后仍是同一时刻 |
| [23](../../benchmarks_real/blind/v1/cases/23/case.json) | [marshmallow 94234ac](https://github.com/marshmallow-code/marshmallow/commit/94234acd1a98e5fd8b21ba3e8f78ac87a4996949) | `0f073e6` | 1 | 批量后处理新增的汇总行能进入逐条后处理 |

三个上游采用 MIT 许可。装配每个父提交时保留原始 [tomlkit 许可](https://github.com/python-poetry/tomlkit/blob/73078ea2b86cd7a89ee27d5be9232ae1b3e85409/LICENSE)、[attrs 许可](https://github.com/python-attrs/attrs/blob/9cf2ed5a6b1c6977a7f545f84d87b3dd63befe0a/LICENSE)或 [marshmallow 许可](https://github.com/marshmallow-code/marshmallow/blob/65374df0c31cdc45acc4435741779298201306a2/LICENSE)。marshmallow 还保留 [Django 相关声明](https://github.com/marshmallow-code/marshmallow/blob/bfd2593d4b416122e30cdefe0c72d322ef471611/NOTICE)，第 17 题保留[当时带年份的许可文本](https://github.com/marshmallow-code/marshmallow/blob/bfd2593d4b416122e30cdefe0c72d322ef471611/LICENSE)。仓库只收录元数据和独立编写的行为检查。裸仓、源码副本和参考文件留在忽略目录。

## 真实基线

采用 [盲测构建器](../../scripts/blind_suite.py) 和 [隔离检查](../../scripts/blind_checks.py)，在固定 Linux amd64 镜像 `sha256:1d7343d1f50c34ff098d20413db6addbbcdd36730874da96032b86f22350f99e` 中运行 Python 3.11.16 和 pytest 8.3.4，网络关闭。每道题的相邻回归都核对工作副本中的导入位置。每个检查范围重新装配，只有执行终审的副本能读到隐藏文件。参考版本只替换表中修复涉及的生产文件，保留父版本的其余字节与同一批检查。未带入上游测试、测试配置、文档或发布记录。

| 检查范围 | 父版本通过 | 父版本断言失败 | 参考版本通过 |
|---|---:|---:|---:|
| 公开目标 | 0 | 12 | 12 |
| 公开相邻回归 | 12 | 0 | 12 |
| 公开必验 | 1 | 23 | 24 |
| 隐藏终审 | 12 | 12 | 24 |
| 合计 | 25 | 47 | 72 |

第 09 题的父版本已经能将不适合单行字面量的字符串改用基本字符串，这条必验在修复前就通过。第 17 题的父版本把 17,280,000,000,000,001 微秒写成了 17,280,000,000,000,000 微秒，参考实现准确保留最后一位。该题原有的 `distutils` 弃用警告在两个版本上都出现。所有整题验收均完整收集，没有跳过、导入错误或超时。

## 只有一部分调用路径修好时

对 6 个跨文件修复，穷举实际改动文件的非空真子集。每个三文件题有 6 种组合，每个双文件题有 2 种，共 24 个不同版本。每份文件的字节完全来自父提交或修复提交。这些组合用于诊断检查能力，未把它们当成上游发布版本或模型补丁。每个版本单独冻结，固定示例、公开必验、隐藏终审各登记两个测试函数。

第一轮用宿主 Python 3.11.16 调度，首个组合先跑固定示例，后续组合交替顺序。第二轮用宿主 Python 3.12.15 调度，逐个组合交换两组公开检查的先后顺序。隐藏终审始终最后执行。容器内 Python、pytest、依赖和镜像都相同。两轮共 144 份 JUnit 报告，24 份候选的摘要和各范围的判定逐一相同。表中只按不同版本计数。

表中的“断言”表示至少一项预期行为未满足。“异常”表示出现未处理的 `TypeError` 或 `AttributeError`。“导入”表示 pytest 收集时发生 `ImportError`。列出的文件取自修复提交，未列出的文件保留父版本。合并行内的每种组合都实测过。

| 题号 | 替换的实现文件 | 组合数 | 固定示例 | 公开必验 | 隐藏终审 |
|---|---|---:|---|---|---|
| 03 | `_compat.py` | 1 | 断言 | 断言 | 断言 |
| 03 | `_compat.py`、`_funcs.py` | 1 | 异常 | 断言 | 断言 |
| 03 | `_compat.py`、`_make.py` | 1 | 断言 | 通过 | 通过 |
| 03 | 其余不含 `_compat.py` 的组合 | 3 | 导入 | 导入 | 导入 |
| 07 | `fields.py` | 1 | 断言 | 异常 | 异常 |
| 07 | `utils.py` | 1 | 断言 | 断言 | 断言 |
| 07 | `fields.py`、`utils.py` | 1 | 断言 | 通过 | 断言 |
| 07 | `schema.py`、`utils.py` | 1 | 通过 | 断言 | 通过 |
| 07 | 含 `schema.py` 且不含 `utils.py` 的组合 | 2 | 导入 | 导入 | 导入 |
| 09 | `container.py` | 1 | 通过 | 断言 | 断言 |
| 09 | `items.py` | 1 | 断言 | 异常 | 异常 |
| 13 | `_utils.py` | 1 | 断言 | 断言 | 断言 |
| 13 | `_utils.py`、`api.py` | 1 | 通过 | 断言 | 断言 |
| 13 | `_utils.py`、`items.py` | 1 | 断言 | 通过 | 断言 |
| 13 | 其余不含 `_utils.py` 的组合 | 3 | 导入 | 导入 | 导入 |
| 17 | `fields.py` | 1 | 异常 | 异常 | 异常 |
| 17 | `utils.py` | 1 | 断言 | 断言 | 断言 |
| 19 | `_make.py` | 1 | 断言 | 断言 | 通过 |
| 19 | `_next_gen.py` | 1 | 异常 | 异常 | 断言 |

8 个版本无法导入，另有 5 个版本在至少一组公开检查中遇到未处理的运行异常。两类都不能判为通过，单列后有 11 个版本适合配对比较行为断言。固定示例与公开必验共同发现 5 个，各自额外发现 3 个，合用能将这 11 个版本全部与完整参考版区分开。

第 07 题最能说明原因。只更新 `schema.py` 和 `utils.py`，批量校验已拒绝生成器，但元组和嵌套字段仍会接收无序集合或迭代器。此时固定示例和隐藏终审都通过，公开必验发现两处问题。换成 `fields.py` 和 `utils.py`，字段检查全部通过，批量加载仍会消费生成器。第 09 题只更新 `container.py` 时，顶层写出保留单引号，普通表和内联表仍会改写引号。

这次比较固定了测试函数数量、候选字节、镜像和执行环境。各函数内部的输入个数、断言数量和涉及的调用路径不同，因此无法分离“更多输入”和“换了检查路径”各自的贡献。24 个组合只来自 6 个修复，组合之间有依赖。两组各发现 8 个，单看总数没有优劣。若后续要删减检查，应在独立修复上重新验证两组独有的检出能力。

## 复验条件

在项目开发环境中准备上述固定镜像。下列命令从仓库根执行，首次缺少裸仓时 `--fetch` 会访问公开 GitHub，缓存齐全后可省略。输出使用新目录。

```powershell
$work = (New-Item -ItemType Directory -Force -Path .tmp_sandbox/upgrade/odd-runtime).FullName
$env:TEMP = $env:TMP = $env:TMPDIR = $work
$env:PYTHONUTF8 = $env:PYTHONDONTWRITEBYTECODE = "1"
$env:PYTHONPATH = (Resolve-Path -LiteralPath src).Path
python -m scripts.blind_suite --ids 01 03 05 07 09 11 13 15 17 19 21 23 --output .tmp_sandbox/upgrade/odd-rebuilt --fetch
```

上面的命令复验父版和完整参考版。部分修复按下列步骤另做对照。

1. 用 [`source_files`](../../scripts/blind_git.py) 读取每个跨文件题的父版本及生产差异，逐个对照 `suite.json` 中的 `production` 和 `changed` 摘要。按题号升序、子集大小升序、`case.json` 中 `changed` 的组合顺序枚举。
2. 从该题父版本新建 `SandboxWorkspace`，冻结基线并核对原版候选摘要。只复制所选 Git 对象，在 `changes` 中记录每个文件的前后字节，再用 [`freeze_candidate`](../../src/agent_harness/sandbox/candidate.py) 冻结。检测到基线、测试或环境摘要变化就停止。
3. 每个范围使用一次独立的 `candidate.workspace`，沿用 [`run_checks`](../../scripts/blind_checks.py) 的 pytest 参数、90 秒超时和隐藏文件摘要校验。某一范围收集失败时仍在新副本中运行另两个范围，分别保存 legacy JUnit。退出码 2 核实为收集时导入失败。退出码 0、1 核对两个预期实例和断言位置，把未处理的异常单列。只在两组公开检查都完整运行且没有未处理异常时比较行为断言。

不同版本的同一项目可能共享历史代码，公开修复也可能已进入模型训练材料。题面、索引、缓存和历史经验需按试次隔离，本文及参考资料只供复验使用。以上数据来自真实代码运行，模型请求为零，不能据此推断模型交付率或协作收益。
