# 01　为什么保留 setuptools，并将 MCP 纳入基础安装

目标是让全新安装的 `teloop` 和 `agent-harness` 都能启动，基础安装能发现只读 MCP 工具，服务安装能提供控制台。两条发行路径都必须满足这些要求，包括直接构建的 wheel，以及先生成 sdist 再构建的 wheel。

## 相同的源码交给不同的构建后端会发生什么

在 Windows x64、CPython 3.11.16 下，使用提交 `24ced97` 的 `src/agent_harness` 和 README。源码有 44 个文件，其中首页 `server/static/index.html` 为 106,455 字节。用 build 1.6.1、wheel 0.47.0 分别构建，每次使用独立空目录，不复用 egg-info 或 build。对每个包内文件逐项核对相对路径和 SHA-256。

| 方案 | 直接 wheel | sdist | 经 sdist 重建的 wheel | 直接 wheel 字节数 |
|---|---:|---:|---:|---:|
| setuptools 83.0.0 原始配置 | 43/44 | 43/44 | 43/44 | 144,395 |
| setuptools 83.0.0 显式声明静态资源 | 44/44 | 44/44 | 44/44 | 170,077 |
| Hatchling 1.33.0 指定源码包 | 44/44 | 44/44 | 44/44 | 169,852 |

旧包在三个环节均遗漏首页。所有组已收录的包内文件都与原文件逐字节一致，无额外包内文件。自动发现 Python 包和收录其中的 HTML 是两个问题。源码启动可以直接读磁盘上的 HTML，开发模式的成功容易掩盖缺陷。

**保留 setuptools**。配置见 [pyproject.toml](../../pyproject.toml) 的 `tool.setuptools.package-data`。声明 `static/*` 和 `static/**/*` 后两条路径都满足要求。Hatchling 也可行，指定 `src/agent_harness` 后两个 wheel 都能完整收录。两种可用方案相差 225 字节，这个差距没有提供切换项目构建后端的理由。没有测量跨平台构建速度。未来如果需要统一多个发行包的构建插件，或静态资源迁移到包目录之外，应重新比较。

## 把 MCP 延迟到第一次连接再导入是否更合适

在同一机器以 uv 0.13.5 独立创建未预装 pip 的虚拟环境，安装基础 wheel，清除 `PYTHONPATH`，从源码目录外运行 CLI。只读发现使用真实子进程初始化 SDK 会话并调用 `list_tools()`。测试未发送模型请求。

| 安装方式 | 安装包数量，含 teloop | `teloop --help` | 只读发现 |
|---|---:|---|---|
| 原始配置，模块顶层导入 SDK，MCP 在 service 扩展中 | 19 | 缺少 mcp，退出 1 | CLI 启动即失败 |
| 独立副本延迟到构造和连接时才导入 SDK | 19 | 退出 0 | 构造客户端时报缺少 mcp |
| 上一组再安装 mcp 1.30.0 | 40 | 补装前已通过 | grep、read_file |
| 正式配置，MCP 纳入基础依赖 | 40 | 退出 0 | grep、read_file |

旧包和正式包的 `uv pip check` 都通过了。依赖检查只能检查元数据里声明的依赖，漏声明仍可能导致启动失败。正式安装的 `site-packages` 下非 pyc 文件合计 55,931,146 字节，原始安装 24,194,876 字节。两者相差约 30.3 MiB，其中也包含补回的静态资源。该数据受平台和解析版本影响，不能视作下载大小。

**保留基础安装的只读工具能力**。延迟导入能减少无需 MCP 的安装成本，但要求使用者另行补装才能满足当前验收条件。FastAPI、aiosqlite 和 uvicorn 继续由 service 显式声明。MCP 在当前环境也会间接安装 uvicorn，所以不能只通过 uvicorn 是否存在判断服务可用。如果将来发布独立的精简 CLI，可再考虑把 MCP 设置为可选功能，并显式标注工具可用性。

## 如何复算

使用可信源码和构建配置，构建后端会在本机执行。项目根目录下准备已安装上述构建工具的独立 Python 环境。以下命令使用 PowerShell，运行位置为仓库根目录。

```powershell
$work = (New-Item -ItemType Directory -Force .tmp_sandbox/upgrade/a1/replay).FullName
$env:TEMP = $work
$env:TMP = $work
$env:TMPDIR = $work
git -c core.autocrlf=true archive --format=zip --output="$work/base.zip" 24ced97 README.md src pyproject.toml
Expand-Archive -LiteralPath "$work/base.zip" -DestinationPath "$work/base"
```

创建一份独立的 `$work/hatch.toml`，以本阶段正式的 `pyproject.toml` 为基础，保持项目元数据、MCP 依赖和脚本入口一致。将构建系统与所有 `tool.setuptools` 表换为以下内容。

```toml
[build-system]
requires = ["hatchling>=1.33"]
build-backend = "hatchling.build"

[tool.hatch.build.targets.wheel]
packages = ["src/agent_harness"]
```

```powershell
python scripts/compare_distributions.py "$work/base" "$work/base/pyproject.toml" pyproject.toml "$work/hatch.toml"
python scripts/package_smoke.py
```

[对照脚本](../../scripts/compare_distributions.py) 输出各组缺失、多余、内容变化的路径及产物目录。安装对照使用分组目录下 `direct/dist` 中的 wheel。复现延迟导入组时，在额外的源码副本保留旧依赖分组并声明静态资源，仅修改 `tools/mcp_client.py`。顶层将 SDK 注解导入放进 `TYPE_CHECKING`，在 `for_readonly_sandbox` 内导入 `StdioServerParameters`，在 `__aenter__` 内导入 `ClientSession` 和 `stdio_client`。

[安装验收脚本](../../scripts/package_smoke.py) 用当前工作树构建发布候选并校验实际导入路径，使用新虚拟环境验证基础和服务安装。它与上表的历史源码对照分别运行。CI 的 Windows、Linux 与 Python 3.11、3.12 矩阵负责跨平台回归，另有独立的 Linux Docker 集成和历史报告复算任务。
