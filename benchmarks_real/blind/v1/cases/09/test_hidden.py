import tomllib

import tomlkit


def test_inline_entry():
    config = tomlkit.parse("view = { title = '首页', page = 3 }\n")
    config["view"]["title"] = '第 "二" 页'
    saved = tomlkit.dumps(config)
    assert saved == "view = { title = '第 \"二\" 页', page = 3 }\n"
    assert tomllib.loads(saved) == config.unwrap()


def test_explicit_style_wins():
    config = tomlkit.parse("[theme]\nfont = 'mono'\ncolor = \"navy\"\n")
    config["theme"]["font"] = tomlkit.string("serif", literal=False)
    config["theme"]["color"] = tomlkit.string("red", literal=True)
    assert tomlkit.dumps(config) == "[theme]\nfont = \"serif\"\ncolor = 'red'\n"
