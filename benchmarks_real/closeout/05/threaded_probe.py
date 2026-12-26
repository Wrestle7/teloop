"""按上游 cf2cdf0 的 TestCPythonTags 检查自由线程标签的次版本范围。"""
import pytest
from packaging.tags import Tag, cpython_tags


@pytest.mark.parametrize("abis", [["cp316t"], ["none", "cp316t"], ["abi3t"]],
                         ids=["specific", "generic-first", "stable-only"])
def test_threaded_series(abis):
    platform = "linux_x86_64"
    tags = set(cpython_tags((3, 16), abis, [platform]))
    assert {tag.abi for tag in tags} <= {"cp316t", "none", "abi3t"}
    for interpreter in ("cp315", "cp316"):
        assert Tag(interpreter, "abi3t", platform) in tags
