"""Sanitize verified Markdown for the exact quarantined media generation."""

import re

import mistune
from mistune.renderers.markdown import MarkdownRenderer


class PrivateMarkdown(MarkdownRenderer):
    def __init__(self, images, generation):
        self.images = images
        self.generation = generation
        super().__init__()

    def image(self, token, state):
        digest = self.images.get(token["attrs"]["url"])
        return f"![Archived image](../withdrawal-image/{self.generation}/{digest}/)" if digest else "[Image omitted]"

    def link(self, token, state):
        return self.render_children(token, state)

    def render_referrences(self, state):
        return []

    def inline_html(self, token, state):
        return ""

    def block_html(self, token, state):
        return ""


def private_markdown(text, images, generation):
    render = mistune.create_markdown(renderer=PrivateMarkdown(images, generation))
    result = render(text)
    # Drop textual copies of media URLs, including examples inside code, and
    # signatures that remain after a URL is split or written without a scheme.
    return re.sub(
        r"(?i)(?:https?://|(?<![\w:])//|x-amz-[\w-]+=)[^\s<>]*|"
        r"</?[a-z][^>\r\n]*>",
        "[Reference omitted]",
        result,
    )
