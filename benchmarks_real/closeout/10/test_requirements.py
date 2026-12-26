import pickle

import pytest
from packaging.markers import InvalidMarker, Marker
from packaging.requirements import InvalidRequirement, Requirement


@pytest.fixture(params=["requirement", "marker"])
def syntax_error(request):
    if request.param == "requirement":
        parser, error = Requirement, InvalidRequirement
        prefix, bad = "demo", "[dev"
        message = "Expected matching RIGHT_BRACKET for LEFT_BRACKET, after extras"
    else:
        parser, error = Marker, InvalidMarker
        prefix, bad = "os_name == ", r'"a\x"'
        message = "Invalid quoted string"
    with pytest.raises(error) as caught:
        parser(prefix + bad)
    return caught.value, prefix, bad, message


def test_details(syntax_error):
    err, prefix, bad, message = syntax_error
    assert err.message == message and err.source == prefix + bad
    assert err.span == (len(prefix), len(prefix + bad))
    assert err.source[slice(*err.span)] == bad


@pytest.mark.parametrize("error", [InvalidMarker, InvalidRequirement])
def test_manual(error):
    err = error("custom")
    assert err.message == "custom" and err.source is None and err.span is None


def test_pickle(syntax_error):
    err, _, _, _ = syntax_error
    restored = pickle.loads(pickle.dumps(err))
    assert type(restored) is type(err)
    assert str(restored) == str(err) and restored.args == err.args
    assert (restored.message, restored.source, restored.span) == (err.message, err.source, err.span)


def test_display(syntax_error):
    err, prefix, bad, message = syntax_error
    assert str(err).splitlines() == [message, "    " + prefix + bad, "    " + " " * len(prefix) + "~" * len(bad) + "^"]
