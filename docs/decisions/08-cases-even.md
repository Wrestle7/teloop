# 08　从真实发行包检查构建和安装结果

双号 12 题分别取自 Flit 和 installer，各 6 题。在两道跨模块构建题上，直接读取配置发现了 28 份不完整修复中的 14 份。调用构建入口并核对产物，能发现全部 28 份。**构建题以产物为验收依据**，配置检查用于定位名称冲突、非法规则和输入错误。此次比较未调用模型。

## 题目和实测

每道题对应一个不同的上游修复。下表链接指向修复提交，[各题目录](../../benchmarks_real/blind/v1/cases) 中的 `case.json` 固定了修复与父提交的完整 SHA、导出范围、实现文件和公开要求。表中最后一列只统计父版本的公开必验项，分母为实际执行数。

| 题 | 上游修复 | 实现文件数 | 使用者能检查的结果 | 父版必验失败 |
| --- | --- | ---: | --- | ---: |
| 02 | [Flit 0ed0c71](https://github.com/pypa/flit/commit/0ed0c7159f73116f68aec010f84b46d0b94cc04c) | 1 | 普通和可编辑 wheel 的清单能读回带标点的资源路径、摘要与长度 | 2/2 |
| 04 | [installer 525c09f](https://github.com/pypa/installer/commit/525c09f2803d70a3559b0667ac9e7b639834d244) | 2 | 文件名大小写有别时仍能定位、核验并安装顶层发行元数据 | 2/2 |
| 06 | [Flit c404ea3](https://github.com/pypa/flit/commit/c404ea36f883ba6101581d943844d2986ec2bf28) | 4 | 模块外资料在 wheel 和源码包中保留正确的层级与字节 | 2/3 |
| 08 | [installer a86f4f7](https://github.com/pypa/installer/commit/a86f4f7cffab4d254d7b7ebb109d6a063c5a176f) | 1 | 反序输入的安装清单字节一致，脚本相对路径可解析 | 2/2 |
| 10 | [installer fcc0d6f](https://github.com/pypa/installer/commit/fcc0d6f14f99974316c2e490cead07a9a0b7a6ac) | 1 | 真实命令一次安装多个 wheel，各包共享编译和路径选项 | 2/2 |
| 12 | [Flit b7a4b87](https://github.com/pypa/flit/commit/b7a4b876cca14b04872426a705710ddfbb66d425) | 4 | 纯存根包的构建依赖查询、wheel 和源码包都可用 | 2/2 |
| 14 | [Flit 666e3c2](https://github.com/pypa/flit/commit/666e3c2aa432d3d9e97a0a30dae2c675d8b12855) | 1 | 标准解析器能分开读取导入名、各级命名空间和正文 | 2/2 |
| 16 | [installer 7f25a1a](https://github.com/pypa/installer/commit/7f25a1adbf76532fc20b7e55d2869a4607fd20d0) | 4 | 安装后工具有执行位，普通资源和清单无执行位 | 1/2 |
| 18 | [installer 0b003fa](https://github.com/pypa/installer/commit/0b003fab8e86fcf569ab7a6cbf9cf19b3a08f3f1) | 2 | 显式覆盖会刷新脚本和清单，默认仍拒绝冲突 | 1/2 |
| 20 | [Flit 19781c4](https://github.com/pypa/flit/commit/19781c425f56c9435dd17ead9a8d299f448de1b0) | 2 | 两种配置中的组名和条件标记一致，规范化重名被拒绝 | 3/3 |
| 22 | [Flit d02b72e](https://github.com/pypa/flit/commit/d02b72eec545ecac8cf4031463f43e455f996e31) | 1 | 许可证路径可含空格，通配符能匹配且重复命中只列一次 | 1/2 |
| 24 | [installer 587880a](https://github.com/pypa/installer/commit/587880a162db56e34013d139e662b75a2305b2a2) | 1 | Windows 和混合分隔符的清单条目能重新对应归档成员 | 2/2 |

12 份父版各有一个公开目标失败、一个相邻回归通过。26 项必验中 22 项失败、4 项通过。使用不同输入或路径的独立终审也逐题一红一绿。全部 46 个失败都定位到真实行为断言。仅换上游实现文件后，24 个公开实例、26 个必验实例和 24 个终审实例共 **74/74 通过**。每组在独立副本中运行，公开回归还核对导入模块在当前工作树内。下载失败、依赖错误、漏收集和跳过均不能记作复现。

分层按上游修复在所测分发包中的实现差异确定。6 题单文件，6 题跨文件，后者的构建、兼容和调用链各 2 题，3 题涉及 4 个实现文件。06 只取独立分发的 `flit_core`，同一提交里另一个分发包的 `flit/install.py` 不参与。12 的 `.pyi` 是输入，实际修复的是四个运行时模块。16 覆盖归档读取、安装调度、写入和文件模式处理。候选补丁无需复刻同样的文件数。

## 两种检查怎样对照

每题用完全相同的父版本、修复版本和项目输入。以 `changed` 所列文件为单位，逐个组合父版与修复版的原始 Git 字节。四个文件产生 16 版，含一个父版、14 个非空且不完整的组合、一个完整参考。每版都运行下面两种检查，不对实现作手工改写。两个父版均被两法拒绝，两个完整参考均通过。表中的检出率只以 14 个部分组合为分母。

| 题目 | 单独调用 `read_flit_config` | 公开构建入口与实物 | 单函数漏过的原因 |
| --- | ---: | ---: | --- |
| 06 外部数据目录 | 7/14 | 14/14 | 4 版生成的至少一种包缺少资料，3 版调用了尚不存在的目录遍历接口 |
| 12 纯存根包 | 7/14 | 14/14 | 4 版查询依赖时仍尝试读取运行时入口，2 版源码包仍要求该入口，1 版缺少模块的存根标记 |

**06 的复验输入。** 取 [公开目标](../../benchmarks_real/blind/v1/cases/06/test_public.py) 创建的目录，把原 README 复制到 `assets/share/doc/README.rst`。单函数检查读取的资料目录解析后是否等于项目下的 `assets`。另一组调用 `buildapi.build_wheel` 和 `buildapi.build_sdist`，用 `zipfile` 与 `tarfile` 分别查找唯一的 `.data/data/share/doc/README.rst` 和 `/assets/share/doc/README.rst` 后缀并逐字节核对。按照 [06 文件顺序](../../benchmarks_real/blind/v1/cases/06/case.json)，用数字表示换入修复版的文件序号。只有 2、12、123、124 的配置正确但成品缺件。23、24、234 则在构建中报接口错误。

**12 的复验输入。** 使用 [公开必验的项目生成函数](../../benchmarks_real/blind/v1/cases/12/test_requirements.py) 生成 `src/jaraco_functools-stubs` 及静态元数据。单函数检查解析的模块名是否为 `jaraco_functools-stubs`。另一组先要求 `get_requires_for_build_wheel()` 返回空列表，再构建两种包，逐字节检查 `__init__.pyi` 和 `py.typed`。源码包保留 `src/`，wheel 去掉该层。按照 [12 文件顺序](../../benchmarks_real/blind/v1/cases/12/case.json)，3、23、34、234 在依赖查询时找不到运行时入口。13、123 在源码打包时拒绝缺少该入口的包。134 在源码打包时缺少存根标记。

这里把构建途中由实际实现触发的接口异常、业务拒绝和成品断言失败分别记录。它们都使该组合无法交付。父版的正式复现仍须命中指定目标断言。两题的终审也独立检查了源码包，避免仅生成正确的 wheel 就通过终审。

## 多做一次构建的代价

在每题完整参考上，先把源码复制到同镜像的 Linux 临时盘。每种检查预热一次，交替交换执行顺序，共测 24 对。每次重新准备相同输入，使用单调计时器记录从创建临时项目到关闭产物和清理的时间。下表单位为毫秒，P95 使用包含端点的线性插值。容器启动、模块首次导入和宿主机传输不计入。

| 题目 | 配置 P50 | 配置 P95 | 产物 P50 | 产物 P95 |
| --- | ---: | ---: | ---: | ---: |
| 06 | 1.16 | 1.28 | 15.83 | 18.99 |
| 12 | 1.21 | 1.84 | 3.18 | 3.88 |

完整构建的额外时间换来了对跨模块交接和最终文件的直接核验。两题都来自同一项目，部分组合共享大量代码，28 个组合不能当成 28 道独立题。这里没有测模型交付率，也不能据此估计生产项目的构建时间。

## 来源、环境和复验边界

[Flit 许可](https://github.com/pypa/flit/blob/13792b5748463f1f5d37bae954e4b44d4ccb341c/LICENSE) 为 BSD-3-Clause，随源码保留 [内嵌 tomli 的 MIT 许可](https://github.com/pypa/flit/blob/13792b5748463f1f5d37bae954e4b44d4ccb341c/flit_core/flit_core/vendor/tomli-1.2.3.dist-info/LICENSE)。[installer 许可](https://github.com/pypa/installer/blob/49a3540168a9b8e607945d9af670916aadda4b1e/LICENSE) 为 MIT。题面和三组测试独立编写，仅在本地导出必要生产文件及许可、构建资料。旧题曾把 flit_core 当作构建依赖，旧题的待修项目没有 Flit 或 installer。公开上游修复可能进入过模型训练集，盲测隔离限于当前评测提供的材料。

安装输入取自镜像内 `ensurepip` 自带的 [pip 24.0](https://pypi.org/project/pip/24.0/) 和 [setuptools 79.0.1](https://pypi.org/project/setuptools/79.0.1/)。其两个 wheel 的 SHA-256 依次为 `ba0d021a166865d2265246961bec0152ff124de910c5cc39f1156ce3fa7c69dc` 和 `e147c0549f27767ba362f9da434eab9c5dc0045d5304feb602a0af001089fc51`。存根与嵌套模块取自 setuptools 内的 [jaraco.functools 4.0.1](https://pypi.org/project/jaraco.functools/4.0.1/)。这些输入与重打的包不进发布目录。

16 使用镜像的 `wheel 0.46.3` 把真实 pip 启动脚本打入 [wheel 数据目录](https://packaging.python.org/en/latest/specifications/binary-distribution-format/#the-data-directory)。Windows 绑定挂载把普通 LICENSE 显示为 0777，直接封装会误带执行位。测试在 Linux 临时盘复制其原始字节，并在安装前核实输入包中普通文件和可执行工具的模式。24 使用标准 CSV 写入从真实 [RECORD](https://packaging.python.org/en/latest/specifications/recording-installed-packages/#the-record-file) 转换的 Windows 路径，在 Linux 中验证读取与核验。两题均未运行 Windows 启动器。20 使用镜像中的 `packaging 26.3` 解析已写入成品的依赖条件。

正式验收使用 [盲测集 v1 指定的镜像和构建器](../../benchmarks_real/blind/v1/README.md)，容器为 Linux amd64、Python 3.11.16、pytest 8.3.4，网络关闭。Windows 主机先用 Python 3.11.16 分批验收，再用 Python 3.12.15 重建并重跑全部 12 题。生产文件、参考、题面、测试摘要和逐项结果均与[冻结记录](../../benchmarks_real/blind/v1/verification.json)一致。以下命令在仓库根目录运行，首次需要准备原镜像和公开仓库缓存，缺缓存时可加 `--fetch`。重复验收需使用新的输出目录。

~~~console
python -m scripts.blind_suite --ids 02 04 06 08 10 12 14 16 18 20 22 24 --output .tmp_sandbox/upgrade/even-v1
~~~

这条命令核对父版和参考版。双号子集整份报告的摘要为 `3052c5dee8a2e5ee7e3587b511a45b3e1587161bec613cd93a3ca9c1de23f2f7`，只对其中的 `tasks` 调用 `manifest_digest` 得到 `b504cd390ff9b540d21145e025156a3ac8f12ff685f8db7bf7a58e40f29f100b`。

复做部分组合时，可用 [source_files](../../scripts/blind_git.py) 取父版文件与变更字节，按上文序号将所选文件装入新副本，在同一断网镜像内运行两种检查。例如 06 的 124 只取 `common.py`、`config.py`、`wheel.py` 的修复字节，`sdist.py` 保留父版。这时配置和 wheel 都正确，但源码包缺少资料。部分组合和计时不写入正式冻结结果。
