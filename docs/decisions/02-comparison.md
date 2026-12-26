# 原生异步调用和 LangGraph 在同一项仓库任务上的对照

## 为什么保留原生异步执行？

CLI、网页与评测器首先要共享一份运行配置，保证所有读写都发生在同一工作副本，并在退出时依次释放模型、MCP 和副本。[共享运行器](../../src/agent_harness/runtime/executor.py)把这一生命周期交给异步上下文。对照中两个调度方案都能得到一致的检查证据，额外引入图执行器也仍需要这套资源管理。

当前四步检查是固定串行路径。保留原生 `await` 可以让执行顺序、权限检查和清理责任直接从调用点读出。选择的主要依据是职责边界和维护成本。实测数据不足以判定哪一方端到端更快。

## 如何保证双方工作量相同？

[实验脚本](../../scripts/compare_runtime.py)只使用真实的 [INI 题库任务](../../benchmarks/task_02_ini_parser/task.json)。每轮从相同配置新建工作副本，核实没有隐藏测试。两组按相同顺序调用同四个函数。

1. 通过已注册的 `read_file` 读取 `src/parser.py`，计算工具返回内容的摘要。
2. 询问实际写权限策略能否修改 `tests/test_parser.py`，确认策略拒绝写入。
3. 通过 `run_pytest` 运行 `test_basic_sections_and_comments`，要求退出码为 0。
4. 由独立验收器运行完整公开测试，核实原始仓库的引号和等号两项失败都出现，退出码为 1。退出码异常或未发现对应失败立即停止实验。

对照组通过 [LangGraph StateGraph](https://docs.langchain.com/oss/python/langgraph/graph-api) 串联四个节点。图状态只传递路径与结果，共享会话由运行上下文提供。图只编译一次。调度区间从进入四个节点前开始，到返回最终证据结束，减去各节点实际执行时间。总时长另计工作副本创建、运行和退出清理，不含解释器启动、导入、配置创建及图编译。

## 现场数据

Windows、Python 3.11.16、pytest 9.2.0、LangGraph 1.3.6。关闭 pytest 第三方插件自动加载，避免对照库引入额外插件启动开销。预热一对后，按原生先、图先交替顺序测 8 对。每一对均使用同一虚拟环境。共 18 份副本，包括预热，均完成清理。每轮读取内容摘要、写保护、局部通过和整体验收失败结果一致。未请求模型。

| 项目，单位毫秒 | 原生中位数 | LangGraph 中位数 | 每对图减原生的中位数 |
|---|---:|---:|---:|
| 装配 | 13.932 | 13.637 | −0.670 |
| 节点工作 | 1,542.613 | 1,526.500 | −21.010 |
| 调度及状态传递 | 0.010 | 2.177 | +2.166 |
| 退出清理 | 1.641 | 1.738 | +0.150 |
| 总耗时 | 1,558.128 | 1,544.253 | −19.231 |

图单次编译耗时 1.338 毫秒。图的调度代价在 8 对中均较高，全流程则有 5 对较快、3 对较慢。逐对总差从 −73.637 到 +122.453 毫秒，波动远大于调度差。按对求差再取中位数，与两个独立样本中位数相减是不同的统计量。

| 轮次 | 先运行 | 原生调度 ms | 图调度 ms | 原生总时长 ms | 图总时长 ms |
|---|---|---:|---:|---:|---:|
| 1 | 原生 | 0.0090 | 2.2677 | 1561.2913 | 1551.3290 |
| 2 | 图 | 0.0097 | 3.3255 | 1490.2505 | 1540.2540 |
| 3 | 原生 | 0.0121 | 2.1280 | 1576.6678 | 1503.0306 |
| 4 | 图 | 0.0093 | 2.2333 | 1484.3763 | 1606.8296 |
| 5 | 原生 | 0.0129 | 2.1216 | 1550.7669 | 1515.1450 |
| 6 | 图 | 0.0111 | 2.1793 | 1667.4830 | 1711.7475 |
| 7 | 原生 | 0.0111 | 2.1752 | 1576.7521 | 1548.2515 |
| 8 | 图 | 0.0093 | 2.0793 | 1554.9643 | 1524.3508 |

隔离环境先按照项目开发和服务依赖安装，共 50 个发行包。加入 LangGraph 后为 71 个，现有版本均未被卸载，`uv pip check` 通过。增量仅代表本机器当次解析结果，无法直接折算成内存或启动延迟。主项目依赖中没有加入 LangGraph。

## 三个入口如何验收？

[独立回归](../../tests/test_runtime_consistency.py)调用各入口实际使用的 `build_cli_spec`、`build_web_spec`、`build_trial_spec`。显式对齐自动批准 pytest 和保护评测材料的策略，分别检查本地工具和真实 stdio MCP。剔除来源及其绑定摘要后，对比生效配置、工具定义、权限表和公开测试快照，并实际读取同一源码。常规工具组还在三个独立工作副本上执行公开验收。另测嵌套配置修改、预算上限、服务强制 Docker 以及取消已打开的 MCP 会话。

[调用图回归](../../tests/test_navigation_reuse.py)还从项目源码追踪包导出。CLI、Web 和评测器各自引用一次统一的 `open_run`。记忆管理器的构造位置在执行器内部，三个入口不得再直接构造。该图能定位显式调用，动态工厂和执行时权限仍靠上述真实装配测试核对。

## 何时重做选型？

本次对照没有比较模型正确率、Token、并行扇出、跨进程恢复或多机部署。若后续需要让多个独立分支单独暂停、重试、合流或恢复，可以再比较 [LangGraph 检查点](https://docs.langchain.com/oss/python/langgraph/persistence)与项目状态恢复机制。届时必须同时核对工作区字节、授权版本、外部副作用与已计费请求是否重复执行。

## 如何复跑？

在仓库根目录用独立虚拟环境执行。下面使用 PowerShell 和 uv，选中的解释器需要是 Python 3.11。测试输出是包含逐对原始耗时的 JSON。

```powershell
$dir = (New-Item -ItemType Directory -Force .tmp_sandbox/upgrade/c2).FullName
$env:TEMP = $dir
$env:TMP = $dir
$env:TMPDIR = $dir
$env:UV_CACHE_DIR = Join-Path $dir 'uv-cache'
$env:PYTHONPATH = (Resolve-Path src).Path
$env:PYTHONUTF8 = '1'
$env:PYTHONDONTWRITEBYTECODE = '1'
uv venv --python 3.11 "$dir/lab"
$python = "$dir/lab/Scripts/python.exe"
uv pip install --python $python --extra dev --extra service -r pyproject.toml
uv pip install --python $python langgraph==1.3.6
uv pip check --python $python
& $python -m pytest -p no:cacheprovider tests/test_runtime_consistency.py
$env:PYTEST_DISABLE_PLUGIN_AUTOLOAD = '1'
& $python -m scripts.compare_runtime --pairs 8
```
