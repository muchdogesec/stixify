import pytest

from stixify.web.md_helper import MarkdownImageReplacer


def test_replaces_images():
    assert (
        MarkdownImageReplacer.get_markdown("", "![](image.jpg)", {}).strip()
        == "![](image.jpg)"
    )
    assert (
        MarkdownImageReplacer.get_markdown(
            "", "![](image.jpg)", {"image.jpg": "https://example.com/example.image.jpg"}
        ).strip()
        == "![](https://example.com/example.image.jpg)"
    )
    assert (
        MarkdownImageReplacer.get_markdown(
            "https://someserver.net/service/",
            "![](image.jpg)",
            {"image.jpg": "https://example.com/example.image.jpg"},
        ).strip()
        == "![](https://example.com/example.image.jpg)"
    )
    assert (
        MarkdownImageReplacer.get_markdown(
            "https://someserver.net/service/",
            "![](image.jpg)",
            {"image.jpg": "/example.image.jpg"},
        ).strip()
        == "![](https://someserver.net/example.image.jpg)"
    )
    assert (
        MarkdownImageReplacer.get_markdown(
            "https://someserver.net/service/",
            "![](image.jpg)",
            {"image.jpg": "example.image.jpg"},
        ).strip()
        == "![](https://someserver.net/service/example.image.jpg)"
    )


@pytest.mark.parametrize("defang", [False, True])
def test_archive_rewrite_preserves_original_pdf_boundaries_and_media_links(defang):
    from file2txt.fanger import Fanger
    from file2txt.parsers.core import BaseParser

    source = BaseParser.join_pages([
        "First page\n\n![Screenshot](image.jpg)",
        "",
        "Third page evidence",
    ])
    if defang:
        source = Fanger(source).defang()
        assert "[comment]:<> (===START_PAGE 1===)" in source
    result = MarkdownImageReplacer.get_markdown(
        "https://example.test/archive/", source, {"image.jpg": "/preview/screenshot.jpg"},
    )
    assert [line for line in result.splitlines() if "===START_PAGE" in line or "===END_PAGE" in line] == [
        f"[comment]: <> (==={kind}_PAGE {number}===)"
        for number in range(1, 4)
        for kind in ("START", "END")
    ]
    assert "https://example.test/preview/screenshot.jpg" in result
    assert result.index("===START_PAGE 3===") < result.index("Third page evidence") < result.index("===END_PAGE 3===")
