from marshmallow import Schema, fields


class Edition(Schema):
    year = fields.Integer(data_key="published", required=True)
    title = fields.String(data_key="name", required=True)


class Record(Schema):
    edition = fields.Nested(Edition, data_key="book")


def test_paths():
    schema = Record()
    errors = schema.validate({"book": {}}, partial=["edition.year"])
    assert errors == {"book": {"name": ["Missing data for required field."]}}
    assert schema.load({"book": {"published": "2020"}}, partial=["edition.title"]) == {
        "edition": {"year": 2020}
    }


def test_external():
    errors = Record().validate({"book": {"name": "诗经"}}, partial=["book.year"])
    assert errors == {"book": {"published": ["Missing data for required field."]}}
