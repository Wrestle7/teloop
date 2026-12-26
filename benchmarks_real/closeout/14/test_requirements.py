import sys

import pytest
from packaging import version
from packaging.utils import canonicalize_version
from packaging.version import Version


def test_minimum():
    assert Version("0.0.0")._trim_release().release == (0,)
    assert Version("2.0.3.0.0")._trim_release().release == (2, 0, 3)


@pytest.mark.parametrize("text", ["0", "1.2rc1", "3!1.0.7+linux"])
def test_identity(text):
    source = Version(text)
    assert source._trim_release() is source


@pytest.mark.parametrize("prehashed", [False, True])
def test_preserve(prehashed):
    text = "4!3.0.0rc2+linux.7"
    source = Version(text)
    expected_hash = hash(source) if prehashed else hash(Version(text))
    trimmed = source._trim_release()
    assert str(trimmed) == "4!3rc2+linux.7" and str(source) == text
    assert source == trimmed and hash(trimmed) == hash(source) == expected_hash


def test_reuse():
    assert not hasattr(version, "_TrimmedRelease")
    trim = Version._trim_release.__code__
    calls = []

    def observe(frame, event, arg):
        if event == "call" and frame.f_code is trim:
            calls.append(frame.f_code)

    previous = sys.getprofile()
    try:
        sys.setprofile(observe)
        assert canonicalize_version(Version("3.0.0")) == "3"
    finally:
        sys.setprofile(previous)
    assert calls


def test_passthrough():
    assert canonicalize_version(Version("3.0.0"), strip_trailing_zero=False) == "3.0.0"
    assert canonicalize_version("nonstandard") == "nonstandard"
