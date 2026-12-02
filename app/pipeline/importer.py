"""Local TXT/EPUB book importer for the offline studio pipeline.

The importer turns raw book bytes into the same chapter payload the Android
client submits over ``POST /api/studio/jobs``: a ``bookUrl``/``bookHash`` pair
plus ordered chapters with normalised paragraphs and a stable content digest.
Both parsers are pure standard library so importing never touches the network.
"""

from __future__ import annotations

import hashlib
import io
import posixpath
import re
import zipfile
from html.parser import HTMLParser
from pathlib import Path
from typing import Any, Iterable, Sequence
from urllib.parse import unquote
from xml.etree import ElementTree

from .splitter import compute_content_digest

DEFAULT_CHAPTER_REGEX = (
    r"^\s*(第[0-9一二三四五六七八九十百千万零〇两]+[章节回卷集部篇][^\n]{0,40}"
    r"|(?:Chapter|CHAPTER)\s+\d+[^\n]{0,40}"
    r"|(?:序章|楔子|引子|尾声|番外|后记)[^\n]{0,30})\s*$"
)

_TEXT_EXTENSIONS = frozenset(
    {".txt", ".text", ".md", ".markdown", ".log", ".csv", ".tsv"}
)
_BINARY_EXTENSIONS = frozenset(
    {
        ".pdf",
        ".mobi",
        ".azw",
        ".azw3",
        ".doc",
        ".docx",
        ".rtf",
        ".odt",
        ".zip",
        ".rar",
        ".7z",
        ".tar",
        ".gz",
        ".exe",
        ".dll",
        ".bin",
        ".dat",
        ".db",
        ".sqlite",
        ".png",
        ".jpg",
        ".jpeg",
        ".gif",
        ".bmp",
        ".webp",
        ".mp3",
        ".m4a",
        ".m4b",
        ".wav",
        ".flac",
        ".ogg",
        ".opus",
        ".mp4",
        ".mkv",
        ".avi",
        ".mov",
    }
)


# ---------------------------------------------------------------------------
# Text decoding
# ---------------------------------------------------------------------------
def decode_txt_bytes(raw: bytes) -> tuple[str, str]:
    """Decode ``raw`` as UTF-8 (BOM tolerated) or a best-effort legacy codec."""
    data = bytes(raw or b"")
    try:
        return data.decode("utf-8-sig"), "utf-8-sig"
    except UnicodeDecodeError:
        pass

    try:
        from charset_normalizer import from_bytes

        best = from_bytes(data).best()
    except Exception:  # pragma: no cover - optional dependency failure
        best = None

    if best is not None:
        try:
            encoding = str(best.encoding or "utf-8")
            return str(best), encoding
        except Exception:  # pragma: no cover - defensive against odd matches
            pass
    return data.decode("gb18030", errors="replace"), "gb18030"


# ---------------------------------------------------------------------------
# Shared chapter assembly
# ---------------------------------------------------------------------------
def _clean_paragraphs(lines: Iterable[str]) -> list[str]:
    paragraphs: list[str] = []
    for line in lines:
        text = str(line).strip()
        if text:
            paragraphs.append(text)
    return paragraphs


def _build_book(
    raw: bytes,
    *,
    book_title: str,
    format_name: str,
    encoding: str,
    chapter_specs: Sequence[tuple[str, Iterable[str]]],
) -> dict[str, Any]:
    book_url = f"local://{hashlib.sha256(raw).hexdigest()[:16]}"
    chapters: list[dict[str, Any]] = []
    for title, raw_paragraphs in chapter_specs:
        paragraphs = _clean_paragraphs(raw_paragraphs)
        if not paragraphs:
            continue
        digest, includes_title = compute_content_digest(paragraphs, title)
        index = len(chapters)
        chapters.append(
            {
                "chapterIndex": index,
                "chapterUrl": f"{book_url}#ch-{index}",
                "chapterTitle": title,
                "paragraphs": paragraphs,
                "charCount": sum(len(paragraph) for paragraph in paragraphs),
                "contentDigest": digest,
                "includesTitle": includes_title,
            }
        )
    return {
        "bookTitle": book_title,
        "bookUrl": book_url,
        "bookHash": hashlib.md5(book_url.encode("utf-8")).hexdigest(),
        "format": format_name,
        "encoding": encoding,
        "totalChapters": len(chapters),
        "chapters": chapters,
    }


def _book_title_from_filename(filename: str) -> str:
    stem = Path(filename or "").stem.strip()
    return stem or "book"


# ---------------------------------------------------------------------------
# TXT
# ---------------------------------------------------------------------------
def _compile_chapter_regex(chapter_regex: str | re.Pattern[str] | None):
    if chapter_regex is None:
        return re.compile(DEFAULT_CHAPTER_REGEX)
    if hasattr(chapter_regex, "match"):
        return chapter_regex
    try:
        return re.compile(str(chapter_regex))
    except re.error as exc:
        raise ValueError(f"Invalid chapter regex: {exc}") from exc


def parse_txt_book(
    raw: bytes,
    *,
    filename: str = "book.txt",
    chapter_regex: str | None = None,
) -> dict[str, Any]:
    """Parse raw TXT bytes into ordered chapters split by heading lines."""
    pattern = _compile_chapter_regex(chapter_regex)
    text, encoding = decode_txt_bytes(raw)
    book_title = _book_title_from_filename(filename)

    chapter_specs: list[tuple[str, list[str]]] = []
    intro_lines: list[str] = []
    current_title: str | None = None
    current_lines: list[str] = []

    def flush_current() -> None:
        nonlocal current_title, current_lines
        if current_title is not None:
            chapter_specs.append((current_title, current_lines))
        current_title = None
        current_lines = []

    saw_heading = False
    for line in text.splitlines():
        if pattern.match(line):
            saw_heading = True
            if current_title is None:
                # Any prose before the first heading becomes an intro chapter.
                intro_lines.extend(current_lines)
                current_lines = []
            else:
                flush_current()
            current_title = line.strip()
        elif current_title is None:
            current_lines.append(line)
        else:
            current_lines.append(line)
    flush_current()

    specs: list[tuple[str, list[str]]] = []
    intro = _clean_paragraphs(intro_lines)
    if intro:
        specs.append(("序言", intro))
    specs.extend(chapter_specs)

    if not saw_heading:
        specs = [(book_title, _clean_paragraphs(text.splitlines()))]

    return _build_book(
        raw,
        book_title=book_title,
        format_name="txt",
        encoding=encoding,
        chapter_specs=specs,
    )


# ---------------------------------------------------------------------------
# EPUB
# ---------------------------------------------------------------------------
class _HtmlBlockExtractor(HTMLParser):
    """Collect visible block text and heading candidates from one XHTML page."""

    _BLOCK_TAGS = frozenset({"p", "div", "h1", "h2", "h3", "title"})
    _HEADING_TAGS = frozenset({"h1", "h2", "h3", "title"})
    _SKIP_TAGS = frozenset({"script", "style", "noscript"})

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.blocks: list[str] = []
        self.headings: list[tuple[str, str]] = []
        self._buffers: list[dict[str, Any]] = []
        self._tags: list[str] = []
        self._skip_depth = 0

    @staticmethod
    def _tag_name(tag: str) -> str:
        return tag.rsplit(":", 1)[-1].lower()

    def _new_buffer(self, tag: str) -> None:
        if self._buffers:
            self._buffers[-1]["nested"] = True
            self._buffers[-1]["chunks"].append("\n")
        self._buffers.append({"tag": tag, "chunks": [], "nested": False})
        self._tags.append(tag)

    def handle_starttag(self, tag: str, attrs) -> None:  # noqa: ANN001
        name = self._tag_name(tag)
        if name in self._SKIP_TAGS:
            self._skip_depth += 1
            return
        if self._skip_depth:
            return
        if name in self._BLOCK_TAGS:
            self._new_buffer(name)
        elif name == "br" and self._buffers:
            self._buffers[-1]["chunks"].append("\n")

    def handle_startendtag(self, tag: str, attrs) -> None:  # noqa: ANN001
        name = self._tag_name(tag)
        if self._skip_depth or name in self._SKIP_TAGS:
            return
        if name == "br" and self._buffers:
            self._buffers[-1]["chunks"].append("\n")

    def handle_endtag(self, tag: str) -> None:
        name = self._tag_name(tag)
        if name in self._SKIP_TAGS:
            if self._skip_depth:
                self._skip_depth -= 1
            return
        if self._skip_depth:
            return
        if name not in self._BLOCK_TAGS or not self._buffers:
            return
        if self._tags and self._tags[-1] != name:
            return
        self._tags.pop()
        buffer = self._buffers.pop()
        text = re.sub(r"\s+", " ", "".join(buffer["chunks"])).strip()
        # Only leaf <div> text is content; a div wrapping paragraphs is layout.
        if text and not (name == "div" and buffer["nested"]):
            self.blocks.append(text)
            if name in self._HEADING_TAGS:
                self.headings.append((name, text))
        if self._buffers:
            self._buffers[-1]["chunks"].append("\n")

    def handle_data(self, data: str) -> None:
        if self._skip_depth or not self._buffers:
            return
        if data:
            self._buffers[-1]["chunks"].append(data)


def _local_name(tag: Any) -> str:
    if not isinstance(tag, str):
        return ""
    return tag.rsplit("}", 1)[-1]


def _resolve_epub_href(base_dir: str, href: str) -> str:
    value = str(href or "").split("#", 1)[0].strip()
    if not value:
        return ""
    value = unquote(value)
    if value.startswith("/"):
        return posixpath.normpath(value.lstrip("/"))
    return posixpath.normpath(posixpath.join(base_dir, value))


def _find_opf_path(archive: zipfile.ZipFile) -> str:
    try:
        container = archive.read("META-INF/container.xml")
    except KeyError:
        container = b""
    if container:
        try:
            root = ElementTree.fromstring(container)
        except ElementTree.ParseError:
            root = None
        if root is not None:
            for element in root.iter():
                if _local_name(element.tag) != "rootfile":
                    continue
                full_path = (element.get("full-path") or "").strip()
                media_type = (element.get("media-type") or "").lower()
                if not full_path:
                    continue
                if (
                    not media_type
                    or "oebps-package" in media_type
                    or full_path.lower().endswith(".opf")
                ):
                    return full_path.lstrip("/")
    for name in archive.namelist():
        if name.lower().endswith(".opf"):
            return name
    raise ValueError("EPUB archive does not contain an OPF package document")


def _read_epub_package(
    root: ElementTree.Element,
) -> tuple[str, dict[str, tuple[str, str]], list[str]]:
    title = ""
    manifest: dict[str, tuple[str, str]] = {}
    spine: list[str] = []
    for element in root.iter():
        name = _local_name(element.tag)
        if name == "title" and not title:
            title = "".join(element.itertext()).strip()
        elif name == "item":
            item_id = (element.get("id") or "").strip()
            href = (element.get("href") or "").strip()
            media_type = (element.get("media-type") or "").strip().lower()
            if item_id and href:
                manifest[item_id] = (href, media_type)
        elif name == "itemref":
            idref = (element.get("idref") or "").strip()
            if idref:
                spine.append(idref)
    return title, manifest, spine


def _is_html_document(href: str, media_type: str) -> bool:
    lowered = href.lower()
    if media_type:
        return "html" in media_type or (
            "xml" in media_type and lowered.endswith((".xhtml", ".html", ".htm"))
        )
    return lowered.endswith((".xhtml", ".html", ".htm", ".xml"))


def _extract_html_page(raw: bytes) -> tuple[str, list[str]]:
    parser = _HtmlBlockExtractor()
    try:
        parser.feed(bytes(raw or b"").decode("utf-8", errors="replace"))
        parser.close()
    except Exception:  # pragma: no cover - HTMLParser is exceptionally rare to fail
        pass

    title = ""
    for wanted in ("h1", "h2", "h3", "title"):
        for tag, text in parser.headings:
            if tag == wanted and text:
                title = text
                break
        if title:
            break
    return title, parser.blocks


def parse_epub_book(
    raw: bytes, *, filename: str = "book.epub"
) -> dict[str, Any]:
    """Parse an EPUB archive using only the standard library."""
    book_title_fallback = _book_title_from_filename(filename)
    chapter_specs: list[tuple[str, list[str]]] = []

    with zipfile.ZipFile(io.BytesIO(bytes(raw or b""))) as archive:
        opf_path = _find_opf_path(archive)
        opf_dir = posixpath.dirname(opf_path)
        try:
            package_bytes = archive.read(opf_path)
        except KeyError as exc:
            raise ValueError(f"EPUB OPF document is missing: {opf_path}") from exc
        try:
            package_root = ElementTree.fromstring(package_bytes)
        except ElementTree.ParseError as exc:
            raise ValueError(f"Invalid EPUB OPF document: {exc}") from exc

        metadata_title, manifest, spine = _read_epub_package(package_root)
        for spine_index, idref in enumerate(spine):
            item = manifest.get(idref)
            if item is None:
                continue
            href, media_type = item
            if not _is_html_document(href, media_type):
                continue
            path = _resolve_epub_href(opf_dir, href)
            try:
                page_bytes = archive.read(path)
            except KeyError:
                continue
            title, blocks = _extract_html_page(page_bytes)
            if not blocks:
                # Empty page or a pure cover-image page.
                continue
            chapter_specs.append(
                (title or f"第{spine_index + 1}章", blocks)
            )

    return _build_book(
        raw,
        book_title=metadata_title or book_title_fallback,
        format_name="epub",
        encoding="utf-8",
        chapter_specs=chapter_specs,
    )


# ---------------------------------------------------------------------------
# Dispatch
# ---------------------------------------------------------------------------
def parse_local_book(
    file_path: str | Path | None = None,
    *,
    file_bytes: bytes | None = None,
    filename: str | None = None,
    chapter_regex: str | None = None,
) -> dict[str, Any]:
    """Import a local TXT/EPUB file into the job-submission chapter payload."""
    if file_bytes is None:
        if file_path is None:
            raise ValueError("parse_local_book requires file_path or file_bytes")
        raw = Path(file_path).read_bytes()
    else:
        raw = bytes(file_bytes)

    if filename:
        name = filename
    elif file_path is not None:
        name = Path(file_path).name
    else:
        name = "book.txt"

    suffix = Path(name).suffix.lower()
    if suffix == ".epub":
        book = parse_epub_book(raw, filename=name)
    elif suffix in _BINARY_EXTENSIONS:
        raise ValueError(f"Unsupported binary book format: {suffix}")
    else:
        # Unknown text extensions (including no extension) default to TXT.
        book = parse_txt_book(raw, filename=name, chapter_regex=chapter_regex)

    file_sha256_16 = hashlib.sha256(raw).hexdigest()[:16]
    book_url = f"local://{file_sha256_16}"
    book["bookUrl"] = book_url
    book["bookHash"] = hashlib.md5(book_url.encode("utf-8")).hexdigest()
    chapters = book.get("chapters") or []
    for index, chapter in enumerate(chapters):
        chapter["chapterIndex"] = index
        chapter["chapterUrl"] = f"{book_url}#ch-{index}"
    book["totalChapters"] = len(chapters)
    return book


__all__ = [
    "DEFAULT_CHAPTER_REGEX",
    "decode_txt_bytes",
    "parse_epub_book",
    "parse_local_book",
    "parse_txt_book",
]
