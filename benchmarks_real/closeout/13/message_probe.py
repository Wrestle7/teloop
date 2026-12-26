"""裸诊断消息与异常子类的带位置展示是不同的公开接口。"""
import pytest
from packaging.markers import InvalidMarker
from packaging.requirements import InvalidRequirement


@pytest.mark.parametrize("error", [InvalidMarker, InvalidRequirement])
def test_plain_message(error):
    class LocatedError(error):
        displays = 0

        def __str__(self):
            self.displays += 1
            return f"line 2: {super().__str__()}"

    err = LocatedError("missing bracket", source="a[b", span=(1, 3))
    assert err.displays == 0
    plain = err.message
    assert err.displays == 0
    assert plain == "missing bracket"
    assert str(err) == "line 2: missing bracket" and err.displays == 1
    assert err.message is plain and err.displays == 1
    assert err.source == "a[b" and err.span == (1, 3)
