import attrs
import pytest
from attrs import validators


def test_manual():
    original = validators.get_disabled()
    try:
        validators.set_disabled(True)
        with validators.disabled():
            assert validators.get_disabled()
        assert validators.get_disabled()
    finally:
        validators.set_disabled(original)


def test_exception():
    @attrs.define
    class Port:
        number: int = attrs.field(converter=int, validator=validators.gt(0))

    with validators.disabled():
        with pytest.raises(ValueError):
            with validators.disabled():
                Port("http")
        assert validators.get_disabled()
        assert Port("-1").number == -1
    with pytest.raises(ValueError):
        Port("-1")
