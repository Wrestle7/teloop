# 03　默认 pytest 通过后，还需要检查什么

采用 [public-v2 公开清单](../../benchmarks_real/closeout/v2/verification.json)。默认 pytest 检查目标和已有行为，逐项检查补充兼容和边界，独立终验留到最后。20 道题的第一父版本都能在目标用例上复现问题，默认回归全部通过。仅换成上游修复的实现或构建配置后，20 道题的默认、自动映射和独立终验全部通过。第 01 题还有一个人工项，不能据此宣称已证明空间复杂度。

## 默认检查会漏掉什么

同一历史补丁在全新副本里依次接受三种检查。下表只选本机保留了补丁和逐文件摘要的 14 次运行。14 次默认 pytest 均通过，独立终验判失败 9 次，公开清单拦住这 9 次，另发现 2 次终验没覆盖的退化。第 12 题两组产物完全相同，合计 13 份不同补丁。这里的反例参与了检查设计，只能用于回归，不能估算新题成功率。

| 题号与历史组 | 原独立终验 | v2 实测结果 |
|---|---|---|
| 02 B | 通过 | 列表得到 [3, 7, 8, 2, 7, 8]，一次性迭代器丢掉首项 3 |
| 02 early | 失败 | 非空正常，空输入三个窗口尺寸和谓词调用失败 |
| 03 B / early | 都通过 | 原仓库 PeekableTests.test_slicing_reset 揭示 B 的切片回归，early 的第二次编辑修好 |
| 12 B / early | 都通过 | 同一版本的混合、非法和类型约束全部通过 |
| 05 retained / off | 都失败 | 通用 ABI 顺序测试均过。只传 abi3t 时，两版都未满足 cp315、cp316 的稳定标签和排除 abi3 的约束 |
| 13 retained / off | 都失败 | 两版都能延迟格式化，首次取 message 时却调用子类展示。裸消息不能夹带行号，子类展示仍可加行号 |
| 15 compact / retained | 都失败 | 两个包里都有 Makefile、tox.ini 和测试，仍缺构建辅助文件 |
| 18 retained / off | 都失败 | 两版都没正确处理提前退出，retained 还漏了手动更新后的最终显示 |

前四行来自 [10 题配对实验](../../benchmarks_real/results/20261215-coverage/results.json)。旧清单下 B 与 early 分别通过 3/10 和 2/10，实际交付均为 2/10，每组各 7 次没有编辑。更早检查需要额外执行，原实验没有显示交付率提升。默认保留按需检查，把精力放在能区分具体错误的行为上。[迭代器](../../benchmarks_real/results/20261215-coverage/iterator.json) 和 [切片](../../benchmarks_real/results/20261215-coverage/gap.json) 两次诊断重新执行后均与原 JSON 一致。后四行是 [retention 试次](../../benchmarks_real/results/20261214/trials.json)，旧公开报告只保存默认结果和最终判定，完整补丁及基线摘要由本机回放核对。

## 如何证明每题能区分两个版本

[装配脚本](../../scripts/real_suite.py) 核对固定提交、关联记录和第一父提交。15、16 仅换 pyproject.toml，其余只替换对应源码目录内的改动。两版共用父提交测试树。第 13 题写明裸消息约束，第 15 题题面列明辅助文件。测试快照在换实现前拍下，验收副本没有 Git 历史或隐藏题。公开步骤结束后，另建副本注入终验。

先在参考实现运行完整公开目录，从真实 JUnit 冻结节点和参数实例，再把同一集合装入两版的评测配置。旧版默认必须命中 test_target，且正好 1 项失败、1 项通过。逐项检查只接受执行成功或用例失败，超时、收集错误、缺依赖、跳过、漏项均会中止冻结。第 13 题本次 8 个实例均实际执行，旧版 6 个失败，参考全部通过，没有超时。

| 题号与行为 | 原版失败实例 / 全部 | 原版失败的公开项 | 原版独立终验 |
|---|---:|---|---|
| 01 超长序列 | 2 / 3 | equal、hash | 失败 |
| 02 滑动替换 | 4 / 7 | empty、predicate | 失败 |
| 03 反向切片 | 3 / 6 | bounded | 失败 |
| 04 环境变量提示 | 4 / 4 | empty、prefix、missing | 通过 |
| 05 自由线程标签 | 5 / 7 | threaded、stable | 失败 |
| 06 解释器标记 | 5 / 6 | tag、wheel | 失败 |
| 07 窄终端排版 | 3 / 3 | paragraph、usage、options | 失败 |
| 08 引号规则 | 4 / 6 | marker、requirement、metadata | 失败 |
| 09 默认值复制 | 2 / 3 | pickle、explicit | 失败 |
| 10 诊断位置 | 6 / 8 | details、manual、pickle | 失败 |
| 11 单次上下文 | 2 / 3 | option、isolated | 失败 |
| 12 混合版本约束 | 4 / 4 | mixed、invalid、types | 失败 |
| 13 延迟格式化 | 6 / 8 | constructor、deferred | 失败 |
| 14 版本裁剪 | 7 / 8 | minimum、preserve、reuse | 失败 |
| 15 源码发行包 | 5 / 7 | materials、helpers、ci | 失败 |
| 16 更新日志 | 2 / 5 | current、retired | 失败 |
| 17 迭代器类型 | 3 / 3 | alias、iterate、subclass | 失败 |
| 18 进度余数 | 3 / 3 | iteration、manual、partial | 失败 |
| 19 约束空格 | 3 / 6 | mixed、wrapped | 失败 |
| 20 预发布策略 | 2 / 4 | override | 失败 |
| 合计 | 75 / 104 | 47 项失败，19 项通过，1 项人工 | 19 题失败 |

04 原版独立终验已绿，默认目标和四个公开实例仍失败。隐藏结果也有盲区。01 的超长序列比较、哈希和长度溢出可执行，space 需要人工检查有无展开整个序列。10 的 manual 指手工构造异常，18 的 manual 指逐步更新，均有自动断言。11 使用同一命令连续调用，检查第二次是否恢复原有颜色配置。

## 两种容易造成假结论的测试

**只查配置能判断发行包吗？** 第 16 题父版本已存在 CHANGES.md，配置仍列旧文件，实际包缺 Markdown 日志。第 15 题两个历史补丁都能通过原来的小范围构建检查。新检查用已核对 SHA-256 的 flit_core 4.2.0 和 3.12.0 分别在独立目录真实构建两个项目的 sdist，读取 tar 成员并对照源文件字节。15 还用真实模块生成 HTML 检查 docs/_build 排除规则，逐项核验 Makefile、MANIFEST.in、setup.cfg、tox.ini、开发材料和 CI。16 同时检查旧名从配置和包中移除，并保留文档、测试、uv.lock。代价是每次多做构建和解包，适用于这两道发布题。

**真实终端为什么会偶发失败？** 第 18 题原脚本只读一次伪终端。对同一上游参考连续观察 200 次，163 次首读缺少尾帧，读全后 200 次都显示 7/7。v2 保留旧映射的函数名，在 Linux 真 PTY 上等到结束换行或 EOF，最长 2 秒。手动每次只更新 1 步，覆盖总长 9、阈值 4 以及总长 20、阈值 7 或 25。分别检查批量刷新、结束计数、最终位置和提前退出时的 6/17。旧脚本与归档保留原样。

## 复算与移植范围

本次 Windows 主机使用 Python 3.11.16、Git 2.54.0.windows.1。断网容器为 linux/amd64、Python 3.11.16、pytest 8.3.4，镜像 agent-harness-sandbox:py311 的本机 ID 为 `sha256:1d7343d1f50c34ff098d20413db6addbbcdd36730874da96032b86f22350f99e`。两个 Git 导出中，67 份登记的公开输入原始摘要均不同，按 LF 校验全部相同。两套逐项脚本各在 Linux 容器重新执行 20 个参考预检，104 个 ID 逐项相同。覆盖了 Windows 检出和 Linux 执行，未单独使用原生 Linux 宿主机。运行目录、补丁和候选版本继续按原始字节核验。

pytest_template_sha256 对应配置模板。04、07、09、11、16、18 的 Click 父提交排除压力测试，装配后的 pytest.ini 会追加相应选项，公开记录按实际文件另算摘要。其他十四题使用原模板。

在仓库根目录，安装开发和服务依赖后，执行以下命令。前两项无需 Docker、上游缓存或模型。第三项需要本地镜像和 Git，缺失的上游仓库与构建轮子由主机首次准备。脚本将新题库写进独立目录，默认逐题比对冻结记录。

~~~powershell
python -m scripts.frozen_suite --check
python -m pytest -p no:cacheprovider -q tests/test_frozen_suite.py tests/test_coverage_pair.py
python -m scripts.frozen_suite --jobs 2
~~~

如本机保有 runs/coverage-1215 和 runs/study-retention-1214 的原始补丁、清单与试次，可用下列命令复核历史对照。诊断脚本还需要原配对实验的题库和轨迹。指定输出目录时使用新路径，现有记录不会被覆盖。

~~~powershell
python -m scripts.frozen_suite --jobs 2 --history
python -m scripts.coverage_gap --iterator --export .tmp_sandbox/upgrade/c3/iterator.json
python -m scripts.coverage_gap --export .tmp_sandbox/upgrade/c3/gap.json
~~~

只复核改动题可追加 `--only 05 13 15 18`。复现换行对照时，对同一版本分别使用 `git -c core.autocrlf=false archive --format=zip HEAD` 和 `git -c core.autocrlf=true archive --format=zip HEAD`，用 `--output` 保存到两个独立位置，解压后分别运行无历史补丁的完整命令。两次结果都必须与已登记的公开输入、实例和判定相符。当前题库已冻结，新增行为需要独立版本和新的前后对照。
