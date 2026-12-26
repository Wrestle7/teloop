from pathlib import Path
from typing import Generic, TypeVar

import attr
import attrs


T = TypeVar("T")


@attrs.define
class Box(Generic[T]):
    value: T


def test_target():
    assert attrs.has(Box[int])
    assert attrs.fields(Box[int]) == attrs.fields(Box)


def test_regression():
    for module in (attr, attrs):
        local = Path.cwd() / "src" / module.__name__ / "__init__.py"
        assert Path(module.__file__).resolve() == local
    assert attrs.has(Box)
    assert attrs.fields(Box).value.type is T
    assert attrs.asdict(Box(12)) == {"value": 12}
