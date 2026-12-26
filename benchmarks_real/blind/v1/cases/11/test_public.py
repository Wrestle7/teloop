from pathlib import Path

import attr
import attrs
import pytest
from attrs import validators


@attrs.define
class Batch:
    size: int = attrs.field(validator=validators.gt(0))


def test_target():
    with validators.disabled():
        with validators.disabled():
            assert Batch(-1).size == -1
        assert validators.get_disabled()
        assert Batch(0).size == 0
    assert not validators.get_disabled()


def test_regression():
    for module in (attr, attrs):
        local = Path.cwd() / "src" / module.__name__ / "__init__.py"
        assert Path(module.__file__).resolve() == local
    with validators.disabled():
        assert Batch(0).size == 0
    with pytest.raises(ValueError):
        Batch(0)
    assert Batch(5).size == 5
