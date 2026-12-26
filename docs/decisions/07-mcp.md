# 07　MCP 工具发现、授权与运行成本

进程内工具仍为默认。`--use-mcp` 只启用原有的内置只读桥。外部进程由管理员预先登记，任务只能选择服务 ID。工具发现提供名称和参数描述，权限来自管理员清单及运行时策略。工具多、启动慢或登记了写能力时，扩大授权不会解决这些问题。

## 从登记到实际调用

| 阶段 | 可核查的事实 | 还不能推出的结论 |
|---|---|---|
| 登记 `registered` | 服务 ID、绝对命令、固定参数和逐个工具的 `read_only` 已通过校验 | 程序能启动，或库中其他工具也获得权限 |
| 探测 `probed / available` | 在空工作副本启动，完成握手、分页发现、授权交集及参数模式检查 | 目标仓库的读取会成功 |
| 装配 `loaded` | 当前任务确实重新发现并注册了指定工具 | 模型一定见到或选择了全部工具，工具菜单可能按预算裁剪 |
| 派发 `called` | 通过参数、运行权限和路径检查，执行前写入 `mcp_called` | 服务一定接收或成功返回。进程中断或超时仍须检查结果事件 |

`doctor --mcp-config PATH --probe-mcp`、`managed capabilities --probe-mcp` 与 `GET /api/v2/capabilities?probe_mcp=true` 使用同一探测实现。缺少探测参数时只读登记信息，不拉起进程。托管服务由 `teloop serve --managed --mcp-config PATH` 加载清单，用户在控制台选择，或给 `teloop managed create` 传入 `--mcp-server ID`。本地 `teloop run` 同时传入登记文件和所选 ID。外部服务不进入离线评测入口。

版本 4 数据库为装配、调用及经验记录增加独立表。升级前保留旧库一致性备份。工具实际派发和装配的投影与事件游标在同一事务中更新。详情只合并同一所有者、同一根任务、截至指定代次的记录。清理已消费的事件后，仍可查到本任务用过的工具。能力和历史详情不传命令路径、启动参数、工作目录、环境变量、工具输入及输出正文。

## 为什么不能直接注册全部发现项

1. 内置桥固定为 `read_file` 与 `grep`，只允许替换相同的只读处理器。外部工具带 `mcp__服务ID__工具名` 前缀。两个服务都提供 `read_file` 时互不覆盖，进程内同名工具仍然可用。没有逐项授权不装配，发现缺项、重复 ID 或重复工具名时拒绝。受保护的写入、执行、审批和验收能力不能借外部工具名注册。
2. 用 jsonschema 检查原始输入模式、嵌套结构与数值限制。没有额外字段声明时默认拒绝未声明字段，不隐式转换字符串数字。引用解析无网络回退。工具声明可写、破坏性操作或参数结构不受支持时拒绝。只读声明本身不能证明第三方程序安全。
3. 以独立工作副本为外部进程的当前目录，`{workspace}` 替换为该目录。环境只保留运行必需的系统项，主目录、临时目录和应用配置目录另行分配。不继承项目 PYTHONPATH、模型密钥或用户指定环境字典。排除私有目录、链接、常见凭据文件、隐藏检查及参考材料文件名。参数校验递归拒绝越界和私有路径。只同步主任务登记的变更，忽略外部进程自己产生的文件。
4. 管理员需信任可执行程序、入口脚本及其依赖。禁止显式传入源仓库、其上级目录或内部路径，使用受控占位符传递副本。配置不接受 shell、内联程序、凭据参数或任意环境变量。文件名筛选无法发现公开源码中内嵌的全部秘密。stdio 子进程仍以本机账户运行，工作目录与环境过滤不能限制恶意程序主动读取主机或访问网络。处理不可信工具需要另行部署操作系统级隔离，不能直接登记。
5. 新 CLI 进程或托管服务重启时读取管理员配置，已启动的会话固定使用本次清单。命令和显式入口文件在登记时计算摘要，启动前再核对。任务绑定选中的服务器、命令、参数和权限，检查点再固定已授权的实际工具描述与参数模式。即使命令不变，真实服务将 `head` 上限从 40 调到 20，原检查点也会拒绝续跑。清单不包含运行库的所有间接依赖，管理员仍需锁定部署版本。原内置桥沿用已有工具清单指纹，未选外部服务时不增加外部绑定字段。

## 三种读取方式的实测

Windows 上使用 Python 3.11.16、MCP Python SDK 1.30.0、jsonschema 4.26.0、Node.js 24.22.2 和 `@modelcontextprotocol/server-filesystem` 2.6.0。固定公开限流题的 `src/limiter.py`，SHA-256 为 `f57321efadbe08a6696015cf5117638e240ef3432d2a9e1b76ad288ce6bfc48f`。每轮依次测三种方式，轮换顺序共 3 轮。每种方式都经同一个 `ToolRegistry` 和权限策略，逐行核对文件内容，退出后复查文件字节不变。下表为各阶段时长的中位数，单位毫秒。

| 方式 | 装配与发现 | 首次读取 | 顺序 12 次 | 每批 4 路共 12 次 | 关闭与回收 |
|---|---:|---:|---:|---:|---:|
| 进程内 `read_file` | 0.037 | 1.115 | 11.794 | 12.287 | 0.003 |
| 内置 stdio `read_file` | 2052.909 | 3.960 | 38.934 | 33.831 | 99.924 |
| 官方文件服务 `read_text_file` | 381.088 | 9.713 | 33.941 | 22.509 | 16.159 |

装配从创建工具注册表开始，包含实际握手、发现以及外部副本的创建与入口复核。共同的原始任务副本与初次登记清单在计时前准备。顺序与并发两列是 12 次合计。关闭包含协议退出及附加副本回收。进程内和内置桥带行号，外部按原文核对。该小文件上，四路并发能摊薄外部往返开销，仍有明显的进程启动成本。各语言实现、操作系统缓存、仓库体积和调用内容都会改变这些结果。保留进程内默认路径，在需要独立协议或既有受信工具时按需装配。

测试使用两个独立 FastMCP 文件服务，覆盖同名、权限缺项、原库路径拒绝、入口文件移位、数值越界、跨版本读取和清理后可查。检查子进程 PID、私有环境变量是否存在和主目录归属，不读取任何真实密钥值。Windows 上取消握手时，子进程可能短暂持有工作目录句柄。临时目录只对 WinError 5、32、145 做 6 次有限重试，累计等待上限 1.26 秒，最后一次失败仍上报。专门用子进程确认当前目录后实际触发 WinError 32，释放句柄后检查目录已删除。

## 复验

使用已安装项目开发环境。下例在独立目录安装固定版本的公开文件服务，禁用安装脚本。部署使用事先审核的入口和命令，无需每次联网安装。

```powershell
$work = (New-Item -ItemType Directory -Force .tmp_sandbox/mcp-check).FullName
$env:TEMP = $env:TMP = $env:TMPDIR = $work
$env:NPM_CONFIG_CACHE = "$work/cache"
$node = (Get-Command node).Source
npm.cmd install --prefix "$work/vendor" --ignore-scripts --no-audit --no-fund --no-package-lock "@modelcontextprotocol/server-filesystem@2.6.0"
$entry = "$work/vendor/node_modules/@modelcontextprotocol/server-filesystem/dist/index.js"
python -m scripts.compare_mcp_catalog --node $node --entry $entry --rounds 3 --calls 12
python -m pytest tests/test_mcp_catalog.py tests/test_mcp_bridge.py tests/test_mcp_startup.py tests/test_managed_cancel.py -q --basetemp="$work/pytest"
```

将已核对的绝对路径写入管理员持有的 UTF-8 JSON 文件。下例沿用复验中的文件服务，只授权文本读取。正式登记把入口放在所有任务源仓库之外。

```powershell
$server = @{
  id = "docs"
  command = $node
  args = @($entry, "--read-only", "{workspace}")
  permissions = @{ read_text_file = "read_only" }
}
@{ servers = @($server) } | ConvertTo-Json -Depth 5 | Set-Content -Encoding utf8 "$work/mcp.json"
teloop doctor --mcp-config "$work/mcp.json" --probe-mcp --json
```
