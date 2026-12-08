"""Make signature HTML safe to store, show and send, and derive its plain-text twin.

The output is rebuilt from scratch: only listed tags, attributes and style properties are written,
and all text and values are escaped, so nothing from the input is ever passed through as markup.
"""

from __future__ import annotations

import re
from html import escape
from html.parser import HTMLParser

from crm.fields import templating

VOID = frozenset({"br", "hr", "img"})
TAGS = VOID | frozenset(
    (  # noqa: SIM905 - one readable line beats thirty
        "a b blockquote code div em font h1 h2 h3 h4 i li ol p s small span strike strong "
        "sub sup table tbody td tfoot th thead tr u ul"
    ).split()
)
# Their content is not text either, so it is dropped along with the tag.
DROPPED = frozenset({"script", "style", "title", "iframe", "object", "noscript", "template", "svg"})
BLOCKS = frozenset({"div", "p", "tr", "li", "h1", "h2", "h3", "h4", "table", "ul", "ol", "hr"})
COMMON_ATTRS = frozenset({"style", "align", "valign", "dir"})
TAG_ATTRS = {
    "a": frozenset({"href", "title"}),
    "img": frozenset({"src", "alt", "width", "height"}),
    "font": frozenset({"color", "face", "size"}),
    "table": frozenset({"width", "cellpadding", "cellspacing", "border", "role", "bgcolor"}),
    "td": frozenset({"width", "height", "colspan", "rowspan", "bgcolor"}),
    "th": frozenset({"width", "height", "colspan", "rowspan", "bgcolor"}),
}
STYLES = re.compile(
    r"^(color|background-color|font(-(family|size|style|weight))?|line-height|letter-spacing|"
    r"text-(align|decoration|transform)|vertical-align|white-space|width|height|max-width|"
    r"display|margin(-(top|right|bottom|left))?|padding(-(top|right|bottom|left))?|"
    r"border(-(top|right|bottom|left|radius|collapse|spacing|color|width|style))?)$"
)
UNSAFE_VALUE = re.compile(r"url\s*\(|expression|@import|javascript:|\\|<|>", re.IGNORECASE)
LINK_SCHEMES = ("http://", "https://", "mailto:", "tel:")
IMAGE_SCHEMES = ("https://", "http://")


def _style(value: str) -> str:
    kept = []
    for rule in value.split(";"):
        name, _, setting = rule.partition(":")
        name, setting = name.strip().lower(), setting.strip()
        if setting and STYLES.match(name) and not UNSAFE_VALUE.search(setting):
            kept.append(f"{name}: {setting}")
    return "; ".join(kept)


def _attribute(name: str, value: str) -> str:
    """The value to keep, or "" to drop the attribute."""
    if name == "style":
        return _style(value)
    if name in ("href", "src"):
        allowed = LINK_SCHEMES if name == "href" else IMAGE_SCHEMES
        url = value.strip()
        # A link may be one merge field; it is checked again once the value is filled in.
        if name == "href" and templating.PATTERN.fullmatch(url):
            return url
        return url if url.lower().startswith(allowed) else ""
    return value


class _Cleaner(HTMLParser):
    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.out: list[str] = []
        self.text: list[str] = []
        self.open: list[str] = []
        self.skipping = 0
        self.link = ""

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        if tag in DROPPED:
            self.skipping += 1
        if self.skipping or tag not in TAGS:
            return
        allowed = COMMON_ATTRS | TAG_ATTRS.get(tag, frozenset())
        kept = {n: _attribute(n, v or "") for n, v in attrs if n in allowed}
        written = "".join(f' {n}="{escape(v)}"' for n, v in kept.items() if v or n == "alt")
        self.out.append(f"<{tag}{written}>")
        self._text_for(tag, kept)
        if tag not in VOID:
            self.open.append(tag)

    def _text_for(self, tag: str, attrs: dict[str, str]) -> None:
        if tag == "br" or tag in BLOCKS:
            self.text.append("\n")
        elif tag in ("td", "th"):
            self.text.append(" ")
        elif tag == "img" and attrs.get("alt"):
            self.text.append(attrs["alt"])
        elif tag == "a":
            self.link = attrs.get("href", "")

    def handle_endtag(self, tag: str) -> None:
        if tag in DROPPED:
            self.skipping = max(0, self.skipping - 1)
            return
        if self.skipping or tag not in self.open:
            return
        while self.open:
            closing = self.open.pop()
            self.out.append(f"</{closing}>")
            if closing == tag:
                break
        if tag == "a":
            shown = self.link.removeprefix("mailto:").removeprefix("tel:")
            if shown and shown.rstrip("/") not in "".join(self.text):
                self.text.append(f" ({shown})")
            self.link = ""
        if tag in BLOCKS:
            self.text.append("\n")

    def handle_data(self, data: str) -> None:
        if self.skipping:
            return
        self.out.append(escape(data, quote=False))
        self.text.append(re.sub(r"\s+", " ", data))


def clean(source: str) -> tuple[str, str]:
    """(safe HTML, the same content as plain text)."""
    parser = _Cleaner()
    parser.feed(source)
    parser.close()
    markup = "".join(parser.out) + "".join(f"</{tag}>" for tag in reversed(parser.open))
    lines = [line.strip() for line in "".join(parser.text).replace("\xa0", " ").split("\n")]
    return markup.strip(), "\n".join(line for line in lines if line)
