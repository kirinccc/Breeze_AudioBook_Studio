"""Chapter text normalisation and segment planning for the Stage 2 pipeline.

The Android client measures highlight spans in UTF-16 code units (Kotlin
strings are UTF-16), therefore every offset produced here is expressed in
UTF-16 code units rather than Python code points.  A surrogate pair such as
``"😀"`` therefore occupies ``2`` units and must never be split in half.
"""

from __future__ import annotations

import hashlib
import re
import unicodedata
from dataclasses import dataclass
from typing import Iterable

OFFICIAL_VOCAL_TAGS: tuple[str, ...] = (
    "[笑]",
    "[叹气]",
    "[咳嗽]",
    "[清嗓子]",
)

_QUOTE_PAIRS = {"“": "”", "「": "」", "『": "』"}
_OPENING_QUOTES = frozenset(_QUOTE_PAIRS)
_CLOSING_QUOTES = frozenset(_QUOTE_PAIRS.values())
_SENTENCE_BREAKS = frozenset("。！？.!?；;\n")
_COMMA_BREAKS = frozenset("，,、")
_INDENT_MARKER = "[袮꧁]"

_VOCAL_TAG_MAP = {
    "轻笑": "[笑]",
    "笑": "[笑]",
    "[轻笑]": "[笑]",
    "[笑]": "[笑]",
    "叹气": "[叹气]",
    "叹息": "[叹气]",
    "[叹气]": "[叹气]",
    "咳嗽": "[咳嗽]",
    "[咳嗽]": "[咳嗽]",
    "清嗓子": "[清嗓子]",
    "[清嗓子]": "[清嗓子]",
}

_TITLE_DECORATIONS = (
    " \t\r\n\u3000《》〈〉【】[]〔〕（）()「」『』“”‘’\"'"
    "·•—–-_~～:：.。!！?？,，;；、"
)


# ---------------------------------------------------------------------------
# Basic helpers
# ---------------------------------------------------------------------------
def utf16_len(text: str) -> int:
    """Return the length of ``text`` in UTF-16 code units."""
    return len(text.encode("utf-16-le")) // 2


def _utf16_width(char: str) -> int:
    return 2 if ord(char) > 0xFFFF else 1


def _utf16_index(text: str, index: int) -> int:
    """Convert a Python string index into a UTF-16 code-unit offset."""
    if index <= 0:
        return 0
    if index >= len(text):
        return utf16_len(text)
    return utf16_len(text[:index])


def _is_trim_char(char: str) -> bool:
    return ord(char) <= 0x20 or char == "\u3000"


def normalize_paragraph(text: str) -> str:
    """Normalise a single paragraph.

    The web-novel indent marker ``[袮꧁]`` is replaced with a space and every
    leading/trailing ASCII control/space or ideographic space is removed.
    """
    if not text:
        return ""
    cleaned = str(text).replace(_INDENT_MARKER, " ")
    start = 0
    end = len(cleaned)
    while start < end and _is_trim_char(cleaned[start]):
        start += 1
    while end > start and _is_trim_char(cleaned[end - 1]):
        end -= 1
    return cleaned[start:end]


def normalize_paragraphs(paragraphs: Iterable[str] | None) -> list[str]:
    """Normalise every paragraph and drop paragraphs that become empty."""
    if not paragraphs:
        return []
    result: list[str] = []
    for raw in paragraphs:
        if raw is None:
            continue
        normalized = normalize_paragraph(raw)
        if normalized:
            result.append(normalized)
    return result


def normalize_title_for_dedup(text: str) -> str:
    """Return a comparison key used to detect a duplicated chapter title."""
    if not text:
        return ""
    cleaned = re.sub(r"\s+", "", normalize_paragraph(text))
    cleaned = cleaned.strip(_TITLE_DECORATIONS)
    return cleaned.lower()


def compute_content_digest(
    paragraphs: list[str], chapter_title: str = ""
) -> tuple[str, bool]:
    """Compute the stable chapter digest and whether the title was inline.

    Returns ``(digest, includes_title)``.  ``includes_title`` is ``True`` when
    the first paragraph duplicated ``chapter_title`` and was removed from the
    digested body.
    """
    normalized = normalize_paragraphs(paragraphs)
    includes_title = False
    body = normalized
    if normalized and chapter_title:
        title_key = normalize_title_for_dedup(chapter_title)
        if title_key and normalize_title_for_dedup(normalized[0]) == title_key:
            includes_title = True
            body = normalized[1:]

    payload = "\n".join(body) if body else "\n".join(normalized)
    digest = hashlib.sha256(payload.encode("utf-8")).hexdigest()[:16]
    return digest, includes_title


def sanitize_vocal_tag(tag: str) -> str:
    """Map a loose vocal hint to one of the four official Breeze tags."""
    if not tag:
        return ""
    return _VOCAL_TAG_MAP.get(str(tag).strip(), "")


def apply_pronunciation(
    text: str, pronunciation_map: dict[str, str] | None
) -> str:
    """Apply a pronunciation dictionary, longest source key first."""
    if not text or not pronunciation_map:
        return text
    pairs: list[tuple[str, str]] = []
    for key, value in pronunciation_map.items():
        source = str(key) if key is not None else ""
        if not source:
            continue
        target = "" if value is None else str(value)
        pairs.append((source, target))
    pairs.sort(key=lambda item: len(item[0]), reverse=True)
    result = text
    for source, target in pairs:
        result = result.replace(source, target)
    return result


def _is_effective_char(char: str) -> bool:
    """True for characters that carry spoken content (not space/punctuation)."""
    if char.isspace():
        return False
    return not unicodedata.category(char).startswith("P")


def _has_speech(text: str) -> bool:
    return any(_is_effective_char(char) for char in text)


def _trim_ws_bounds(text: str, start: int, end: int) -> tuple[int, int]:
    while start < end and text[start].isspace():
        start += 1
    while end > start and text[end - 1].isspace():
        end -= 1
    return start, end


# ---------------------------------------------------------------------------
# Span dataclasses
# ---------------------------------------------------------------------------
@dataclass
class IntactSpan:
    """An unsplit narration or dialogue span with UTF-16 offsets."""

    paragraph_index: int
    text: str
    is_dialogue: bool
    open_offset_utf16: int
    inner_start_utf16: int
    inner_end_utf16: int
    close_end_utf16: int
    speaker: str = "旁白"
    gender: str = "U"
    age_group: str = "adult"

    # -- camelCase API aliases ------------------------------------------
    @property
    def paragraphIndex(self) -> int:
        return self.paragraph_index

    @property
    def isDialogue(self) -> bool:
        return self.is_dialogue

    @property
    def charOffsetInParagraph(self) -> int:
        return self.open_offset_utf16

    @property
    def charLength(self) -> int:
        return self.close_end_utf16 - self.open_offset_utf16

    @property
    def inner_text(self) -> str:
        if self.is_dialogue and self.text[:1] in _OPENING_QUOTES:
            if self.text[-1:] in _CLOSING_QUOTES:
                return self.text[1:-1]
            return self.text[1:]
        return self.text

    @property
    def innerText(self) -> str:
        return self.inner_text


@dataclass
class DirectedSpan:
    """An intact span annotated by the rule engine or the LLM director."""

    paragraph_index: int
    text: str
    is_dialogue: bool
    open_offset_utf16: int
    inner_start_utf16: int
    inner_end_utf16: int
    close_end_utf16: int
    speaker: str = "旁白"
    voice_id: str = ""
    voice_name: str = ""
    gender: str = "U"
    age_group: str = "adult"
    persona: str = ""
    emotion: str = ""
    emotion_level: str = ""
    vocal_tag: str = ""
    pause_after_ms: int | None = None
    seed: int = 42
    is_ephemeral_speaker: bool = False

    @property
    def paragraphIndex(self) -> int:
        return self.paragraph_index

    @property
    def isDialogue(self) -> bool:
        return self.is_dialogue

    @property
    def emotionLevel(self) -> str:
        return self.emotion_level

    @property
    def voiceId(self) -> str:
        return self.voice_id

    @property
    def voiceName(self) -> str:
        return self.voice_name

    @property
    def ageGroup(self) -> str:
        return self.age_group

    @property
    def vocalTag(self) -> str:
        return self.vocal_tag

    @property
    def pauseAfterMs(self) -> int | None:
        return self.pause_after_ms

    @property
    def inner_text(self) -> str:
        if self.is_dialogue and self.text[:1] in _OPENING_QUOTES:
            if self.text[-1:] in _CLOSING_QUOTES:
                return self.text[1:-1]
            return self.text[1:]
        return self.text

    @property
    def innerText(self) -> str:
        return self.inner_text


@dataclass
class PlannedSegment:
    """A single TTS-ready segment prior to audio synthesis."""

    segment_id: str
    paragraph_index: int
    segment_index: int
    is_last_in_paragraph: bool
    char_offset_in_paragraph: int
    char_length: int
    text: str
    tts_text: str
    is_dialogue: bool
    speaker: str
    voice_id: str
    voice_name: str
    emotion: str = ""
    emotion_level: str = ""
    vocal_tag: str = ""
    seed: int = 42
    audio_file: str = ""
    duration_ms: int = 0
    pause_after_ms: int = 0
    quality_flag: str = "ok"
    quality_note: str = ""

    # -- camelCase aliases mirroring ManifestSegment ---------------------
    @property
    def segmentId(self) -> str:
        return self.segment_id

    @property
    def paragraphIndex(self) -> int:
        return self.paragraph_index

    @property
    def segmentIndex(self) -> int:
        return self.segment_index

    @property
    def isLastInParagraph(self) -> bool:
        return self.is_last_in_paragraph

    @property
    def charOffsetInParagraph(self) -> int:
        return self.char_offset_in_paragraph

    @property
    def charLength(self) -> int:
        return self.char_length

    @property
    def ttsText(self) -> str:
        return self.tts_text

    @property
    def isDialogue(self) -> bool:
        return self.is_dialogue

    @property
    def voiceId(self) -> str:
        return self.voice_id

    @property
    def voiceName(self) -> str:
        return self.voice_name

    @property
    def emotionLevel(self) -> str:
        return self.emotion_level

    @property
    def vocalTag(self) -> str:
        return self.vocal_tag

    @property
    def audioFile(self) -> str:
        return self.audio_file

    @property
    def durationMs(self) -> int:
        return self.duration_ms

    @property
    def pauseAfterMs(self) -> int:
        return self.pause_after_ms

    @property
    def qualityFlag(self) -> str:
        return self.quality_flag

    @property
    def qualityNote(self) -> str:
        return self.quality_note


# ---------------------------------------------------------------------------
# Intact span extraction
# ---------------------------------------------------------------------------
_SPEECH_PREFIX_RE = re.compile(
    r"(?:说道|问道|答道|回道|回答|笑道|怒道|叹道|喝道|喊道|叫道|低声道|沉声道|"
    r"冷笑道|嗤笑道|淡淡道|开口道|问|说|答|道|喊|喝)$"
)


def _find_quote_spans(text: str) -> list[tuple[int, int, int]]:
    """Find quote spans as ``(open_index, inner_end, close_end_exclusive)``.

    When a closing quote is missing at the tail of the paragraph, the span is
    tolerated as dialogue up to the end of the paragraph provided the quote is
    introduced by a speech verb/colon and actually contains spoken content.
    """
    spans: list[tuple[int, int, int]] = []
    index = 0
    length = len(text)
    while index < length:
        closing = _QUOTE_PAIRS.get(text[index])
        if closing is not None:
            close_index = text.find(closing, index + 1)
            if close_index > index + 1:
                spans.append((index, close_index, close_index + 1))
                index = close_index + 1
                continue
            if close_index < 0:
                tail = text[index + 1 :]
                prefix = text[:index].rstrip()
                if (
                    not any(char in _OPENING_QUOTES for char in tail)
                    and prefix
                    and (
                        prefix.endswith(("：", ":"))
                        or _SPEECH_PREFIX_RE.search(prefix)
                    )
                    and _has_speech(tail)
                ):
                    spans.append((index, length, length))
                    index = length
                    continue
        index += 1
    return spans


def _narration_span(
    paragraph_index: int, paragraph: str, start: int, end: int
) -> IntactSpan | None:
    start, end = _trim_ws_bounds(paragraph, start, end)
    if end <= start:
        return None
    text = paragraph[start:end]
    if not _has_speech(text):
        return None
    offset_start = _utf16_index(paragraph, start)
    offset_end = _utf16_index(paragraph, end)
    return IntactSpan(
        paragraph_index=paragraph_index,
        text=text,
        is_dialogue=False,
        open_offset_utf16=offset_start,
        inner_start_utf16=offset_start,
        inner_end_utf16=offset_end,
        close_end_utf16=offset_end,
    )


def extract_intact_spans(paragraphs: list[str]) -> list[IntactSpan]:
    """Split normalised paragraphs into intact narration and quote spans."""
    spans: list[IntactSpan] = []
    normalized = normalize_paragraphs(paragraphs)
    for paragraph_index, paragraph in enumerate(normalized):
        quote_spans = _find_quote_spans(paragraph)
        if not quote_spans:
            span = _narration_span(paragraph_index, paragraph, 0, len(paragraph))
            if span is not None:
                spans.append(span)
            continue

        cursor = 0
        for open_index, inner_end, close_end in quote_spans:
            if open_index > cursor:
                span = _narration_span(
                    paragraph_index, paragraph, cursor, open_index
                )
                if span is not None:
                    spans.append(span)

            inner_text = paragraph[open_index + 1 : inner_end]
            if _has_speech(inner_text):
                spans.append(
                    IntactSpan(
                        paragraph_index=paragraph_index,
                        text=paragraph[open_index:close_end],
                        is_dialogue=True,
                        open_offset_utf16=_utf16_index(paragraph, open_index),
                        inner_start_utf16=_utf16_index(paragraph, open_index + 1),
                        inner_end_utf16=_utf16_index(paragraph, inner_end),
                        close_end_utf16=_utf16_index(paragraph, close_end),
                    )
                )
            cursor = close_end

        if cursor < len(paragraph):
            span = _narration_span(paragraph_index, paragraph, cursor, len(paragraph))
            if span is not None:
                spans.append(span)
    return spans


# ---------------------------------------------------------------------------
# Long span splitting
# ---------------------------------------------------------------------------
def _find_break(text: str, start: int, end: int) -> int:
    """Return the exclusive cut position for the best break within a range."""
    for index in range(end - 1, start - 1, -1):
        if text[index] in _SENTENCE_BREAKS:
            return index + 1
    for index in range(end - 1, start - 1, -1):
        if text[index] in _COMMA_BREAKS:
            return index + 1
    return 0


def _merge_silent_ranges(
    text: str, ranges: list[tuple[int, int]]
) -> list[tuple[int, int]]:
    """Ensure no punctuation-only chunk is emitted in isolation.

    Quotes and ellipsis fragments are merged into a neighbouring chunk so the
    first chunk still starts at the opening quote and the last chunk still
    ends at the closing quote.
    """
    if not ranges:
        return []
    merged: list[tuple[int, int]] = []
    pending: list[tuple[int, int]] = []
    for start, end in ranges:
        if not _has_speech(text[start:end]):
            if merged:
                previous_start, _ = merged[-1]
                merged[-1] = (previous_start, end)
            else:
                pending.append((start, end))
            continue
        if pending:
            start = pending[0][0]
            pending.clear()
        merged.append((start, end))
    if pending:
        if merged:
            previous_start, _ = merged[-1]
            merged[-1] = (previous_start, pending[-1][1])
        else:
            merged.extend(pending)
    return merged


def _split_ranges(text: str, max_chars: int) -> list[tuple[int, int]]:
    """Split ``text`` into UTF-16-safe ranges of at most ``max_chars`` units."""
    if not text:
        return []
    limit = max(int(max_chars or 0), 1)
    if utf16_len(text) <= limit:
        return [(0, len(text))]

    ranges: list[tuple[int, int]] = []
    start = 0
    length = len(text)
    while start < length:
        width = 0
        end = start
        while end < length:
            char_width = _utf16_width(text[end])
            if width + char_width > limit and end > start:
                break
            width += char_width
            end += 1
        if end <= start:  # pragma: no cover - defensive, ord() width <= 2
            end = start + 1
        if end < length:
            cut = _find_break(text, start, end)
            if cut > start:
                end = cut

        trimmed_start, trimmed_end = _trim_ws_bounds(text, start, end)
        if trimmed_end > trimmed_start:
            ranges.append((trimmed_start, trimmed_end))
        start = end

    return _merge_silent_ranges(text, ranges)


def _strip_quote_edges(text: str) -> str:
    start = 0
    end = len(text)
    while start < end and (
        text[start] in _OPENING_QUOTES or text[start] in _CLOSING_QUOTES
    ):
        start += 1
    while end > start and (
        text[end - 1] in _OPENING_QUOTES or text[end - 1] in _CLOSING_QUOTES
    ):
        end -= 1
    return text[start:end].strip()


def _leading_vocal_tag(text: str) -> str:
    stripped = text.lstrip()
    for tag in OFFICIAL_VOCAL_TAGS:
        if stripped.startswith(tag):
            return tag
    match = re.match(r"\s*(\[[^\]\n]{1,8}\])", text)
    if match:
        return sanitize_vocal_tag(match.group(1))
    return ""


def split_directed_spans(
    spans: list[DirectedSpan],
    max_chars: int = 150,
    pronunciation_map: dict[str, str] | None = None,
    chapter_title: str = "",
    announce_title: bool = False,
    includes_title: bool = False,
    narrator_voice_id: str = "",
    narrator_voice_name: str = "",
    pause_scale: float = 1.0,
) -> list[PlannedSegment]:
    """Split directed spans into TTS-ready ``PlannedSegment`` objects.

    Every returned segment keeps exact UTF-16 offsets against its normalised
    paragraph.  Punctuation and speaker attribution remain untouched in
    ``text``; only ``tts_text`` receives pronunciation substitutions and the
    per-span vocal tag (on the first chunk only).
    """
    planned: list[PlannedSegment] = []

    def append_segment(
        *,
        paragraph_index: int,
        text: str,
        tts_text: str,
        is_dialogue: bool,
        speaker: str,
        voice_id: str,
        voice_name: str,
        emotion: str,
        emotion_level: str,
        vocal_tag: str,
        seed: int,
        char_offset: int,
        char_length: int,
        is_last: bool,
        pause_after_ms: int,
    ) -> None:
        index = len(planned)
        planned.append(
            PlannedSegment(
                segment_id=f"seg_{index:03d}",
                paragraph_index=paragraph_index,
                segment_index=index,
                is_last_in_paragraph=is_last,
                char_offset_in_paragraph=char_offset,
                char_length=char_length,
                text=text,
                tts_text=tts_text,
                is_dialogue=is_dialogue,
                speaker=speaker,
                voice_id=voice_id,
                voice_name=voice_name,
                emotion=emotion,
                emotion_level=emotion_level,
                vocal_tag=vocal_tag,
                seed=seed,
                pause_after_ms=pause_after_ms,
            )
        )

    def scale_pause(raw_pause: int) -> int:
        """Scale a non-title pause and quantise it to 20 ms within 80-1200 ms."""
        scaled = int(round((raw_pause * float(pause_scale)) / 20.0) * 20)
        return min(max(scaled, 80), 1200)

    title = chapter_title.strip() if chapter_title else ""
    if announce_title and title and not includes_title:
        append_segment(
            paragraph_index=-1,
            text=title,
            tts_text=apply_pronunciation(title, pronunciation_map),
            is_dialogue=False,
            speaker="旁白",
            voice_id=narrator_voice_id,
            voice_name=narrator_voice_name,
            emotion="",
            emotion_level="",
            vocal_tag="",
            seed=42,
            char_offset=0,
            char_length=utf16_len(title),
            is_last=True,
            pause_after_ms=800,
        )

    for span_index, span in enumerate(spans or []):
        text = span.text or ""
        if not text:
            continue
        ranges = _split_ranges(text, max_chars)
        if not ranges:
            continue

        next_span = spans[span_index + 1] if span_index + 1 < len(spans) else None
        same_paragraph_next = (
            next_span is not None
            and next_span.paragraph_index == span.paragraph_index
        )
        last_span_in_paragraph = not same_paragraph_next
        speaker = (span.speaker or "旁白").strip() or "旁白"

        span_tag = sanitize_vocal_tag(span.vocal_tag)
        if span.is_dialogue:
            existing_tag = _leading_vocal_tag(text)
            if existing_tag:
                span_tag = existing_tag

        override = span.pause_after_ms
        last_chunk_index = len(ranges) - 1

        for chunk_index, (start, end) in enumerate(ranges):
            chunk_text = text[start:end]
            is_first_chunk = chunk_index == 0
            is_last_chunk = chunk_index == last_chunk_index

            tts_source = (
                _strip_quote_edges(chunk_text) if span.is_dialogue else chunk_text
            )
            tts_text = apply_pronunciation(tts_source, pronunciation_map)
            chunk_tag = span_tag if is_first_chunk else ""
            if chunk_tag and not tts_text.lstrip().startswith(chunk_tag):
                tts_text = f"{chunk_tag} {tts_text}".strip()

            if is_last_chunk:
                if override is not None:
                    raw_pause = int(override)
                elif last_span_in_paragraph:
                    raw_pause = 320
                elif next_span is not None and (
                    (next_span.speaker or "旁白").strip() or "旁白"
                ) != speaker:
                    raw_pause = 180
                else:
                    raw_pause = 120
                pause_after_ms = scale_pause(raw_pause)
                is_last = last_span_in_paragraph
            else:
                pause_after_ms = scale_pause(120)
                is_last = False

            append_segment(
                paragraph_index=span.paragraph_index,
                text=chunk_text,
                tts_text=tts_text,
                is_dialogue=span.is_dialogue,
                speaker=speaker,
                voice_id=span.voice_id,
                voice_name=span.voice_name,
                emotion=span.emotion,
                emotion_level=getattr(span, "emotion_level", ""),
                vocal_tag=chunk_tag,
                seed=span.seed,
                char_offset=span.open_offset_utf16
                + _utf16_index(text, start),
                char_length=utf16_len(chunk_text),
                is_last=is_last,
                pause_after_ms=pause_after_ms,
            )

    return planned


__all__ = [
    "DirectedSpan",
    "IntactSpan",
    "OFFICIAL_VOCAL_TAGS",
    "PlannedSegment",
    "apply_pronunciation",
    "compute_content_digest",
    "extract_intact_spans",
    "normalize_paragraph",
    "normalize_paragraphs",
    "normalize_title_for_dedup",
    "sanitize_vocal_tag",
    "split_directed_spans",
    "utf16_len",
]
