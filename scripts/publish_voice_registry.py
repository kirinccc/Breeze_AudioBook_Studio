#!/usr/bin/env python3
"""Publish the Batch 4 voice factory output as a static ``registry.json``.

The two factory tracks emit the same intermediate layout::

    <input_dir>/breeze/<voice_id>.breeze
    <input_dir>/samples/<voice_id>.opus
    <input_dir>/meta.json

This script merges one or more of those directories, validates every voice,
recomputes the SHA-256/size of the real artifacts (never trusting stale meta
values), summarizes the packs (including the recommended ``core_starter``
pack) and writes both the upload directory and the standard registry::

    <output_dir>/registry.json
    <output_dir>/breeze/<voice_id>.breeze
    <output_dir>/samples/<voice_id>.opus

Typical usage::

    python scripts/publish_voice_registry.py \
        --input-dir data/voice_factory/neural_seed \
        --input-dir data/voice_factory/design_curated \
        --output-dir dist/voice_registry \
        --base-url https://huggingface.co/datasets/<user>/<repo>/resolve/main

    python scripts/publish_voice_registry.py --bench-local-voices 200 \
        --bench-output-dir data/voice_factory/bench_voices \
        --bench-source-breeze data/voice_factory/neural_seed/breeze/example.breeze

``httpx`` is imported lazily so importing this module for the offline unit
tests never touches the network stack.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import shutil
import sys
import tempfile
import time
from pathlib import Path
from typing import Any, Mapping, Sequence

# Running ``python scripts/publish_voice_registry.py`` puts ``scripts/`` on
# sys.path; make the repository root importable as well.
_REPO_ROOT = Path(__file__).resolve().parents[1]
if str(_REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(_REPO_ROOT))

from app.store.voice_store import VoiceStore  # noqa: E402

SCHEMA_VERSION = 1
ENGINE_COMPAT = "breeze-tts-2"
DEFAULT_REGISTRY_ID = "breeze_studio_official_curated"
DEFAULT_REGISTRY_NAME = "Breeze 演播级音色库"
DEFAULT_VERSION = "1.0.0"
DEFAULT_OUTPUT_DIR = _REPO_ROOT / "data" / "voice_factory" / "publish"
DEFAULT_BASE_URL = (
    "https://huggingface.co/datasets/kirinccc/breeze_audiobook_voices"
    "/resolve/main"
)
REGISTRY_FILENAME = "registry.json"
BENCH_PREFIX = "bench_voice"

VALID_ORIGIN_TYPES = ("neural_seed", "design_curated", "community", "custom")
REQUIRED_TAG_FIELDS = ("gender", "age", "timbre_tags", "persona_tags", "genres")

# Display metadata for the pack summaries.  Unknown pack ids fall back to the
# raw id so future packs never break publishing.
PACK_LABELS: dict[str, tuple[str, str]] = {
    "core_starter": (
        "核心入门包",
        "推荐首次安装的核心演播音色包，覆盖不同性别、年龄与题材的最小可用集合。",
    ),
    "narrator_core": ("旁白主力", "适合各类题材的平稳旁白主力音色。"),
    "dialect_voice": ("方言特色", "粤语、台湾国语及地方口音特色音色。"),
    "bilingual_doc": ("多语种纪实", "适合纪录片与多语种文本的沉稳音色。"),
    "modern_urban": ("现代都市", "都市、职场与情感题材音色。"),
    "suspense_mystery": ("悬疑灵异", "悬疑、灵异与刑侦题材的低沉音色。"),
    "xianxia_cast": ("仙侠角色", "仙侠、修真题材的角色音色。"),
    "youth_cast": ("青春角色", "青春、校园与成长题材音色。"),
    "family_life": ("家庭生活", "家庭、生活与温情题材音色。"),
}

_REQUIRED_TEXT_FIELDS = ("voice_id", "name", "origin_type")
_VOICE_COPY_FIELDS = (
    "voice_id",
    "name",
    "description",
    "gender",
    "age",
    "category",
    "language",
    "is_narrator",
    "timbre_tags",
    "persona_tags",
    "genres",
    "pack_name",
    "pack_ids",
    "origin_type",
    "sample_text",
    "base_cps",
    "duration_ms",
    "rms_dbfs",
    "design_seed",
    "cfg_scale",
    "edge_voice",
    "pitch",
    "rate",
)


class PublishError(RuntimeError):
    """A clean, actionable registry publishing failure."""


# ---------------------------------------------------------------------------
# Small helpers
# ---------------------------------------------------------------------------
def _text(value: Any) -> str:
    return "" if value is None else str(value).strip()


def _as_text_list(value: Any) -> list[str]:
    if isinstance(value, (list, tuple)):
        raw = value
    elif isinstance(value, str) and value.strip():
        raw = [value]
    else:
        return []
    result: list[str] = []
    for item in raw:
        tag = _text(item)
        if tag and tag not in result:
            result.append(tag)
    return result


def _utc_now() -> str:
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())


def _sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _atomic_write_bytes(path: Path, data: bytes) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(
        prefix=f".{path.name}.", suffix=".tmp", dir=str(path.parent)
    )
    try:
        with os.fdopen(fd, "wb") as handle:
            handle.write(data)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(tmp_name, path)
    except BaseException:
        try:
            os.unlink(tmp_name)
        except OSError:
            pass
        raise


def _atomic_write_json(path: Path, payload: Any) -> None:
    text = json.dumps(payload, ensure_ascii=False, indent=2) + "\n"
    _atomic_write_bytes(path, text.encode("utf-8"))


def _read_json(path: Path) -> Any:
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None


# ---------------------------------------------------------------------------
# Loading / validation
# ---------------------------------------------------------------------------
def load_voice_entries(input_dir: str | Path) -> list[dict[str, Any]]:
    """Read the ``meta.json`` voice entries of one intermediate directory."""
    directory = Path(input_dir).expanduser()
    payload = _read_json(directory / "meta.json")
    if payload is None:
        raise PublishError(f"无法读取中间产物 meta.json：{directory / 'meta.json'}")
    if isinstance(payload, dict):
        entries = payload.get("voices") or payload.get("entries") or []
    elif isinstance(payload, list):
        entries = payload
    else:
        raise PublishError(f"meta.json 格式不正确：{directory / 'meta.json'}")
    if not isinstance(entries, list):
        raise PublishError(f"meta.json 的 voices 必须是数组：{directory}")
    return [dict(item) for item in entries if isinstance(item, Mapping)]


def _resolve_artifact(
    input_dir: Path,
    entry: Mapping[str, Any],
    *,
    key: str,
    subdir: str,
    suffix: str,
    voice_id: str,
) -> Path | None:
    """Locate a real, non-empty artifact for *entry* inside *input_dir*."""
    candidates: list[Path] = []
    raw = _text(entry.get(key))
    if raw:
        path = Path(raw).expanduser()
        if path.is_absolute():
            candidates.extend((path, input_dir / path.name))
        else:
            candidates.extend((input_dir / path, input_dir / subdir / path.name))
    candidates.append(input_dir / subdir / f"{voice_id}{suffix}")
    for candidate in candidates:
        try:
            if candidate.is_file() and candidate.stat().st_size > 0:
                return candidate
        except OSError:
            continue
    return None


def validate_entries(entries: Sequence[Mapping[str, Any]]) -> list[str]:
    """Return human-readable validation problems for merged voice entries."""
    problems: list[str] = []
    seen: set[str] = set()
    for index, entry in enumerate(entries, 1):
        voice_id = _text(entry.get("voice_id"))
        label = f"第 {index} 条（{voice_id or '?'}）"
        if not voice_id:
            problems.append(f"{label}: 缺少 voice_id")
        elif not VoiceStore.is_safe_voice_id(voice_id):
            problems.append(f"{label}: voice_id 不合法（只允许 A-Z a-z 0-9 _ -）")
        elif voice_id in seen:
            problems.append(f"{label}: voice_id 重复")
        else:
            seen.add(voice_id)

        for field in _REQUIRED_TEXT_FIELDS:
            if field != "voice_id" and not _text(entry.get(field)):
                problems.append(f"{label}: 缺少字段 {field}")

        if not _text(entry.get("gender")):
            problems.append(f"{label}: gender 不能为空")
        if not _text(entry.get("age")):
            problems.append(f"{label}: age 不能为空")
        for field in ("timbre_tags", "persona_tags", "genres"):
            if not _as_text_list(entry.get(field)):
                problems.append(f"{label}: {field} 必须是非空标签列表")

        origin_type = _text(entry.get("origin_type"))
        if origin_type not in VALID_ORIGIN_TYPES:
            problems.append(
                f"{label}: origin_type 必须是 "
                + " / ".join(VALID_ORIGIN_TYPES)
                + f"，实际为 {origin_type!r}"
            )
    return problems


def _prepare_voices(
    input_dirs: Sequence[str | Path],
) -> list[dict[str, Any]]:
    """Load every track, validate it, and hash the real artifacts."""
    merged: list[dict[str, Any]] = []
    for raw_dir in input_dirs:
        directory = Path(raw_dir).expanduser()
        if not directory.is_dir():
            raise PublishError(f"输入目录不存在：{directory}")
        for entry in load_voice_entries(directory):
            entry["_input_dir"] = str(directory)
            merged.append(entry)

    problems = validate_entries(merged)
    if problems:
        raise PublishError("注册表校验失败：\n  - " + "\n  - ".join(problems))

    prepared: list[dict[str, Any]] = []
    missing: list[str] = []
    for entry in merged:
        directory = Path(_text(entry.get("_input_dir")))
        voice_id = _text(entry.get("voice_id"))
        breeze_path = _resolve_artifact(
            directory,
            entry,
            key="breeze_file",
            subdir="breeze",
            suffix=".breeze",
            voice_id=voice_id,
        )
        if breeze_path is None:
            missing.append(f"{voice_id}: 缺少非空 .breeze 文件（{directory / 'breeze'}）")
            continue
        sample_path = _resolve_artifact(
            directory,
            entry,
            key="sample_file",
            subdir="samples",
            suffix=".opus",
            voice_id=voice_id,
        )
        breeze_bytes = breeze_path.read_bytes()
        sample_bytes = sample_path.read_bytes() if sample_path else b""
        if not sample_bytes:
            missing.append(f"{voice_id}: 缺少非空 .opus 样音（{directory / 'samples'}）")
            continue
        item = dict(entry)
        item["_input_dir"] = str(directory)
        item["_breeze_path"] = str(breeze_path)
        item["_sample_path"] = str(sample_path)
        item["_breeze_bytes"] = breeze_bytes
        item["_sample_bytes"] = sample_bytes
        item["breeze_sha256"] = _sha256_bytes(breeze_bytes)
        item["breeze_size_bytes"] = len(breeze_bytes)
        item["sample_sha256"] = _sha256_bytes(sample_bytes)
        item["sample_size_bytes"] = len(sample_bytes)
        prepared.append(item)
    if missing:
        raise PublishError("注册表校验失败：\n  - " + "\n  - ".join(missing))
    return prepared


# ---------------------------------------------------------------------------
# Registry assembly
# ---------------------------------------------------------------------------
def _clean_pack_id(entry: Mapping[str, Any]) -> tuple[str, list[str]]:
    pack_ids = _as_text_list(entry.get("pack_ids"))
    pack_name = _text(entry.get("pack_name"))
    if not pack_name and pack_ids:
        pack_name = pack_ids[0]
    if pack_name and pack_name not in pack_ids:
        pack_ids.append(pack_name)
    return pack_name, pack_ids


def build_packs(voices: Sequence[Mapping[str, Any]]) -> list[dict[str, Any]]:
    """Aggregate the ``packs`` summary from every voice's pack ids."""
    buckets: dict[str, dict[str, Any]] = {}
    for voice in voices:
        voice_id = _text(voice.get("voice_id"))
        for pack_id in _as_text_list(voice.get("pack_ids")):
            bucket = buckets.setdefault(
                pack_id,
                {
                    "pack_id": pack_id,
                    "name": PACK_LABELS.get(pack_id, (pack_id, ""))[0],
                    "description": PACK_LABELS.get(pack_id, ("", ""))[1],
                    "count": 0,
                    "voice_ids": [],
                },
            )
            if voice_id and voice_id not in bucket["voice_ids"]:
                bucket["voice_ids"].append(voice_id)

    recommended = buckets.setdefault(
        "core_starter",
        {
            "pack_id": "core_starter",
            "name": PACK_LABELS["core_starter"][0],
            "description": PACK_LABELS["core_starter"][1],
            "count": 0,
            "voice_ids": [],
        },
    )
    recommended["recommended"] = True

    packs: list[dict[str, Any]] = []
    for pack_id in sorted(
        buckets, key=lambda item: (item != "core_starter", item)
    ):
        bucket = buckets[pack_id]
        bucket["voice_ids"].sort()
        bucket["count"] = len(bucket["voice_ids"])
        packs.append(bucket)
    return packs


def _registry_voice(
    entry: Mapping[str, Any], *, base_url: str, version: str
) -> dict[str, Any]:
    voice = {
        field: entry.get(field) for field in _VOICE_COPY_FIELDS if field in entry
    }
    voice_id = _text(entry.get("voice_id"))
    pack_name, pack_ids = _clean_pack_id(entry)
    voice.update(
        {
            "voice_id": voice_id,
            "name": _text(entry.get("name")) or voice_id,
            "description": _text(entry.get("description")),
            "gender": _text(entry.get("gender")).upper(),
            "age": _text(entry.get("age")).lower(),
            "timbre_tags": _as_text_list(entry.get("timbre_tags")),
            "persona_tags": _as_text_list(entry.get("persona_tags")),
            "genres": _as_text_list(entry.get("genres")),
            "pack_name": pack_name,
            "pack_ids": pack_ids,
            "origin_type": _text(entry.get("origin_type")),
            "version": version,
            "breeze_url": f"{base_url.rstrip('/')}/breeze/{voice_id}.breeze",
            "breeze_sha256": _text(entry.get("breeze_sha256")),
            "breeze_size_bytes": int(entry.get("breeze_size_bytes") or 0),
            "sample_url": f"{base_url.rstrip('/')}/samples/{voice_id}.opus",
            "sample_sha256": _text(entry.get("sample_sha256")),
            "sample_size_bytes": int(entry.get("sample_size_bytes") or 0),
        }
    )
    return voice


def publish_registry(
    input_dirs: Sequence[str | Path],
    *,
    output_dir: str | Path,
    base_url: str,
    registry_id: str = DEFAULT_REGISTRY_ID,
    name: str = DEFAULT_REGISTRY_NAME,
    version: str = DEFAULT_VERSION,
    updated_at: str = "",
) -> dict[str, Any]:
    """Merge the factory tracks and write ``registry.json`` + upload files."""
    if isinstance(input_dirs, (str, Path)):
        input_dirs = [input_dirs]
    dirs = [Path(item).expanduser() for item in input_dirs]
    if not dirs:
        raise PublishError("至少需要一个 --input-dir")

    base = _text(base_url)
    if not base.lower().startswith(("https://", "http://localhost", "http://127.0.0.1")):
        raise PublishError(
            f"--base-url 必须是 https:// 静态前缀（本地调试允许 127.0.0.1），"
            f"实际为 {base!r}"
        )

    prepared = _prepare_voices(dirs)
    if not prepared:
        raise PublishError("没有可发布的音色条目")

    output = Path(output_dir).expanduser()
    breeze_out = output / "breeze"
    samples_out = output / "samples"
    breeze_out.mkdir(parents=True, exist_ok=True)
    samples_out.mkdir(parents=True, exist_ok=True)

    voices: list[dict[str, Any]] = []
    for entry in prepared:
        voice_id = _text(entry.get("voice_id"))
        shutil.copyfile(entry["_breeze_path"], breeze_out / f"{voice_id}.breeze")
        shutil.copyfile(entry["_sample_path"], samples_out / f"{voice_id}.opus")
        voices.append(_registry_voice(entry, base_url=base, version=version))

    packs = build_packs(voices)
    registry = {
        "schema_version": SCHEMA_VERSION,
        "registry_id": _text(registry_id) or DEFAULT_REGISTRY_ID,
        "name": _text(name) or DEFAULT_REGISTRY_NAME,
        "engine_compat": ENGINE_COMPAT,
        "updated_at": _text(updated_at) or _utc_now(),
        "version": _text(version) or DEFAULT_VERSION,
        "packs": packs,
        "voices": voices,
    }
    _atomic_write_json(output / REGISTRY_FILENAME, registry)
    return registry


# ---------------------------------------------------------------------------
# Pre-release cold-start benchmark helpers
# ---------------------------------------------------------------------------
def bench_local_voices(
    output_dir: str | Path,
    count: int,
    *,
    source_breeze: str | Path | None = None,
) -> list[Path]:
    """Create *count* test ``.breeze`` files for a cold-start benchmark."""
    total = int(count)
    if total <= 0:
        raise PublishError("--bench-local-voices 必须是正整数")
    target_dir = Path(output_dir).expanduser()
    target_dir.mkdir(parents=True, exist_ok=True)

    payload = b""
    if source_breeze:
        source = Path(source_breeze).expanduser()
        if not source.is_file() or source.stat().st_size <= 0:
            raise PublishError(f"样本 .breeze 不存在或为空：{source}")
        payload = source.read_bytes()
    if not payload:
        payload = b"BREEZE_BENCH_VOICE\n"

    created: list[Path] = []
    for index in range(1, total + 1):
        target = target_dir / f"{BENCH_PREFIX}_{index:04d}.breeze"
        _atomic_write_bytes(target, payload)
        created.append(target)
    return created


def measure_cold_start(
    base_url: str,
    *,
    timeout_sec: float = 300.0,
    interval_sec: float = 1.0,
) -> dict[str, Any]:
    """Measure ``/health`` readiness and the first ``/v1/voices`` latency."""
    import httpx  # noqa: PLC0415 - lazy for offline imports

    base = _text(base_url).rstrip("/")
    started = time.monotonic()
    deadline = started + max(1.0, float(timeout_sec))
    with httpx.Client(base_url=base, trust_env=True, timeout=30.0) as client:
        while True:
            try:
                response = client.get("/health")
                if response.status_code == 200:
                    break
            except Exception:  # noqa: BLE001 - server not up yet
                pass
            if time.monotonic() >= deadline:
                raise PublishError(f"等待 {base}/health 就绪超时")
            time.sleep(max(0.1, float(interval_sec)))
        health_sec = round(time.monotonic() - started, 3)

        voices_started = time.monotonic()
        response = client.get("/v1/voices")
        response.raise_for_status()
        voices_sec = round(time.monotonic() - voices_started, 3)
        voice_count = 0
        try:
            body = response.json()
            if isinstance(body, dict):
                raw = body.get("voices") or body.get("data") or []
            else:
                raw = body
            if isinstance(raw, list):
                voice_count = len(raw)
        except ValueError:
            voice_count = 0

    return {
        "health_sec": health_sec,
        "voices_sec": voices_sec,
        "total_sec": round(time.monotonic() - started, 3),
        "voice_count": voice_count,
    }


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------
def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description=(
            "Merge Batch 4 intermediate voice directories into a static "
            "registry.json upload bundle."
        )
    )
    parser.add_argument(
        "--input-dir",
        action="append",
        default=[],
        help="Intermediate directory to merge; repeat for track one + track two",
    )
    parser.add_argument(
        "--output-dir",
        default=str(DEFAULT_OUTPUT_DIR),
        help=f"Publish/upload directory (default: {DEFAULT_OUTPUT_DIR})",
    )
    parser.add_argument(
        "--base-url",
        default=DEFAULT_BASE_URL,
        help="Static asset base URL (HF resolve prefix or GitHub Releases assets)",
    )
    parser.add_argument(
        "--registry-id", default=DEFAULT_REGISTRY_ID, help="registry_id value"
    )
    parser.add_argument(
        "--name", default=DEFAULT_REGISTRY_NAME, help="Human readable registry name"
    )
    parser.add_argument(
        "--version", default=DEFAULT_VERSION, help="Registry version string"
    )
    parser.add_argument(
        "--updated-at",
        default="",
        help="Override updated_at (default: current UTC time)",
    )
    parser.add_argument(
        "--bench-local-voices",
        type=int,
        default=0,
        metavar="COUNT",
        help="Generate COUNT test .breeze files for a cold-start benchmark",
    )
    parser.add_argument(
        "--bench-output-dir",
        default="",
        help="Directory for generated benchmark .breeze files",
    )
    parser.add_argument(
        "--bench-source-breeze",
        default="",
        help="Copy this real .breeze as the benchmark payload",
    )
    parser.add_argument(
        "--breeze-url",
        default="",
        help="breeze-server base URL; probes /health and /v1/voices after benching",
    )
    parser.add_argument(
        "--bench-timeout",
        type=float,
        default=300.0,
        help="Cold-start readiness timeout in seconds (default: 300)",
    )
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)

    try:
        if args.bench_local_voices:
            bench_dir = (
                Path(args.bench_output_dir).expanduser()
                if args.bench_output_dir
                else Path(args.output_dir).expanduser() / "bench_voices"
            )
            created = bench_local_voices(
                bench_dir,
                args.bench_local_voices,
                source_breeze=args.bench_source_breeze or None,
            )
            print(
                f"已生成 {len(created)} 份测试 .breeze：{bench_dir}"
            )
            if args.breeze_url:
                metrics = measure_cold_start(
                    args.breeze_url, timeout_sec=args.bench_timeout
                )
                print(
                    "冷启动：/health {health_sec}s，/v1/voices {voices_sec}s，"
                    "总耗时 {total_sec}s，加载 {voice_count} 个音色".format(**metrics)
                )
            return 0

        if not args.input_dir:
            parser.error("发布模式至少需要一个 --input-dir（或使用 --bench-local-voices）")
        registry = publish_registry(
            args.input_dir,
            output_dir=args.output_dir,
            base_url=args.base_url,
            registry_id=args.registry_id,
            name=args.name,
            version=args.version,
            updated_at=args.updated_at,
        )
    except PublishError as exc:
        print(f"错误：{exc}", file=sys.stderr)
        return 1

    print(
        f"已发布 {len(registry['voices'])} 个音色、{len(registry['packs'])} 个包："
        f"{Path(args.output_dir).expanduser() / REGISTRY_FILENAME}"
    )
    return 0


if __name__ == "__main__":
    sys.exit(main())
