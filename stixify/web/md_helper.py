## markdown helper
import re
from uuid import uuid4
from urllib.parse import urljoin
import mistune, hyperlink
from mistune.renderers.markdown import MarkdownRenderer
from mistune.util import unescape


# file2txt emits reference-like markers and places the next start marker
# immediately after the divider. Fanger can remove the space after the colon.
# Preserve both forms through the Markdown parser and return canonical markers.
PAGE_MARKER = re.compile(
    r"(?:(?<=\n)|(?<=-{16})|\A)\[comment\]: ?<> \(===(START|END)_PAGE ([1-9]\d*)===\)(?=\r?$)",
    re.MULTILINE,
)


class MarkdownImageReplacer(MarkdownRenderer):
    def __init__(self, absolue_url, images):
        self.absolute_url = absolue_url
        self.images = images
        super().__init__()

    def image(self, token: dict[str, dict], state: mistune.BlockState) -> str:
        src = token["attrs"]["url"]
        if not hyperlink.parse(src).absolute:
            try:
                token["attrs"]["url"] = urljoin(self.absolute_url, self.images[src])
            except Exception as e:
                pass
        return super().image(token, state)

    def codespan(self, token: dict[str, dict], state: mistune.BlockState) -> str:
        token["raw"] = unescape(token["raw"])
        return super().codespan(token, state)

    @classmethod
    def get_markdown(cls, url, md_text, images):
        modify_links = mistune.create_markdown(escape=False, renderer=cls(url, images))
        markers = list(PAGE_MARKER.finditer(md_text))
        if len(markers) < 2 or len(markers) % 2 or any(
            marker.groups() != ("END" if index % 2 else "START", str(index // 2 + 1))
            for index, marker in enumerate(markers)
        ):
            return modify_links(md_text)

        prefix = f"stixify-page-{uuid4().hex}-"
        replacements = {}

        def protect(marker):
            token = f"<!--{prefix}{len(replacements)}-->"
            kind, page_number = marker.groups()
            replacements[token] = f"[comment]: <> (==={kind}_PAGE {page_number}===)"
            return f"\n\n{token}\n\n"

        protected = PAGE_MARKER.sub(protect, md_text)
        return re.sub(
            rf"<!--{prefix}\d+-->",
            lambda match: replacements[match.group()],
            modify_links(protected),
        )
