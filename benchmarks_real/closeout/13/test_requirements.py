import pytest
from packaging.markers import InvalidMarker
from packaging.requirements import InvalidRequirement


@pytest.mark.parametrize("error", [InvalidMarker, InvalidRequirement])
def test_constructor(error):
    class Diagnostic(error):
        def __str__(self):
            self.formats = getattr(self, "formats", 0) + 1
            return super().__str__()

    err = Diagnostic("invalid syntax")
    assert not hasattr(err, "formats")
    assert str(err) == "invalid syntax" and err.formats == 1


@pytest.mark.parametrize("error", [InvalidMarker, InvalidRequirement])
def test_deferred(error):
    details = ["invalid syntax"]
    err = error(details)
    details.append(error.__name__)
    first = err.message
    assert first == str(details)
    details.clear()
    assert err.message is first and str(err) != first


@pytest.mark.parametrize("error", [InvalidMarker, InvalidRequirement])
def test_explicit(error):
    err = error("invalid syntax", message="missing bracket", source="a[b", span=(1, 3))
    assert str(err) == "invalid syntax"
    assert err.message == "missing bracket" and err.source == "a[b" and err.span == (1, 3)
    assert error("invalid syntax", message="").message == ""
