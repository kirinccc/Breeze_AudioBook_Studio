"""Stage 2 contract tests: splitter, quality gate, worker and pack routes.

Everything is hermetic: a fake ``TtsProvider`` supplies deterministic PCM and
FFmpeg is stubbed inside the worker tests (the HTTP silence route still uses
the real encoder, mirroring ``test_stage1.py``).
"""

from __future__ import annotations

import asyncio
import hashlib
import io
import json
import math
import zipfile
from array import array

import pytest
from fastapi.testclient import TestClient

from app.config import StudioConfig
from app.main import create_app
from app.pipeline.audio_post import SAMPLE_RATE
from app.pipeline.director import compute_segment_seed
from app.pipeline.quality_gate import evaluate_speech_speed
from app.pipeline.splitter import (
    DirectedSpan,
    compute_content_digest,
    extract_intact_spans,
    normalize_paragraphs,
    split_directed_spans,
)
from app.pipeline.worker import StudioWorker, planned_segment_to_dict
from app.providers.base import TtsProvider
from app.providers.breeze_cpp import RealtimePriorityGate
from app.store.pack_store import PackStore
from app.store.voice_store import VoiceStore


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------
def _sine_pcm(duration_ms: float, amplitude: float = 9000.0) -> bytes:
    frames = max(int(SAMPLE_RATE * duration_ms / 1000.0), 1)
    samples = array("h")
    for index in range(frames):
        value = int(round(amplitude * math.sin(2.0 * math.pi * 220.0 * index / SAMPLE_RATE)))
        samples.append(max(-32768, min(32767, value)))
    return samples.tobytes()


def _directed_from(span, *, speaker: str = "旁白", seed: int = 42) -> DirectedSpan:
    return DirectedSpan(
        paragraph_index=span.paragraph_index,
        text=span.text,
        is_dialogue=span.is_dialogue,
        open_offset_utf16=span.open_offset_utf16,
        inner_start_utf16=span.inner_start_utf16,
        inner_end_utf16=span.inner_end_utf16,
        close_end_utf16=span.close_end_utf16,
        speaker=speaker,
        seed=seed,
    )


class FakeTtsProvider(TtsProvider):
    """Deterministic provider whose audio length is driven by the seed."""

    provider_name = "fake"

    def __init__(self, durations: dict[int, float] | None = None, default_ms: float = 3000.0) -> None:
        self.calls: list[dict] = []
        self.durations = dict(durations or {})
        self.default_ms = default_ms

    async def health(self) -> dict:
        return {"status": "ok"}

    async def list_voices(self) -> list[dict]:
        return []

    async def synthesize_pcm(
        self,
        text: str,
        voice_id: str,
        instruction: str = "",
        cfg_scale: float | None = None,
        seed: int | None = None,
        split_chars: int = 150,
    ) -> bytes:
        self.calls.append(
            {
                "text": text,
                "voice_id": voice_id,
                "instruction": instruction,
                "cfg_scale": cfg_scale,
                "seed": seed,
                "split_chars": split_chars,
            }
        )
        return _sine_pcm(self.durations.get(seed, self.default_ms))

    async def synthesize_design_pcm(self, *args, **kwargs) -> bytes:  # pragma: no cover
        raise NotImplementedError

    async def register_voice(self, *args, **kwargs) -> dict:  # pragma: no cover
        raise NotImplementedError


@pytest.fixture()
def fast_audio(monkeypatch):
    """Replace FFmpeg in the worker with deterministic in-memory containers."""

    def fake_postprocess(pcm, sample_rate=SAMPLE_RATE, bitrate="40k", ffmpeg_bin="", compression_level=5, **_kwargs):
        return b"OggS" + pcm

    def fake_decode(data, sample_rate=SAMPLE_RATE, ffmpeg_bin=""):
        return data[4:]

    monkeypatch.setattr("app.pipeline.worker.postprocess_pcm_to_opus", fake_postprocess)
    monkeypatch.setattr("app.pipeline.worker.decode_audio_to_pcm", fake_decode)


def _make_worker(tmp_path, provider=None):
    config = StudioConfig(
        data_dir=str(tmp_path / "data"),
        voices_dir=str(tmp_path / "voices"),
        seed_wavs_dir=str(tmp_path / "seed_wavs"),
        chapter_title_announce=False,
        max_quality_retries=3,
    )
    store = PackStore(config.resolved_data_dir())
    provider = provider or FakeTtsProvider()
    voice_store = VoiceStore(
        config.resolved_voices_dir(), config.resolved_seed_wavs_dir()
    )
    worker = StudioWorker(
        store, provider, voice_store, RealtimePriorityGate(cooldown_sec=0.0), config
    )
    return store, provider, worker


def _seed_chapter(store: PackStore, paragraphs: list[str], title: str = "第一章"):
    book_url = "https://example.com/book/1"
    book_hash = hashlib.md5(book_url.encode("utf-8")).hexdigest()
    digest, includes_title = compute_content_digest(paragraphs, title)
    store.save_source(
        book_hash,
        digest,
        {
            "schemaVersion": 2,
            "bookUrl": book_url,
            "bookHash": book_hash,
            "chapterUrl": f"{book_url}/chapter/1",
            "chapterIndex": 0,
            "chapterTitle": title,
            "contentDigest": digest,
            "includesTitle": includes_title,
            "paragraphs": paragraphs,
        },
    )
    store.upsert_job_and_chapters(
        "job_test",
        book_hash,
        book_url,
        [
            {
                "contentDigest": digest,
                "chapterIndex": 0,
                "chapterUrl": f"{book_url}/chapter/1",
                "chapterTitle": title,
            }
        ],
    )
    return book_hash, digest


# ---------------------------------------------------------------------------
# Normalisation / digest
# ---------------------------------------------------------------------------
def test_normalize_paragraphs_strips_indent_marker_and_spaces():
    assert normalize_paragraphs(
        ["[袮꧁]  第一段 ", "\u3000第二段\u3000", "", "   "]
    ) == ["第一段", "第二段"]


def test_content_digest_is_indent_invariant():
    first, _ = compute_content_digest(["[袮꧁]  第一段内容。", "第二段内容。"])
    second, _ = compute_content_digest(["第一段内容。", "第二段内容。"])
    assert first == second


def test_content_digest_drops_duplicate_inline_title():
    digest, includes_title = compute_content_digest(
        ["第一章 初入山门", "山门之外，云海翻涌。"], "第一章 初入山门"
    )
    deduped, includes_title_again = compute_content_digest(
        ["山门之外，云海翻涌。"], "第一章 初入山门"
    )
    assert includes_title is True
    assert includes_title_again is False
    assert digest == deduped


# ---------------------------------------------------------------------------
# Splitter: UTF-16 offsets, long dialogue, tags, pronunciation, title
# ---------------------------------------------------------------------------
def test_splitter_uses_utf16_offsets_for_emoji():
    paragraph = "😀他说：“你好。”"
    dialogues = [s for s in extract_intact_spans([paragraph]) if s.is_dialogue]
    assert len(dialogues) == 1
    dialogue = dialogues[0]

    # The quote is Python index 4 but UTF-16 offset 5 (emoji is a surrogate pair).
    assert paragraph.index("“") == 4
    assert dialogue.open_offset_utf16 == 5
    assert dialogue.close_end_utf16 == 10

    segments = split_directed_spans([_directed_from(dialogue)], max_chars=150)
    assert len(segments) == 1
    assert segments[0].char_offset_in_paragraph == 5
    assert segments[0].char_length == 5
    assert segments[0].text == "“你好。”"


def test_splitter_long_dialogue_offsets_are_monotonic():
    inner = "走吧，" * 100
    text = "“" + inner + "”"
    span = DirectedSpan(
        paragraph_index=0,
        text=text,
        is_dialogue=True,
        open_offset_utf16=0,
        inner_start_utf16=1,
        inner_end_utf16=1 + len(inner),
        close_end_utf16=len(text),
    )
    segments = split_directed_spans([span], max_chars=150)
    assert len(segments) >= 2
    for segment in segments:
        assert segment.char_length <= 150
    for previous, following in zip(segments, segments[1:]):
        assert following.char_offset_in_paragraph >= (
            previous.char_offset_in_paragraph + previous.char_length
        )


def test_splitter_prefixes_vocal_tag_only_on_first_chunk():
    inner = "[笑]" + "走吧，" * 100
    text = "“" + inner + "”"
    span = DirectedSpan(
        paragraph_index=0,
        text=text,
        is_dialogue=True,
        open_offset_utf16=0,
        inner_start_utf16=1,
        inner_end_utf16=1 + len(inner),
        close_end_utf16=len(text),
    )
    segments = split_directed_spans([span], max_chars=150)
    assert len(segments) > 1
    assert segments[0].tts_text.startswith("[笑]")
    assert all("[笑]" not in item.tts_text for item in segments[1:])


def test_splitter_pronunciation_only_affects_tts_text():
    span = DirectedSpan(
        paragraph_index=0,
        text="行者无疆。",
        is_dialogue=False,
        open_offset_utf16=0,
        inner_start_utf16=0,
        inner_end_utf16=5,
        close_end_utf16=5,
    )
    segments = split_directed_spans(
        [span], max_chars=150, pronunciation_map={"行": "xíng"}
    )
    assert segments[0].text == "行者无疆。"
    assert segments[0].tts_text == "xíng者无疆。"


def test_splitter_optional_title_announcement():
    segments = split_directed_spans(
        [], max_chars=150, chapter_title="第一章 山门", announce_title=True
    )
    assert len(segments) == 1
    assert segments[0].paragraph_index == -1
    assert segments[0].pause_after_ms == 800
    assert segments[0].text == "第一章 山门"

    assert (
        split_directed_spans(
            [],
            chapter_title="第一章 山门",
            announce_title=True,
            includes_title=True,
        )
        == []
    )


# ---------------------------------------------------------------------------
# Quality gate
# ---------------------------------------------------------------------------
def test_quality_gate_accepts_short_lines():
    assert evaluate_speech_speed("嗯。", 400) == ("ok", "")
    assert evaluate_speech_speed("[叹气] 走吧。", 1200) == ("ok", "")


def test_quality_gate_flags_slow_and_fast_long_lines():
    long_text = "这是一段很长的测试旁白文本"
    slow_flag, slow_note = evaluate_speech_speed(long_text, 20000)
    fast_flag, fast_note = evaluate_speech_speed(long_text, 1000)
    assert slow_flag == "warn_speed" and "slow" in slow_note
    assert fast_flag == "warn_speed" and "fast" in fast_note


# ---------------------------------------------------------------------------
# StudioWorker
# ---------------------------------------------------------------------------
def test_worker_full_synthesis_writes_manifest_and_segments(tmp_path, fast_audio):
    store, _provider, worker = _make_worker(tmp_path, FakeTtsProvider(default_ms=3000))
    paragraphs = ["他推开门，走进房间。", "“你终于来了。”"]
    book_hash, digest = _seed_chapter(store, paragraphs)

    asyncio.run(worker.process_chapter(book_hash, digest))

    directory = store.pack_dir(book_hash, digest)
    manifest = json.loads((directory / "manifest.json").read_text(encoding="utf-8"))
    files = sorted(directory.glob("seg_*.opus"))
    assert files
    for path in files:
        assert path.read_bytes().startswith(b"OggS")

    assert manifest["schemaVersion"] == 2
    assert manifest["packVersion"] >= 1
    assert manifest["bookHash"] == book_hash
    assert manifest["contentDigest"] == digest
    assert manifest["offsetEncoding"] == "utf16"
    assert manifest["audioCodec"] == "opus"
    assert manifest["sampleRate"] == 48000
    assert manifest["ttsProvider"] == "fake"
    assert len(manifest["segments"]) == len(files)

    row = store.get_chapter_status(book_hash, digest)
    assert row is not None
    assert row["status"] == "ready"
    assert row["pack_version"] == manifest["packVersion"]


def test_worker_retries_quality_failure(tmp_path, fast_audio):
    text = "这是一段用于质量重试测试的旁白文本。"
    provider = FakeTtsProvider(default_ms=4000)
    store, _provider, worker = _make_worker(tmp_path, provider)
    book_hash, digest = _seed_chapter(store, [text])
    # Chapter 0 has no announced title segment, so the only span is index 0.
    expected_seed = compute_segment_seed(book_hash, 0, 0)
    provider.durations[expected_seed] = 1600

    asyncio.run(worker.process_chapter(book_hash, digest))

    seeds = [call["seed"] for call in provider.calls if call["text"] == text]
    assert seeds[0] == expected_seed
    assert expected_seed + 1 in seeds

    manifest = store.load_manifest(book_hash, digest)
    assert manifest is not None
    matching = [item for item in manifest["segments"] if item["text"] == text]
    assert matching and matching[0]["qualityFlag"] == "ok"


def test_worker_resumes_without_resynthesizing_existing_segment(tmp_path, fast_audio):
    paragraphs = ["第一段旁白内容。", "第二段旁白内容。"]
    provider = FakeTtsProvider(default_ms=3000)
    store, _provider, worker = _make_worker(tmp_path, provider)
    book_hash, digest = _seed_chapter(store, paragraphs)

    directed = [_directed_from(span) for span in extract_intact_spans(paragraphs)]
    planned = split_directed_spans(directed, max_chars=150)
    assert len(planned) == 2
    store.save_plan(
        book_hash,
        digest,
        {
            "schemaVersion": 2,
            "segments": [planned_segment_to_dict(item) for item in planned],
        },
    )
    store.write_segment(book_hash, digest, "seg_000", b"OggS-cached")
    store.save_segment_results(
        book_hash,
        digest,
        {
            "seg_000": {
                "segmentId": "seg_000",
                "audioFile": "seg_000.opus",
                "durationMs": 500,
                "qualityFlag": "ok",
                "qualityNote": "",
                "seed": 42,
            }
        },
    )

    asyncio.run(worker.process_chapter(book_hash, digest))

    called_texts = [call["text"] for call in provider.calls]
    assert planned[0].text not in called_texts
    assert planned[1].text in called_texts
    cached = store.pack_dir(book_hash, digest) / "seg_000.opus"
    assert cached.read_bytes() == b"OggS-cached"


# ---------------------------------------------------------------------------
# FastAPI Stage 2 routes
# ---------------------------------------------------------------------------
def test_studio_routes_end_to_end(tmp_path):
    config = StudioConfig(
        data_dir=str(tmp_path / "data"),
        voices_dir=str(tmp_path / "voices"),
        seed_wavs_dir=str(tmp_path / "seed_wavs"),
        chapter_title_announce=False,
    )
    app = create_app(config=config, provider=FakeTtsProvider(), start_worker=False)
    store = app.state.pack_store

    with TestClient(app) as client:
        book_url = "https://example.com/book/42"
        book_hash = hashlib.md5(book_url.encode("utf-8")).hexdigest()
        payload = {
            "bookUrl": book_url,
            "bookTitle": "测试书",
            "chapters": [
                {
                    "chapterUrl": f"{book_url}/chapter/1",
                    "chapterIndex": 0,
                    "chapterTitle": "第一章",
                    "paragraphs": ["第一段内容。", "第二段内容。"],
                }
            ],
        }

        submitted = client.post("/api/studio/jobs", json=payload)
        assert submitted.status_code == 200, submitted.text
        body = submitted.json()
        assert body["bookHash"] == book_hash
        assert body["jobId"]
        assert body["enqueued"] == 1
        assert body["total"] == 1

        chapters = client.get(f"/api/studio/books/{book_hash}/chapters")
        assert chapters.status_code == 200
        chapters_body = chapters.json()
        assert chapters_body["bookHash"] == book_hash
        assert chapters_body["total"] == 1
        item = chapters_body["chapters"][0]
        assert item["status"] == "pending"
        digest = item["contentDigest"]
        assert len(digest) == 16

        assert (
            client.get(f"/api/studio/packs/{book_hash}/{digest}.zip").status_code
            == 404
        )
        assert (
            client.get(
                f"/api/studio/packs/{book_hash}/{digest}/manifest"
            ).status_code
            == 404
        )

        manifest = {
            "schemaVersion": 2,
            "packVersion": 7,
            "bookUrl": book_url,
            "bookHash": book_hash,
            "chapterUrl": item["chapterUrl"],
            "chapterIndex": 0,
            "chapterTitle": item["chapterTitle"],
            "contentDigest": digest,
            "includesTitle": False,
            "offsetEncoding": "utf16",
            "audioCodec": "opus",
            "sampleRate": 48000,
            "ttsProvider": "fake",
            "segments": [
                {
                    "segmentId": "seg_000",
                    "text": "第一段内容。",
                    "audioFile": "seg_000.opus",
                    "durationMs": 500,
                    "qualityFlag": "ok",
                }
            ],
        }
        store.save_manifest_atomic(book_hash, digest, manifest)
        store.write_segment(book_hash, digest, "seg_000", b"OggS-fake-opus")
        store.mark_chapter_ready(book_hash, digest, 7, 0)

        pack_url = f"/api/studio/packs/{book_hash}/{digest}.zip"
        packed = client.get(pack_url)
        assert packed.status_code == 200
        assert packed.headers["content-type"].split(";")[0] == "application/zip"
        assert packed.headers["etag"] == '"7"'
        with zipfile.ZipFile(io.BytesIO(packed.content)) as archive:
            assert sorted(archive.namelist()) == ["manifest.json", "seg_000.opus"]
            stored_manifest = json.loads(archive.read("manifest.json"))
            assert stored_manifest["packVersion"] == 7
            assert archive.read("seg_000.opus") == b"OggS-fake-opus"

        not_modified = client.get(
            pack_url, headers={"If-None-Match": packed.headers["etag"]}
        )
        assert not_modified.status_code == 304

        manifest_response = client.get(
            f"/api/studio/packs/{book_hash}/{digest}/manifest"
        )
        assert manifest_response.status_code == 200
        assert manifest_response.json()["packVersion"] == 7

        segment_response = client.get(
            f"/api/studio/packs/{book_hash}/{digest}/segments/seg_000.opus"
        )
        assert segment_response.status_code == 200
        assert segment_response.headers["content-type"].split(";")[0] == "audio/ogg"
        assert segment_response.content == b"OggS-fake-opus"

        silence = client.get("/api/studio/silence/120.opus")
        assert silence.status_code == 200
        assert silence.headers["content-type"].split(";")[0] == "audio/ogg"
        assert silence.content[:4] == b"OggS"

        health = client.get("/health")
        assert health.status_code == 200
        assert isinstance(health.json()["studio"], dict)
        assert health.json()["studio"]["ready"] >= 1
