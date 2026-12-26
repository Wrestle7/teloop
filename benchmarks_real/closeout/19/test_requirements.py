import pytest
from packaging.markers import Marker
from packaging.requirements import InvalidRequirement, Requirement
from packaging.specifiers import SpecifierSet


@pytest.mark.parametrize("clause", ["===nightly, != 1", ">= 2, ===nightly, != 1"], ids=["first", "middle"])
def test_mixed(clause):
    assert Requirement("lib" + clause).specifier == SpecifierSet(clause)


def test_wrapped():
    parsed = Requirement("lib (===nightly, >= 2) ; python_version >= '3'")
    assert parsed.specifier == SpecifierSet("===nightly,>=2")
    assert parsed.marker == Marker("python_version >= '3'")


@pytest.mark.parametrize("invalid", [">= nope", "!= 2..1"], ids=["word", "dots"])
def test_invalid(invalid):
    with pytest.raises(InvalidRequirement):
        Requirement(f"lib===nightly, {invalid}")


def test_ordinary():
    assert Requirement("lib>= 2, != 1").specifier == SpecifierSet(">=2,!=1")
    assert Requirement("lib===nightly,>=2").specifier == SpecifierSet("===nightly,>=2")
