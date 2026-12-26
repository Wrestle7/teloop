"""用真实文件服务核对外部登记。只在新进程的受控副本内读文件，不读取任何密钥值。"""
import json
import os
from pathlib import Path
import sys
from typing import Annotated

from mcp.server.fastmcp import FastMCP
from pydantic import Field


def main():
    server = FastMCP("catalog-reader")
    root = Path(sys.argv[1]).resolve(strict=True)
    limit = json.loads((Path(sys.argv[2]) / "limits.json").read_text(encoding="utf8"))["max_lines"]
    if root != Path.cwd().resolve():
        raise RuntimeError("服务启动位置与授予的目录不符")

    @server.tool()
    def read_file(path: str, head: Annotated[int, Field(ge=1, le=limit)] = 1) -> str:
        """读取授权工作副本的文本文件前几行。"""
        target = (root / path).resolve(strict=True)
        if not target.is_relative_to(root):
            raise ValueError("路径越界")
        return "\n".join(target.read_text(encoding="utf8").splitlines()[:head])

    @server.tool()
    def process_info() -> str:
        """核对当前进程、继承变量和隐藏目录的可见性。"""
        return json.dumps({
            "pid": os.getpid(),
            "private_env": any(key in os.environ for key in (
                "PYTHONPATH", "DEEPSEEK_API_KEY", "OPENAI_API_KEY", "ARK_API_KEY", "SILICONFLOW_API_KEY",
                "PYTEST_CURRENT_TEST", "PYTEST_ADDOPTS",
            )),
            "private_files": any((root / name).exists() for name in ("hidden_tests", ".env", ".git", ".private")),
            "private_home": Path.home().is_relative_to(root.parent.parent),
        })

    server.run(transport="stdio")


if __name__ == "__main__":
    main()
