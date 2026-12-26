import attrs


def test_automatic():
    @attrs.define
    class Upload:
        _file: str

    original = attrs.fields(Upload)._file
    updated = original.evolve(name="_source")
    assert updated.alias == "source"
    assert original.alias == "file"
    assert original.alias_is_default is True
    assert updated.alias_is_default is True


def test_explicit():
    @attrs.define
    class Team:
        _name: str = attrs.field(alias="name")

    field = attrs.fields(Team)._name
    assert hasattr(field, "alias_is_default")
    assert field.alias_is_default is False
    assert field.evolve(name="_display").alias == "name"
    assert field.evolve(alias="label").evolve(name="_title").alias == "label"
