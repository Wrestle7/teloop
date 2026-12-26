import tomllib

import tomlkit


def test_table():
    config = tomlkit.loads("[tool.build]\noutput   = 'dist'  # target\n")
    config["tool"]["build"]["output"] = r"build\bin"
    assert tomlkit.dumps(config) == "[tool.build]\noutput   = 'build\\bin'  # target\n"


def test_fallback():
    for text in ("week's end", "第一行\n第二行"):
        config = tomlkit.loads("note = 'ready'\n")
        config["note"] = text
        saved = tomlkit.dumps(config)
        assert saved.startswith('note = "')
        assert tomllib.loads(saved) == {"note": text}
