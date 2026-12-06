#!/usr/bin/env python3
"""Harvest cloud Breeze Blue voices into local .breeze voices and 48 kHz Opus samples."""
from __future__ import annotations
import argparse, asyncio, hashlib, json, os, random, re, sys, tempfile, time
from collections import Counter
from pathlib import Path
from typing import Any, Sequence
_REPO_ROOT = Path(__file__).resolve().parents[1]
if str(_REPO_ROOT) not in sys.path: sys.path.insert(0, str(_REPO_ROOT))
from scripts import voice_qc  # noqa: E402
from scripts.harvest_neural_voices import collect_breeze_file, register_voice_with_breeze_server  # noqa: E402
DEFAULT_PRESETS = _REPO_ROOT / "scripts" / "voice_factory_presets" / "breeze_cloud_curated.json"
DEFAULT_OUTPUT_DIR = _REPO_ROOT / "data" / "voice_factory" / "breeze_cloud"
DEFAULT_CLOUD_URL, DEFAULT_SERVER_URL = "https://api.breeze.blue", "http://127.0.0.1:8080"
DEFAULT_VOICES_DIR = Path("D:/Ant_Project/breeze-tts2-local/voices")
ACCEPTANCE_TEXT = "清晨的阳光落在安静的街道上，人们开始了新一天平静的生活。"
SAMPLE_RATE = 24000
SAFE_VOICE_ID_RE = re.compile(r"^[A-Za-z0-9_-]{1,64}$")
_GENDERS, _AGES = {"M", "F", "U"}, {"child", "youth", "adult", "middle", "elder"}
_CATEGORIES, _ORIGINS = {"narrator", "character"}, {"cloud_breeze_seed"}
_REQUIRED_TEXT = ("voice_id", "cloud_voice_id", "name", "description", "gender", "age", "category", "language", "pack_name", "origin_type", "sample_text")
_REQUIRED_LISTS = ("timbre_tags", "persona_tags", "genres", "pack_ids")
_META_FIELDS = ("voice_id", "cloud_voice_id", "name", "description", "gender", "age", "category", "language", "is_narrator", "timbre_tags", "persona_tags", "genres", "pack_name", "pack_ids", "origin_type", "cloud_category", "cloud_tones", "cloud_preview_url", "sample_text")
class HarvestError(RuntimeError):
    """A clean, actionable CLI failure."""
class PresetError(ValueError):
    """The curated preset JSON is missing or invalid."""
def _text(value: Any) -> str: return "" if value is None else str(value).strip()
def _as_list(value: Any) -> list[str]: return [_text(v) for v in value if _text(v)] if isinstance(value, (list, tuple)) else ([_text(value)] if _text(value) else [])
def _utc_now() -> str: return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
def _sha256(data: bytes) -> str: return hashlib.sha256(data).hexdigest()
def _redact(message: str, secret: str) -> str: return message.replace(secret, "***") if secret else message
def _atomic_write_bytes(path: Path, data: bytes) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(prefix=f".{path.name}.", suffix=".tmp", dir=str(path.parent))
    with os.fdopen(fd, "wb") as handle:
        handle.write(data); handle.flush(); os.fsync(handle.fileno())
    os.replace(tmp_name, path)
def _atomic_write_json(path: Path, payload: dict[str, Any]) -> None:
    _atomic_write_bytes(path, (json.dumps(payload, ensure_ascii=False, indent=2) + "\n").encode("utf-8"))
def _read_json(path: Path) -> dict[str, Any]:
    try: payload = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError): return {}
    return payload if isinstance(payload, dict) else {}
def _is_cjk(char: str) -> bool:
    code = ord(char)
    return 0x3400 <= code <= 0x4DBF or 0x4E00 <= code <= 0x9FFF or 0xF900 <= code <= 0xFAFF or 0x20000 <= code <= 0x2FFFF
def estimate_breeze_credits(texts: Sequence[str]) -> float:
    """Official billing: CJK=2 units, every other character=1, 10 units=1 credit."""
    return sum(2 if _is_cjk(char) else 1 for text in texts for char in str(text or "")) / 10.0
def _entry_errors(entry: Any) -> list[str]:
    if not isinstance(entry, dict): return ["条目必须是 JSON 对象"]
    errors = [f"缺少字段 {field}" for field in _REQUIRED_TEXT if not _text(entry.get(field))]
    if not SAFE_VOICE_ID_RE.fullmatch(_text(entry.get("voice_id"))): errors.append("voice_id 不合法")
    if _text(entry.get("gender")).upper() not in _GENDERS: errors.append("gender 必须是 M/F/U")
    if _text(entry.get("age")).lower() not in _AGES: errors.append("age 不合法")
    if _text(entry.get("category")).lower() not in _CATEGORIES: errors.append("category 必须是 narrator/character")
    if _text(entry.get("origin_type")) not in _ORIGINS: errors.append("origin_type 必须是 cloud_breeze_seed")
    if not isinstance(entry.get("is_narrator"), bool): errors.append("is_narrator 必须是布尔值")
    for field in _REQUIRED_LISTS:
        if not _as_list(entry.get(field)): errors.append(f"{field} 必须是非空字符串列表")
    if _text(entry.get("pack_name")) and _as_list(entry.get("pack_ids")) and _text(entry.get("pack_name")) not in _as_list(entry.get("pack_ids")):
        errors.append("pack_name 必须出现在 pack_ids 中")
    return errors
def load_curated_entries(path: Path) -> list[dict]:
    """Load and validate the curated cloud preset matrix."""
    try: payload = json.loads(Path(path).read_text(encoding="utf-8"))
    except OSError as exc: raise PresetError(f"无法读取预设文件 {path}: {exc}") from exc
    except ValueError as exc: raise PresetError(f"预设文件不是合法 JSON {path}: {exc}") from exc
    if isinstance(payload, dict): payload = payload.get("voices") or payload.get("entries")
    if not isinstance(payload, list): raise PresetError("预设文件必须是对象数组，或包含 voices 数组的对象")
    entries, problems, seen = [], [], set()
    for index, entry in enumerate(payload, 1):
        voice_id = _text(entry.get("voice_id")) if isinstance(entry, dict) else ""
        errors = _entry_errors(entry)
        if voice_id and voice_id in seen: errors.append(f"重复 voice_id: {voice_id}")
        if voice_id: seen.add(voice_id)
        problems.extend(f"第 {index} 条（{voice_id or '?'}）: {error}" for error in errors)
        if not errors: entries.append(dict(entry))
    if problems: raise PresetError("预设校验失败：\n  - " + "\n  - ".join(problems))
    return entries
def select_entries(entries: Sequence[dict], only: str = "", limit: int = 0) -> list[dict]:
    """Apply ``--only`` and ``--limit`` while preserving preset order."""
    selectors = [item.strip() for item in (only or "").split(",") if item.strip()]
    selected = list(entries)
    if selectors:
        by_id = {_text(entry.get("voice_id")): entry for entry in entries}
        unknown = [selector for selector in selectors if selector not in by_id]
        if unknown: raise PresetError(f"未知的 --only voice_id: {', '.join(unknown)}")
        selected = [by_id[selector] for selector in selectors]
    return selected[: max(0, int(limit))] if limit and int(limit) > 0 else selected
def resolve_api_key(args: argparse.Namespace) -> str:
    """Resolve the cloud key from flags, key file, or environment; never log it."""
    if _text(args.api_key): return _text(args.api_key)
    if args.key_file:
        try: value = Path(args.key_file).expanduser().read_text(encoding="utf-8").strip()
        except OSError as exc: raise HarvestError(f"无法读取 --key-file: {exc}") from exc
        if value: return value
    return _text(os.environ.get("BREEZE_CLOUD_API_KEY", ""))
def resolve_voices_dir(args: argparse.Namespace) -> Path:
    if args.voices_dir: return Path(args.voices_dir).expanduser()
    try:
        from app.config import load_config  # noqa: PLC0415
        config = load_config()
        if hasattr(config, "resolved_voices_dir"): return Path(config.resolved_voices_dir()).expanduser()
    except Exception:  # noqa: BLE001 - fall back to the documented default
        pass
    return DEFAULT_VOICES_DIR
def _configured_ffmpeg_bin() -> str:
    try:
        from app.config import load_config  # noqa: PLC0415
        return _text(getattr(load_config(), "ffmpeg_bin", ""))
    except Exception:  # noqa: BLE001 - FFmpeg may also be on PATH
        return ""
def _audio_post() -> Any:
    from app.pipeline import audio_post  # noqa: PLC0415 - lazy FFmpeg helpers
    return audio_post
class RequestPacer:
    """Serialize cloud requests with a random 0.5-1.2 s interval."""
    def __init__(self, min_interval: float = 0.5, max_interval: float = 1.2) -> None:
        self.min_interval, self.max_interval, self._last = max(0.0, float(min_interval)), max(float(min_interval), float(max_interval)), 0.0
    async def wait(self) -> None:
        target = self._last + random.uniform(self.min_interval, self.max_interval)
        if target > time.monotonic(): await asyncio.sleep(target - time.monotonic())
        self._last = time.monotonic()
async def fetch_cloud_audio(entry: dict, *, api_key: str, cloud_url: str, trust_env: bool, pacer: RequestPacer, retries: int = 3, timeout: float = 120.0) -> bytes:
    """POST one cloud TTS request with rate limiting and exponential backoff."""
    import httpx  # noqa: PLC0415
    url = f"{cloud_url.rstrip('/')}/v1/text-to-speech/{_text(entry.get('cloud_voice_id'))}"
    headers, body = {"xi-api-key": api_key}, {"text": _text(entry.get("sample_text"))}
    params = {"output_format": "mp3"}
    last_error: Exception | None = None
    async with httpx.AsyncClient(trust_env=trust_env, timeout=timeout, follow_redirects=True) as client:
        for attempt in range(1, max(1, int(retries)) + 1):
            await pacer.wait()
            try:
                response = await client.post(url, params=params, headers=headers, json=body)
                response.raise_for_status()
                if not response.content: raise HarvestError("云端 TTS 返回空音频")
                return response.content
            except Exception as exc:  # noqa: BLE001 - retried with exponential backoff
                last_error = exc
                if attempt >= retries: break
                print(f"  云端请求第 {attempt}/{retries} 次失败：{_redact(str(exc), api_key)}；退避重试", file=sys.stderr)
                await asyncio.sleep(0.8 * 2 ** (attempt - 1))
    raise HarvestError(f"云端 TTS 请求失败：{_redact(str(last_error), api_key)}") from last_error
def _to_pcm(raw: bytes, audio_post: Any, ffmpeg_bin: str) -> bytes:
    """Decode WAV/MP3/Ogg payloads while leaving raw s16 PCM untouched."""
    if raw[:4] == b"RIFF":
        pcm, rate = audio_post.strip_wav_header_if_needed(raw, SAMPLE_RATE)
        return pcm if rate == SAMPLE_RATE else audio_post.decode_audio_to_pcm(raw, SAMPLE_RATE, ffmpeg_bin)
    if raw[:4] == b"OggS" or raw[:3] == b"ID3" or raw[:1] == b"\xff": return audio_post.decode_audio_to_pcm(raw, SAMPLE_RATE, ffmpeg_bin)
    return raw
async def synthesize_local_clone(voice_id: str, *, server_url: str, ffmpeg_bin: str, timeout: float = 180.0) -> bytes:
    """Re-speak the acceptance sentence with the freshly registered local clone."""
    import httpx  # noqa: PLC0415
    body = {"input": ACCEPTANCE_TEXT, "voice": voice_id, "cfg_scale": 1.0, "response_format": "pcm"}
    async with httpx.AsyncClient(base_url=server_url.rstrip("/"), trust_env=False, timeout=timeout) as client:
        response = await client.post("/v1/audio/speech", json=body)
        response.raise_for_status()
        raw = response.content
    if not raw: raise HarvestError("本地克隆试念返回空音频")
    return _to_pcm(raw, _audio_post(), ffmpeg_bin)
def is_complete(output_dir: Path, voice_id: str, meta: dict[str, dict[str, Any]]) -> bool:
    return all((output_dir / subdir / f"{voice_id}.{suffix}").is_file() and (output_dir / subdir / f"{voice_id}.{suffix}").stat().st_size > 0 for subdir, suffix in (("breeze", "breeze"), ("samples", "opus")))
def _read_meta(output_dir: Path) -> dict[str, dict[str, Any]]:
    payload = _read_json(output_dir / "meta.json")
    voices = payload.get("voices") if isinstance(payload.get("voices"), list) else []
    return {_text(item.get("voice_id")): item for item in voices if isinstance(item, dict) and _text(item.get("voice_id"))}
def write_meta(output_dir: Path, ordered_ids: Sequence[str], meta: dict[str, dict[str, Any]]) -> None:
    _atomic_write_json(output_dir / "meta.json", {"schema_version": 1, "generator": "scripts/harvest_breeze_cloud_voices.py", "origin_type": "cloud_breeze_seed", "updated_at": _utc_now(), "voices": [meta[v] for v in ordered_ids if v in meta]})
def write_qc_report(output_dir: Path, ordered_ids: Sequence[str], meta: dict[str, dict[str, Any]]) -> None:
    voices, fingerprints, genders = [], {}, {}
    keys = ("voice_id", "status", "f0_hz", "cps", "duration_ms", "rms_dbfs", "clipping_ratio", "cer", "transcript", "warnings", "errors", "fingerprint")
    for voice_id in ordered_ids:
        item = meta.get(voice_id)
        if not item: continue
        voices.append({key: item.get(key) for key in keys})
        fingerprints[voice_id], genders[voice_id] = item.get("fingerprint") or [], item.get("gender", "U")
    _atomic_write_json(output_dir / "qc_report.json", {"schema_version": 1, "generator": "scripts/harvest_breeze_cloud_voices.py", "updated_at": _utc_now(), "voices": voices, "duplicate_pairs": voice_qc.find_duplicate_pairs(fingerprints, genders)})
def build_meta_entry(entry: dict, *, breeze_bytes: bytes, sample_bytes: bytes, qc: dict, cloud_qc: dict, verify_wav: bool) -> dict:
    voice_id = _text(entry.get("voice_id"))
    item = {field: entry.get(field) for field in _META_FIELDS}
    item.update({
        "breeze_file": f"breeze/{voice_id}.breeze", "sample_file": f"samples/{voice_id}.opus", "verify_wav": f"verify_wavs/{voice_id}.wav" if verify_wav else None,
        "breeze_sha256": _sha256(breeze_bytes), "breeze_size_bytes": len(breeze_bytes), "sample_sha256": _sha256(sample_bytes), "sample_size_bytes": len(sample_bytes),
        "status": qc["status"], "f0_hz": qc["f0_hz"], "cps": qc["cps"], "duration_ms": qc["duration_ms"], "rms_dbfs": qc["rms_dbfs"], "clipping_ratio": qc["clipping_ratio"],
        "cer": qc["cer"], "transcript": qc["transcript"], "warnings": qc["warnings"], "errors": qc["errors"], "fingerprint": qc["fingerprint"],
        "cloud_qc": {key: cloud_qc.get(key) for key in ("status", "f0_hz", "cps", "duration_ms", "rms_dbfs", "clipping_ratio")}, "created_at": _utc_now(),
    })
    return item
async def harvest_one(entry: dict, *, args: argparse.Namespace, output_dir: Path, voices_dir: Path, api_key: str, ffmpeg_bin: str, pacer: RequestPacer) -> dict:
    """Fetch one cloud take, register it, verify the local clone and export artifacts."""
    voice_id = _text(entry.get("voice_id")); gender, age = _text(entry.get("gender")).upper(), _text(entry.get("age")).lower()
    audio_post = _audio_post()
    cloud_bytes = await fetch_cloud_audio(entry, api_key=api_key, cloud_url=args.cloud_url, trust_env=bool(args.trust_env), pacer=pacer)
    pcm = audio_post.preprocess_pcm_in_memory(_to_pcm(cloud_bytes, audio_post, ffmpeg_bin), SAMPLE_RATE)
    if not pcm: raise HarvestError("云端采样清洗后为空")
    cloud_qc = voice_qc.evaluate_voice_pcm(pcm, _text(entry.get("sample_text")), gender=gender, age=age, run_asr=bool(args.asr_check), asr_model=args.asr_model)
    print(f"  [{voice_id}] 云端采样完成（{cloud_qc['status']}），注册本地 breeze-server...", flush=True)
    payload = await register_voice_with_breeze_server(entry, audio_post.pcm_to_wav_bytes(pcm, SAMPLE_RATE), server_url=args.server_url, voice_id=voice_id)
    breeze_path = await collect_breeze_file(payload, voice_id, voices_dir=voices_dir)
    breeze_bytes = breeze_path.read_bytes()
    if not breeze_bytes: raise HarvestError(f"breeze-server 产出为空：{breeze_path}")
    verify_wav = bool(args.verify_local_clone)
    if verify_wav:
        local_pcm = audio_post.preprocess_pcm_in_memory(await synthesize_local_clone(voice_id, server_url=args.server_url, ffmpeg_bin=ffmpeg_bin), SAMPLE_RATE)
        if not local_pcm: raise HarvestError("本地克隆 PCM 为空")
        qc = voice_qc.evaluate_voice_pcm(local_pcm, ACCEPTANCE_TEXT, gender=gender, age=age, run_asr=bool(args.asr_check), asr_model=args.asr_model)
        opus_bytes = audio_post.postprocess_pcm_to_opus(local_pcm, sample_rate=SAMPLE_RATE, bitrate="48k", ffmpeg_bin=ffmpeg_bin)
        _atomic_write_bytes(output_dir / "verify_wavs" / f"{voice_id}.wav", audio_post.pcm_to_wav_bytes(local_pcm, SAMPLE_RATE))
    else:
        qc = cloud_qc
        opus_bytes = audio_post.postprocess_pcm_to_opus(pcm, sample_rate=SAMPLE_RATE, bitrate="48k", ffmpeg_bin=ffmpeg_bin)
    _atomic_write_bytes(output_dir / "breeze" / f"{voice_id}.breeze", breeze_bytes)
    _atomic_write_bytes(output_dir / "samples" / f"{voice_id}.opus", opus_bytes)
    return build_meta_entry(entry, breeze_bytes=breeze_bytes, sample_bytes=opus_bytes, qc=qc, cloud_qc=cloud_qc, verify_wav=verify_wav)
def install_local(item: dict, *, output_dir: Path, voices_dir: Path) -> None:
    """Atomically install a passing voice into the local catalog."""
    from app.store.voice_store import VoiceStore  # noqa: PLC0415
    voice_id = _text(item.get("voice_id"))
    store = VoiceStore(voices_dir, voices_dir.parent / "seed_wavs")
    _atomic_write_bytes(voices_dir / f"{voice_id}.breeze", (output_dir / "breeze" / f"{voice_id}.breeze").read_bytes())
    store.write_sample_opus(voice_id, (output_dir / "samples" / f"{voice_id}.opus").read_bytes())
    store.save_voice_metadata(
        voice_id, _text(item.get("name")), _text(item.get("description")), voice_type="personal",
        tags=[*_as_list(item.get("timbre_tags")), *_as_list(item.get("persona_tags"))],
        is_narrator=bool(item.get("is_narrator")), gender=_text(item.get("gender")).upper(), age=_text(item.get("age")),
        category=_text(item.get("category")), language=_text(item.get("language")), sample_text=_text(item.get("sample_text")),
        pack_name=_text(item.get("pack_name")), pack_ids=_as_list(item.get("pack_ids")),
        timbre_tags=_as_list(item.get("timbre_tags")), persona_tags=_as_list(item.get("persona_tags")), genres=_as_list(item.get("genres")),
        base_cps=item.get("cps"), source="registry", origin_type="cloud_breeze_seed", cloud_voice_id=_text(item.get("cloud_voice_id")),
        status=item.get("status"), f0_hz=item.get("f0_hz"), breeze_sha256=item.get("breeze_sha256"),
    )
def run_dry(entries: Sequence[dict], output_dir: Path) -> int:
    """Print the billing/distribution preview without network or local writes."""
    print(f"=== Breeze Blue 云端采血 dry-run（共 {len(entries)} 条）===")
    genders, ages = Counter(_text(entry.get("gender")).upper() for entry in entries), Counter(_text(entry.get("age")).lower() for entry in entries)
    print("性别分布：" + "，".join(f"{key}={value}" for key, value in sorted(genders.items())))
    print("年龄分布：" + "，".join(f"{key}={value}" for key, value in sorted(ages.items())))
    print(f"精确预估积分：{estimate_breeze_credits([_text(entry.get('sample_text')) for entry in entries]):.1f} credits（CJK=2 units、其余=1 unit、10 units=1 credit）")
    print(f"输出目录：{output_dir}；dry-run 未发起云端 TTS、未注册本地 breeze-server。")
    return 0
async def run_harvest(entries: Sequence[dict], *, args: argparse.Namespace, output_dir: Path, voices_dir: Path, api_key: str, ffmpeg_bin: str) -> int:
    for subdir in ("breeze", "samples", "verify_wavs"): (output_dir / subdir).mkdir(parents=True, exist_ok=True)
    ordered_ids = [_text(entry.get("voice_id")) for entry in entries]
    meta = _read_meta(output_dir)
    pending = [entry for entry in entries if args.force or not is_complete(output_dir, _text(entry.get("voice_id")), meta)]
    pending_ids = {_text(entry.get("voice_id")) for entry in pending}
    for voice_id in ordered_ids:
        if voice_id not in pending_ids: print(f"跳过已产出：{voice_id}")
    if not pending:
        write_meta(output_dir, ordered_ids, meta); write_qc_report(output_dir, ordered_ids, meta)
        print("没有待采血条目，meta.json / qc_report.json 已同步。")
        return 0
    pacer, failures = RequestPacer(), {}
    print(f"开始采血 {len(pending)} 条（云端限流 0.5-1.2s，最多 3 次退避重试）...")
    for entry in pending:
        voice_id = _text(entry.get("voice_id"))
        try:
            item = await harvest_one(entry, args=args, output_dir=output_dir, voices_dir=voices_dir, api_key=api_key, ffmpeg_bin=ffmpeg_bin, pacer=pacer)
        except Exception as exc:  # noqa: BLE001 - one voice must not stop the batch
            failures[voice_id] = _redact(str(exc), api_key) or exc.__class__.__name__
            print(f"  失败：{voice_id}：{failures[voice_id]}", file=sys.stderr)
            continue
        meta[voice_id] = item
        write_meta(output_dir, ordered_ids, meta); write_qc_report(output_dir, ordered_ids, meta)
        if args.install_local and item["status"] != "fail":
            try: install_local(item, output_dir=output_dir, voices_dir=voices_dir)
            except Exception as exc: print(f"  安装失败：{voice_id}：{exc}", file=sys.stderr)
        print(f"  完成：{voice_id} status={item['status']} f0={item['f0_hz']}Hz cps={item['cps']}", flush=True)
    write_meta(output_dir, ordered_ids, meta); write_qc_report(output_dir, ordered_ids, meta)
    print(f"\n完成：成功 {len(pending) - len(failures)} 条，失败 {len(failures)} 条，跳过 {len(entries) - len(pending)} 条。")
    return 1 if failures else 0
def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="Harvest Breeze Blue cloud voices into local .breeze voices.")
    parser.add_argument("--presets", default=str(DEFAULT_PRESETS)); parser.add_argument("--output-dir", default=str(DEFAULT_OUTPUT_DIR))
    parser.add_argument("--cloud-url", default=DEFAULT_CLOUD_URL); parser.add_argument("--api-key", default="")
    parser.add_argument("--key-file", default=""); parser.add_argument("--trust-env", action="store_true")
    parser.add_argument("--server-url", default=DEFAULT_SERVER_URL); parser.add_argument("--voices-dir", default="")
    parser.add_argument("--only", default=""); parser.add_argument("--limit", type=int, default=0)
    parser.add_argument("--dry-run", action="store_true"); parser.add_argument("--force", action="store_true")
    parser.add_argument("--asr-check", action="store_true"); parser.add_argument("--asr-model", default="tiny")
    parser.add_argument("--verify-local-clone", dest="verify_local_clone", action="store_true", default=True)
    parser.add_argument("--no-verify-local-clone", dest="verify_local_clone", action="store_false")
    parser.add_argument("--install-local", action="store_true")
    return parser
def main(argv: Sequence[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    try:
        entries = load_curated_entries(Path(args.presets)); selected = select_entries(entries, args.only, args.limit)
    except PresetError as exc:
        print(f"错误：{exc}", file=sys.stderr); return 1
    output_dir = Path(args.output_dir).expanduser()
    if args.dry_run: return run_dry(selected, output_dir)
    if not selected:
        print("没有可采血条目。", file=sys.stderr); return 1
    try: api_key = resolve_api_key(args)
    except HarvestError as exc:
        print(f"错误：{exc}", file=sys.stderr); return 1
    if not api_key:
        print("错误：未提供 BREEZE_CLOUD_API_KEY / --api-key / --key-file。", file=sys.stderr); return 1
    try:
        return asyncio.run(run_harvest(selected, args=args, output_dir=output_dir, voices_dir=resolve_voices_dir(args), api_key=api_key, ffmpeg_bin=_configured_ffmpeg_bin()))
    except KeyboardInterrupt:
        print("已中断，已产出的条目可直接断点续跑。", file=sys.stderr); return 130
if __name__ == "__main__":
    sys.exit(main())
