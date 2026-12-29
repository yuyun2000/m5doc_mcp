"""Describe links in the selected search blocks without fetching any resources."""

from __future__ import annotations

import re
from collections.abc import Iterator
from html import unescape
from typing import Literal
from urllib.parse import unquote, urlsplit

from pydantic import BaseModel


class SearchAttachment(BaseModel):
    url: str
    resource_type: Literal[
        "appearance", "pinout", "dimensions", "diagram", "schematic", "unknown"
    ]
    section: str | None
    product: str | None
    sku: str | None
    version: str | None
    url_offset: int


# Scan only the formats emitted by the docs exporter. Each selected block has
# its own heading and viewer scope, even when the same SKU occurs twice.
_HEADER = re.compile(
    r"^(?:文档属性|document type)[ \t]*[:：][ \t]*(?:产品信息|product(?: information)?)[ \t]*\r?\n"
    r"(?:产品名(?:称)?|product name)[ \t]*[:：][ \t]*(?P<label>[^\r\n]{1,256})",
    re.IGNORECASE,
)
_SECTION = re.compile(
    r"^(?:分段标题|section(?: title)?|segment title)[ \t]*[:：][ \t]*([^\r\n]{1,256})",
    re.MULTILINE | re.IGNORECASE,
)
_SKU = re.compile(r"[（(]\s*SKU\s*[:：]\s*([^()（）]+)[）)]\s*$", re.IGNORECASE)
_VERSION = re.compile(r"(?<![a-z0-9])v\d+(?:\.\d+)*(?![a-z0-9])", re.IGNORECASE)
_TOKEN = re.compile(
    r"(?P<fence>^[ \t]*```)"
    r"|<(?P<close>/?)(?P<viewer>SchViewer|PictureViewer)\b[^<>]{0,256}>"
    r"|(?P<html><(?:img|a)\s[^<>]{0,4096}>)"
    r"|!?\[(?P<label>[^\[\]\r\n]{0,256})\]\(<?(?P<link>https?://(?:[^()<>\r\n]|\([^()\r\n]{0,128}\)){1,2048})>?\)",
    re.IGNORECASE | re.MULTILINE,
)
_ATTR = re.compile(
    r"""\s(src|href|alt|title)\s*=\s*(?:"([^"]*)"|'([^']*)'|([^\s>]+))""", re.IGNORECASE
)
_FILE = re.compile(r"\.(?:pdf|png|jpe?g|webp|gif|svg|bmp|avif)$", re.IGNORECASE)
_KINDS = {
    "schematic": r"原理图|原理圖|回路図|schematic|(?:^|[^a-z])sch(?:[^a-z]|$)",
    "pinout": r"管脚|引脚|针脚|ピン配置|pin[ _-]?(?:out|map|assignment)|gpio",
    "dimensions": r"尺寸|寸法|dimension|(?:module|product)[ _-]?size",
    "diagram": r"示意图|框图|接线图|方向图|diagram|orientation|配線図",
    "appearance": r"外观|外觀|产品照片|外観|appearance|product[ _-]?(?:image|photo)",
}
_MAX_ATTACHMENTS = 64


def _context(block: str) -> dict:
    header = _HEADER.match(block)
    product = sku = version = None
    if header:
        label = header["label"].strip()
        code = _SKU.search(label)
        product = label[: code.start()].strip() if code else label
        sku = code[1].strip() if code else None
        revision = _VERSION.search(product)
        version = revision[0] if revision else None
    section = _SECTION.search(block, 0, 1024)
    return {
        "product": product,
        "sku": sku,
        "version": version,
        "section": section[1].strip() if section else None,
    }


def _kind(
    label: str, filename: str, section: str | None, viewer: str, pdf: bool
) -> str:
    # A combined section can cover multiple kinds. Prefer per-file clues,
    # and never put a schematic preview in a product gallery.
    if viewer == "schviewer":
        return "schematic"
    # A schematic-only heading must not be downgraded by a generic photo
    # label. Combined headings still need an unambiguous per-file clue.
    if section and re.search(_KINDS["schematic"], section, re.IGNORECASE):
        other = any(
            re.search(pat, section, re.IGNORECASE)
            for k, pat in _KINDS.items()
            if k != "schematic"
        )
        if not other:
            return "schematic"
    for clue in (label + " " + filename, section or ""):
        kinds = [
            k
            for k, pattern in _KINDS.items()
            if re.search(pattern, clue, re.IGNORECASE)
        ]
        if kinds:
            if len(kinds) != 1 or (pdf and kinds[0] == "appearance"):
                return "unknown"
            return kinds[0]
    return "appearance" if viewer == "pictureviewer" and not pdf else "unknown"


def _links(block: str) -> Iterator[tuple[str, int, str, str]]:
    viewer = ""
    fenced = False
    for token in _TOKEN.finditer(block):
        if token["fence"]:
            fenced = not fenced
        elif fenced:
            continue
        elif token["viewer"]:
            viewer = "" if token["close"] else token["viewer"].lower()
        elif token["html"]:
            attrs = {}
            for match in _ATTR.finditer(token["html"]):
                index = match.lastindex
                attrs[match[1].lower()] = (
                    match[index],
                    token.start() + match.start(index),
                )
            key = "src" if token["html"][:4].lower() == "<img" else "href"
            if key in attrs:
                label = attrs.get("alt") or attrs.get("title") or ("",)
                yield attrs[key][0], attrs[key][1], label[0], viewer
        else:
            yield token["link"], token.start("link"), token["label"], viewer


def _legacy_spans(text: str) -> Iterator[tuple[int, int]]:
    # Legacy callers supply concatenated text without ranked block spans.
    start = 0
    for separator in re.finditer(r"(?m)^---\r?\n", text):
        yield start, separator.start()
        start = separator.end()
    yield start, len(text)


def page_attachments(
    text: str,
    spans: list[tuple[int, int]] | None,
    offset: int,
    returned_chars: int,
) -> tuple[list[dict], bool]:
    """Assign a URL to the page containing its last character, once per occurrence."""
    end = offset + returned_chars
    items = []
    for start, stop in spans or _legacy_spans(text):
        if start >= end:
            break
        if stop <= offset:
            continue
        # Limit lookahead to a single link that might straddle the page end.
        block = text[start : min(stop, end + 4096)]
        context = _context(block)
        for raw, relative, label, viewer in _links(block):
            pos = start + relative
            if pos >= end:
                break
            if not offset < pos + len(raw) <= end or len(raw) > 2048:
                continue
            url = unescape(raw)
            try:
                parsed = urlsplit(url)
                if (
                    parsed.scheme not in ("http", "https")
                    or not parsed.hostname
                    or parsed.username is not None
                ):
                    continue
            except ValueError:
                continue
            filename = unquote(parsed.path.rsplit("/", 1)[-1])
            if not _FILE.search(filename):
                continue
            if len(items) == _MAX_ATTACHMENTS:
                return items, True
            kind = _kind(
                label,
                filename,
                context["section"],
                viewer,
                filename.lower().endswith(".pdf"),
            )
            items.append(dict(url=url, url_offset=pos, resource_type=kind, **context))
    return items, False
