import attr
import attrs
import pytest


def test_shared_state():
    original = attr.get_run_validators()
    try:
        attr.set_run_validators(False)
        with attrs.validators.disabled():
            with attr.validators.disabled():
                assert not attr.get_run_validators()
            assert attrs.validators.get_disabled()
        assert not attr.get_run_validators()
    finally:
        attr.set_run_validators(original)


def test_validate_after_exit():
    @attr.s
    class Label:
        text = attr.ib(validator=attr.validators.min_len(2))

    with attr.validators.disabled():
        label = Label("")
        attrs.validate(label)
    with pytest.raises(ValueError):
        attrs.validate(label)
