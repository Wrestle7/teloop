# 独立盲测集 v1

24 道题各取一次公开上游修复。旧的 20 道诊断题可以用于调参。这里的题目只用于冻结后确认，调过策略后需另选确认集。公开修复可能已进入模型训练数据，本套件只能约束本项目在评测时提供的材料。

每个 [cases](cases) 子目录包含来源清单 `case.json` 和三份行为检查。[verification.json](verification.json) 记录逐文件摘要、来源链接、候选身份、依赖环境及逐实例结果。[实测与选择依据](../../../docs/decisions/08-freeze.md) 解释分层、隔离、Git 导出和镜像限制。这里没有模型试次或提分结论。

## 从项目根目录运行

使用已安装开发依赖的 Python 3.11 或 3.12。所有命令都不需要模型凭据。默认不下载任何仓库。

```console
python -m scripts.blind_suite --check
```

这一步只需要随项目提供的题目与归档，重新计算 24 题来源、分层、公开和隐藏检查、逐项映射与父版和参考版的证据关联。它不依赖 Git、上游缓存或 Docker，也不执行上游代码。

如需重做实验，先准备原始 `linux/amd64` Docker 镜像，精确 ID 为 `sha256:1d7343d1f50c34ff098d20413db6addbbcdd36730874da96032b86f22350f99e`。可用 `docker image load -i` 载入已有的受信任镜像归档。镜像不随项目发布。仅凭 Dockerfile 或同名标签无法保证重建出相同 ID。

```console
python -m scripts.blind_suite --ids 01 --fetch --output .tmp_sandbox/upgrade/one
python -m scripts.blind_suite --fetch --jobs 2 --output .tmp_sandbox/upgrade/all
python -m scripts.blind_suite --jobs 2 --output .tmp_sandbox/upgrade/repeat
```

- 每次指定新的输出目录，位于本项目 `.tmp_sandbox/upgrade` 内。单题或多题可用 `--ids 01 02`。默认串行，`--jobs 2` 允许两题并行。
- `--fetch` 只为缺失的仓库从 GitHub 建立 bare 缓存。默认位置是 `.tmp_sandbox/upgrade/blind_sources/<repo>.git`。已有缓存只读，缺对象时可改用新的 `--cache` 目录。外部缓存只允许离线读取。
- 仅需复查导出范围或重建工作树时，可在输出命令后加 `--materialize-only`。它不启动 Docker，不会生成可用于评分的 `suite.json`。
- 完整复验每题六次 pytest，父版和参考版各用三个全新副本。结果写在输出目录下的 `suite.json` 和各题独立 JSON 中。未完成的目录不能作为实验输入。
- `suite/task_blind_NN` 是评测器的输入，含独立终审。模型只访问 `SandboxWorkspace` 过滤后的工作副本，严禁直接将 suite、题源、整个输出目录或本项目根目录当作模型仓库。图索引在过滤后建立。无历史经验、技能、其他试次、参考补丁或 Git 历史参与。
- Python 接口 `scripts.blind_suite.load_tasks(out)` 返回题号到 `BenchmarkTask` 的映射。若只构建了部分题目，传入同一组排序后的完整题号，如 `task_ids=("task_blind_01",)`。从冻结父版和实际净补丁得到 `Candidate` 后，可用 `await scripts.blind_suite.recheck(task, candidate)` 独立复算公开、必验和终审。

## 来源和许可

| 上游 | 父版本保留的许可文件 |
| --- | --- |
| [python-poetry/tomlkit](https://github.com/python-poetry/tomlkit) | MIT，`LICENSE` |
| [python-attrs/attrs](https://github.com/python-attrs/attrs) | MIT，`LICENSE` |
| [marshmallow-code/marshmallow](https://github.com/marshmallow-code/marshmallow) | MIT，`LICENSE` 和 `NOTICE` |
| [pypa/flit](https://github.com/pypa/flit) | BSD-3-Clause，`LICENSE` 或 `flit_core/LICENSE`，随包保留内嵌依赖的许可文件 |
| [pypa/installer](https://github.com/pypa/installer) | MIT，`LICENSE` |

各题的父提交、修复提交和允许导出的实际路径见对应 `case.json`。仅在本地缓存和运行目录保留上游字节。新增题须另行验证修复来源、许可、独立性和行为覆盖。更改既有题面、断言、分层、依赖环境或判定规则时使用新版本，保留原始归档。
