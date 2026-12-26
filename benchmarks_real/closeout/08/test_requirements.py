import pytest
from packaging.markers import InvalidMarker, Marker
from packaging.metadata import InvalidMetadata, Metadata
from packaging.requirements import InvalidRequirement, Requirement


def metadata_with(marker):
    headers = "Metadata-Version: 2.1\nName: demo\nVersion: 1.0\n"
    return Metadata.from_email(headers + f"Requires-Dist: demo-lib; {marker}\n", validate=False)


@pytest.mark.parametrize("quote", ["'", '"'], ids=["single", "double"])
def test_marker(quote):
    with pytest.raises(InvalidMarker):
        Marker(f"sys_platform == {quote}linu\\x78{quote}")


def test_requirement():
    with pytest.raises(InvalidRequirement):
        Requirement(r"demo-lib; python_version == '3\.11'")


def test_metadata():
    meta = metadata_with(r'os_name == "a\\b"')
    with pytest.raises(InvalidMetadata) as caught:
        meta.as_rfc822()
    assert caught.value.field == "requires-dist"
    assert isinstance(caught.value.__cause__, InvalidRequirement)


@pytest.mark.parametrize("value", ["'linux'", '"linux"'], ids=["single", "double"])
def test_valid_quotes(value):
    marker = f"sys_platform == {value}"
    parsed = Marker(marker)
    assert parsed.evaluate({"sys_platform": "linux"})
    assert Requirement(f"demo-lib; {marker}").marker == parsed
    assert Requirement(metadata_with(marker).as_rfc822()["Requires-Dist"]).marker == parsed
