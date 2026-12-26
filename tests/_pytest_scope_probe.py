"""由隔离测试分别作为内外层 conftest 加载，只记录配置来源与实际收集结果。"""
import json
import os
from pathlib import Path


def pytest_collection_finish(session):
    root = Path.cwd().resolve()
    config = session.config
    where = "inner" if Path(__file__).resolve().parent == root else "outer"
    ini = config.inipath
    info = {
        "own_root": root == config.rootpath.resolve(),
        "config": ini.name if ini and ini.parent.resolve() == root else None,
        "nodes": [item.nodeid for item in session.items],
        "testpaths": config.getini("testpaths"),
        "host_flags": any(key in os.environ for key in (
            "PYTEST_ADDOPTS", "PYTEST_PLUGINS", "PYTHONPATH", "OPENAI_API_KEY", "DEEPSEEK_API_KEY",
            "QWEN_API_KEY", "SILICONFLOW_API_KEY", "ARK_API_KEY",
        )),
    }
    (root / (where + ".json")).write_text(json.dumps(info), encoding="utf8")
