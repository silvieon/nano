"""HTML -> readable text, title and links (stdlib only)."""

from __future__ import annotations

import re
from html.parser import HTMLParser
from urllib.parse import urljoin

_SKIP = {"script", "style", "noscript", "template", "svg", "head", "nav", "footer", "form"}
_BLOCK = {
    "p", "div", "section", "article", "br", "li", "ul", "ol", "tr", "table",
    "h1", "h2", "h3", "h4", "h5", "h6", "pre", "blockquote", "header", "main",
}


class _Extractor(HTMLParser):
    def __init__(self, base_url: str) -> None:
        super().__init__(convert_charrefs=True)
        self.base_url = base_url
        self.parts: list[str] = []
        self.title = ""
        self.links: list[dict[str, str]] = []
        self._skip = 0
        self._pre = 0
        self._in_title = False
        self._href: str | None = None
        self._anchor: list[str] = []

    def handle_starttag(self, tag, attrs):
        if tag in _SKIP and tag != "head":
            self._skip += 1
        if tag == "title":
            self._in_title = True
        if tag in _BLOCK:
            self.parts.append("\n")
        if tag == "pre":
            self._pre += 1
        if tag.startswith("h") and len(tag) == 2 and tag[1].isdigit():
            self.parts.append("#" * int(tag[1]) + " ")
        if tag == "li":
            self.parts.append("- ")
        if tag == "a":
            href = dict(attrs).get("href")
            if href and not href.startswith(("#", "javascript:", "mailto:")):
                self._href = urljoin(self.base_url, href)
                self._anchor = []

    def handle_endtag(self, tag):
        if tag in _SKIP and tag != "head" and self._skip:
            self._skip -= 1
        if tag == "title":
            self._in_title = False
        if tag in _BLOCK:
            self.parts.append("\n")
        if tag == "pre" and self._pre:
            self._pre -= 1
        if tag in ("td", "th"):
            self.parts.append(" | ")
        if tag == "a" and self._href:
            text = " ".join("".join(self._anchor).split())
            self.links.append({"url": self._href, "text": text})
            self._href = None

    def handle_data(self, data):
        if self._in_title:
            self.title += data
            return
        if self._skip:
            return
        # A line break in the source is only a space, except in <pre>.
        self.parts.append(data if self._pre else re.sub(r"\s+", " ", data))
        if self._href is not None:
            self._anchor.append(data)


def extract(html_text: str, base_url: str = "") -> dict:
    p = _Extractor(base_url)
    p.feed(html_text)
    p.close()
    lines = []
    for line in "".join(p.parts).splitlines():
        line = " ".join(line.split()).removesuffix(" |")
        if line and line != "|":
            lines.append(line)
    seen = set()
    links = []
    for link in p.links:
        if link["url"] not in seen:
            seen.add(link["url"])
            links.append(link)
    return {"title": " ".join(p.title.split()), "text": "\n".join(lines), "links": links}
