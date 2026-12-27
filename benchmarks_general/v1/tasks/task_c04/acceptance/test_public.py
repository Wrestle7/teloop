from book import render


def test_included_text():
    files = {"intro": b"@include detail\n", "detail": b"item = ${name}"}
    text, _ = render("intro", files, {"name": "温度"})
    assert text == "item = 温度\n"


def test_source_map():
    files = {
        "docs/top": b"@let x=main\n${x}\n@include note\n${x}",
        "docs/note": b"@let x=local\n\n${x}\n",
    }
    assert render("docs/top", files, {}) == (
        "main\n\nlocal\nmain\n",
        (("docs/top", 2), ("docs/note", 2), ("docs/note", 3), ("docs/top", 4)),
    )
