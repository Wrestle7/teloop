# 历史诊断脚本与交付补丁为什么采用不同的摘要规则

## 为什么同一次提交在两台机器上得到不同结果？

仓库发布的[迭代器回归](../../benchmarks_real/results/20261215-coverage/iterator.json)和[切片回归](../../benchmarks_real/results/20261215-coverage/gap.json)分别记录了两个 Python 诊断脚本的 SHA-256。发布时脚本使用 LF。Git 在导出同一提交时可以按配置生成 CRLF，直接计算工作树字节的摘要会把这种差异判为来源变更。

用 Git 2.54.0.windows.1、Windows 和 Python 3.11.16 对提交 `24ced97` 做隔离导出。两个副本都放在带中文和空格的目录中。实验组仅替换为本次的[诊断程序](../../scripts/coverage_gap.py)和[回归测试](../../tests/test_coverage_pair.py)。完整摘要如下。

| 脚本 | 归档原值，亦为 LF 原始值 | CRLF 原始值 |
|---|---|---|
| 02 iterator_probe.py | `e46e4f30ffc655e697015049e9b6708311ac2ac63ff34d7f3a68e9dbe9037834` | `175b0b6b0db60d0bec8d30e0bfb2189d6e43781558aa97fae2327c6204353767` |
| 03 upstream_adapter.py | `b0eb48d7b8cc884761324ca40ba2391459b5d51d6e9cb7809e3e958f4081c2e0` | `3c664faef2b3121d0ef517b0cad5f65a6a927cf6f51eeee2a125f1274f892244` |

## 两种方案实测

| Git 导出条件 | 原始 8 项归档测试逐字节比较 | 同一组 8 项按脚本 LF 比较 | 新增 2 项跨平台测试 | 原有 6 项非 Docker 交付测试 |
|---|---|---|---|---|
| `core.autocrlf=false` | 8 通过 | 8 通过 | 2 通过 | 6 通过 |
| `core.autocrlf=true` | 6 通过，2 失败 | 8 通过 | 2 通过 | 6 通过 |

新测试使用两个真实脚本，分别检查 LF、CRLF、仅首行使用 CRLF 的混合格式。每次原始摘要都与直接计算的字节摘要一致，六份文本的 LF 摘要都匹配对应历史记录。分别换成同一题真实的 `test_requirements.py` 后，两次比较都发现内容差异。

## 如何避免覆盖用户的换行修改？

只有上述两个归档字段采用 LF 规则。程序仅将成对的 CRLF 转为 LF，保留孤立回车、空白、文件末尾换行和其余字节。诊断日志同时输出 `raw_sha256` 和 `lf_sha256`，历史文件与字段结构保持原样。

交付时，[补丁预演和写回](../../src/agent_harness/sandbox/patch.py)继续逐字节匹配清单。用每个脚本的 LF 内容制作一份真实 Git 补丁，两个原基线均通过预演。同一补丁换成 CRLF 或混合换行基线，四次写回均在基线检查被拒绝，文件字节保持不变。全局套用 LF 规则会让这四份不同的写前内容通过摘要检查。

中文空格路径还运行了项目的 `create_exclusive`。它用同目录暂存文件和硬链接发布，目标重复创建抛出 `FileExistsError`，原内容保留。限制硬链接的 Windows 沙箱会触发 `WinError 5`，在允许创建硬链接的同一文件系统上复测通过。存储环境须支持硬链接，程序不会用覆盖写入绕过限制。

## 如何复核？

在 Python 3.11 或 3.12 环境安装项目开发和服务依赖。从仓库根目录分别用 `git -c core.autocrlf=true archive` 和 `git -c core.autocrlf=false archive` 导出同一提交为 ZIP，解压到独立目录。在各自目录设置本地 `src` 为导入路径，临时目录指向项目忽略的 `.tmp_sandbox`，运行以下命令。加上 `-s` 可查看两种摘要。

```shell
python -m pytest -p no:cacheprovider -ra -s tests/test_coverage_pair.py tests/test_delivery.py -k "not docker"
```

本阶段另按 [CI](../../.github/workflows/ci.yml) 复算六条离线命令，均成功。覆盖 15 组 450 次既有运行、7 题 3 客户端、决策报告、两份终验归档及三份覆盖率归档。本次没有请求模型。归档中的 Token 和金额是历史值。

将来若增加其他来源或二进制材料，先核对发布时的摘要定义。没有明确文本规范的资料继续按原始字节验证。
