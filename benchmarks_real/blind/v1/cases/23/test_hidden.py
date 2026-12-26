from marshmallow import Schema, fields, post_load


class Names(Schema):
    name = fields.String(data_key="user", required=True)

    @post_load(pass_many=True)
    def add_count(self, rows, **kwargs):
        unique = {row["name"] for row in rows}
        if len(unique) < len(rows):
            rows.append({"duplicates": len(rows) - len(unique)})
        return rows

    @post_load(pass_original=True)
    def format_row(self, item, original, many, **kwargs):
        assert many
        if original is None:
            return item["duplicates"]
        return item["name"], original["user"]


def test_json_duplicates():
    result = Names(many=True).loads('[{"user":"青"},{"user":"苏"},{"user":"青"}]')
    assert result == [("青", "青"), ("苏", "苏"), ("青", "青"), 1]


def test_no_additions():
    rows = [{"user": "Li"}, {"user": "Xu"}]
    assert Names(many=True).load(rows) == [("Li", "Li"), ("Xu", "Xu")]
