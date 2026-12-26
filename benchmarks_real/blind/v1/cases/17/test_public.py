from datetime import timedelta
from pathlib import Path

import marshmallow
from marshmallow import Schema, fields


class Duration(Schema):
    elapsed = fields.TimeDelta(precision="microseconds", allow_none=True)


def test_target():
    delta = timedelta(days=200_000, microseconds=1)
    output = Duration().dump({"elapsed": delta})
    assert output["elapsed"] == 17_280_000_000_000_001
    assert Duration().load(output) == {"elapsed": delta}


def test_regression():
    entry = Path.cwd() / "src" / "marshmallow" / "__init__.py"
    assert Path(marshmallow.__file__).resolve() == entry
    assert Duration().dump({"elapsed": None}) == {"elapsed": None}
    assert Duration().load({"elapsed": 900}) == {"elapsed": timedelta(microseconds=900)}
