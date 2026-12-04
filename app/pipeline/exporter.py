"""FFmpeg audio exporter for ready chapter packs.

The exporter concatenates every ``seg_*.opus`` of the selected ready chapters,
inserts the planned inter-segment pauses as Ogg/Opus silence, and muxes the
result either as MP3 or as an AAC ``.m4b`` with FFMETADATA chapter markers.
"""

from __future__ import annotations

import os
import re
import subprocess
import sys
import tempfile
from pathlib import Path
from typing import Any, Callable, Mapping, Sequence

from ..store.pack_store import PackStore
from .audio_post import (
    generate_silence_opus,
    ogg_opus_duration_ms,
    postprocess_pcm_to_opus,
    resolve_ffmpeg_bin,
)

_FORMATS = frozenset({"mp3", "m4b"})
_UNSAFE_FILENAME = re.compile(r'[<>:"/\\|?*\x00-\x1f]')
_MAX_FILENAME_LEN = 80


class ExportCancelledError(Exception):
    """Raised when the caller cancels an in-flight export."""


# ---------------------------------------------------------------------------
# FFMETADATA
# ---------------------------------------------------------------------------
def _escape_metadata_value(value: Any) -> str:
    """Escape a value according to the FFMETADATA1 key/value syntax."""
    text = "" if value is None else str(value)
    text = text.replace("\r\n", "\n").replace("\r", "\n")
    return (
        text.replace("\\", "\\\\")
        .replace("=", "\\=")
        .replace(";", "\\;")
        .replace("#", "\\#")
        .replace("\n", "\\\n")
    )


def _mapping_value(
    chapter: Mapping[str, Any] | Any, *keys: str, default: Any = ""
) -> Any:
    for key in keys:
        if isinstance(chapter, Mapping) and key in chapter:
            value = chapter[key]
        else:
            value = getattr(chapter, key, None)
        if value is not None:
            return value
    return default


def _as_int(value: Any, default: int = 0) -> int:
    try:
        return int(value)
    except (TypeError, ValueError):
        return default


def build_ffmetadata(
    book_title: str,
    chapters: Sequence[Mapping[str, Any]],
    *,
    author: str = "",
) -> str:
    """Return an ``;FFMETADATA1`` document with one chapter block per item."""
    lines = [";FFMETADATA1", f"title={_escape_metadata_value(book_title)}"]
    if str(author or "").strip():
        lines.append(f"artist={_escape_metadata_value(str(author).strip())}")
    for chapter in chapters or []:
        title = _mapping_value(
            chapter, "chapterTitle", "chapter_title", "title", default=""
        )
        start_ms = _as_int(
            _mapping_value(chapter, "startMs", "start_ms", "start", "START", default=0)
        )
        end_ms = _as_int(
            _mapping_value(chapter, "endMs", "end_ms", "end", "END", default=0)
        )
        lines.extend(
            [
                "[CHAPTER]",
                "TIMEBASE=1/1000",
                f"START={start_ms}",
                f"END={end_ms}",
                f"title={_escape_metadata_value(title)}",
            ]
        )
    return "\n".join(lines) + "\n"


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------
def _safe_filename(value: str, fallback: str = "book") -> str:
    name = _UNSAFE_FILENAME.sub("_", str(value or "")).strip(" .")
    name = re.sub(r"\s+", " ", name)
    if len(name) > _MAX_FILENAME_LEN:
        name = name[:_MAX_FILENAME_LEN].rstrip(" .")
    return name or fallback


def _concat_file_line(path: Path) -> str:
    """Format one concat-demuxer ``file`` directive with quoted paths."""
    text = str(path)
    if os.name == "nt":
        text = text.replace("\\", "/")
    # POSIX single-quote escaping: close the quote, escape the quote, reopen it.
    text = text.replace("'", "'\\''")
    return f"file '{text}'"


def _segment_duration_ms(segment: Mapping[str, Any], path: Path) -> int:
    for key in ("durationMs", "duration_ms", "ogg_opus_duration_ms"):
        value = segment.get(key)
        if value is None:
            continue
        duration = _as_int(value, 0)
        if duration > 0:
            return duration
    try:
        parsed = ogg_opus_duration_ms(path.read_bytes())
    except OSError:
        return 0
    return int(parsed or 0)


def _silence_opus(ms: int, ffmpeg_bin: str) -> bytes:
    try:
        data = generate_silence_opus(ms, ffmpeg_bin=ffmpeg_bin)
        if data:
            return data
    except Exception:
        pass
    frames = max(1, int(48000 * ms / 1000))
    pcm = b"\x00\x00" * frames
    return postprocess_pcm_to_opus(
        pcm,
        sample_rate=48000,
        bitrate="24k",
        ffmpeg_bin=ffmpeg_bin,
        already_preprocessed=True,
    )


def _run_ffmpeg(cmd: list[str]) -> subprocess.CompletedProcess[bytes]:
    kwargs: dict[str, Any] = {"capture_output": True, "check": False}
    if sys.platform == "win32":  # pragma: no cover - platform specific
        kwargs["creationflags"] = getattr(subprocess, "CREATE_NO_WINDOW", 0)
    return subprocess.run(cmd, **kwargs)


def _stderr_tail(result: subprocess.CompletedProcess[bytes]) -> str:
    stderr = result.stderr
    if isinstance(stderr, (bytes, bytearray)):
        text = bytes(stderr).decode("utf-8", "replace")
    else:  # pragma: no cover - defensive
        text = str(stderr or "")
    return text.strip()[-2000:]


# ---------------------------------------------------------------------------
# Export
# ---------------------------------------------------------------------------
def export_book_audio(
    pack_store: PackStore,
    book_hash: str,
    *,
    fmt: str = "mp3",
    content_digests: Sequence[str] | None = None,
    output_dir: Path | str | None = None,
    ffmpeg_bin: str = "",
    bitrate: str = "128k",
    on_progress: Callable[[int, int, str], None] | None = None,
    is_cancelled: Callable[[], bool] | None = None,
    title: str = "",
    author: str = "",
    cover_path: str = "",
    chapter_gap_ms: int = 0,
) -> dict[str, Any]:
    """Export every ready chapter of ``book_hash`` to one MP3 or M4B file."""
    format_name = str(fmt or "").strip().lower()
    if format_name not in _FORMATS:
        raise ValueError(f"Unsupported export format: {fmt!r}")

    try:
        gap_ms = int(chapter_gap_ms)
    except (TypeError, ValueError) as exc:
        raise ValueError(
            "chapter_gap_ms must be an integer between 0 and 5000"
        ) from exc
    if not 0 <= gap_ms <= 5000:
        raise ValueError("chapter_gap_ms must be between 0 and 5000")

    cover_file = Path(str(cover_path or "").strip()).expanduser()
    has_cover = bool(str(cover_path or "").strip())
    if has_cover and not cover_file.is_file():
        raise ValueError(f"Cover image not found: {cover_file}")

    author_text = str(author or "").strip()
    requested_title = str(title or "").strip()

    ffmpeg = resolve_ffmpeg_bin(ffmpeg_bin)
    cancelled = is_cancelled or (lambda: False)

    wanted: set[str] | None = None
    if content_digests is not None:
        wanted = {str(digest).strip().lower() for digest in content_digests}

    rows = sorted(
        pack_store.get_book_chapters(book_hash),
        key=lambda row: _as_int(row.get("chapter_index"), 0),
    )
    selected: list[tuple[dict[str, Any], str, dict[str, Any]]] = []
    for row in rows:
        if str(row.get("status") or "") != "ready":
            continue
        digest = str(row.get("content_digest") or "")
        if wanted is not None and digest.lower() not in wanted:
            continue
        manifest = pack_store.load_manifest(book_hash, digest)
        if not isinstance(manifest, dict):
            continue
        segments = manifest.get("segments")
        if not isinstance(segments, list):
            continue
        selected.append((row, digest, manifest))

    if not selected:
        raise ValueError(
            f"No ready chapters with a valid manifest.json for book {book_hash}"
        )

    book = pack_store.get_book(book_hash) or {}
    book_title = str(book.get("book_title") or "").strip() or "book"
    resolved_title = requested_title or book_title

    target_dir = (
        Path(output_dir).expanduser()
        if output_dir is not None
        else Path(pack_store.data_dir) / "exports"
    )
    target_dir.mkdir(parents=True, exist_ok=True)
    out_name = (
        f"{_safe_filename(resolved_title)}_{str(book_hash).lower()[:8]}.{format_name}"
    )
    out_path = target_dir / out_name

    total = len(selected)
    chapters_exported = 0
    total_duration_ms = 0
    metadata_chapters: list[dict[str, Any]] = []

    with tempfile.TemporaryDirectory(prefix="inkpaper-export-") as temp_name:
        temp_dir = Path(temp_name)
        concat_files: list[Path] = []
        silence_cache: dict[int, Path] = {}

        def silence_path(pause_ms: int) -> Path:
            cached = silence_cache.get(pause_ms)
            if cached is not None:
                return cached
            path = temp_dir / f"silence_{pause_ms}ms.opus"
            path.write_bytes(_silence_opus(pause_ms, ffmpeg))
            silence_cache[pause_ms] = path
            return path

        for index, (row, digest, manifest) in enumerate(selected):
            if cancelled():
                raise ExportCancelledError("Export cancelled")
            chapter_title = str(
                manifest.get("chapterTitle")
                or row.get("chapter_title")
                or f"第{index + 1}章"
            )
            if on_progress is not None:
                on_progress(index, total, chapter_title)

            pack_dir = pack_store.pack_dir(book_hash, digest)
            chapter_files: list[Path] = []
            chapter_duration_ms = 0
            for segment in manifest.get("segments") or []:
                if not isinstance(segment, Mapping):
                    continue
                audio_file = str(
                    segment.get("audioFile")
                    or segment.get("audio_file")
                    or ""
                ).strip()
                if not audio_file:
                    segment_id = str(
                        segment.get("segmentId")
                        or segment.get("segment_id")
                        or ""
                    ).strip()
                    if segment_id:
                        audio_file = f"{segment_id}.opus"
                if not audio_file:
                    continue
                segment_path = pack_dir / Path(audio_file).name
                if not segment_path.is_file():
                    continue
                chapter_files.append(segment_path)
                chapter_duration_ms += _segment_duration_ms(segment, segment_path)

                pause_ms = _as_int(
                    segment.get("pauseAfterMs")
                    or segment.get("pause_after_ms")
                    or 0,
                    0,
                )
                if pause_ms > 0:
                    pause_ms = max(50, min(5000, pause_ms))
                    chapter_files.append(silence_path(pause_ms))
                    chapter_duration_ms += pause_ms

            if not chapter_files:
                continue

            if gap_ms > 0 and chapters_exported > 0:
                concat_files.append(silence_path(gap_ms))
                total_duration_ms += gap_ms

            start_ms = total_duration_ms
            total_duration_ms += chapter_duration_ms
            metadata_chapters.append(
                {
                    "chapterTitle": chapter_title,
                    "startMs": start_ms,
                    "endMs": total_duration_ms,
                }
            )
            concat_files.extend(chapter_files)
            chapters_exported += 1

        if not concat_files:
            raise ValueError(
                f"No existing segment audio found for book {book_hash}"
            )

        concat_path = temp_dir / "concat.txt"
        concat_lines = ["ffconcat version 1.0"]
        concat_lines.extend(_concat_file_line(path) for path in concat_files)
        concat_path.write_text("\n".join(concat_lines) + "\n", encoding="utf-8")

        if format_name == "mp3":
            cmd = [
                ffmpeg,
                "-y",
                "-f",
                "concat",
                "-safe",
                "0",
                "-i",
                str(concat_path),
            ]
            if has_cover:
                cmd.extend(["-i", str(cover_file)])
            cmd.extend(["-map", "0:a"])
            if has_cover:
                cmd.extend(
                    [
                        "-map",
                        "1:v",
                        "-c:v",
                        "copy",
                        "-id3v2_version",
                        "3",
                        "-metadata:s:v",
                        "title=Album cover",
                        "-metadata:s:v",
                        "comment=Cover (front)",
                    ]
                )
            cmd.extend(["-c:a", "libmp3lame", "-b:a", bitrate])
            if has_cover or requested_title:
                cmd.extend(["-metadata", f"title={resolved_title}"])
            if author_text:
                cmd.extend(["-metadata", f"artist={author_text}"])
            cmd.append(str(out_path))
        else:
            metadata_path = temp_dir / "ffmetadata.txt"
            metadata_path.write_text(
                build_ffmetadata(
                    resolved_title, metadata_chapters, author=author_text
                ),
                encoding="utf-8",
            )
            cmd = [
                ffmpeg,
                "-y",
                "-f",
                "concat",
                "-safe",
                "0",
                "-i",
                str(concat_path),
                "-i",
                str(metadata_path),
            ]
            if has_cover:
                cmd.extend(["-i", str(cover_file)])
            cmd.extend(["-map", "0:a"])
            if has_cover:
                cmd.extend(["-map", "2:v"])
            cmd.extend(
                [
                    "-map_metadata",
                    "1",
                    "-c:a",
                    "aac",
                    "-b:a",
                    bitrate,
                ]
            )
            if has_cover:
                cmd.extend(
                    [
                        "-c:v",
                        "copy",
                        "-disposition:v:0",
                        "attached_pic",
                    ]
                )
            if requested_title and not has_cover:
                cmd.extend(["-metadata", f"title={resolved_title}"])
            if author_text:
                cmd.extend(["-metadata", f"artist={author_text}"])
            cmd.extend(
                [
                    "-movflags",
                    "+faststart",
                    "-f",
                    "ipod",
                    str(out_path),
                ]
            )

        result = _run_ffmpeg(cmd)
        if result.returncode != 0:
            out_path.unlink(missing_ok=True)
            tail = _stderr_tail(result)
            raise RuntimeError(
                f"FFmpeg {format_name.upper()} export failed"
                f" (exit {result.returncode}): {tail}"
            )

    return {
        "outputPath": str(out_path),
        "format": format_name,
        "chaptersExported": chapters_exported,
        "totalDurationMs": int(total_duration_ms),
        "sizeBytes": out_path.stat().st_size if out_path.is_file() else 0,
    }


__all__ = ["ExportCancelledError", "build_ffmetadata", "export_book_audio"]
