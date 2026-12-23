"""Pydantic v2 request/response schemas for the Studio API."""

from __future__ import annotations

from collections.abc import Mapping

from pydantic import (
    AliasChoices,
    BaseModel,
    ConfigDict,
    Field,
    field_validator,
    model_validator,
)


# ---------------------------------------------------------------------------
# Stage 1 -- voices / realtime synthesis
# ---------------------------------------------------------------------------
class VoiceProfile(BaseModel):
    model_config = ConfigDict(extra="allow")

    voice_id: str = Field(validation_alias=AliasChoices("voice_id", "id"))
    name: str
    description: str = ""
    voice_type: str = "personal"
    preview_url: str | None = None
    gender: str = "U"
    age: str = Field(
        default="", validation_alias=AliasChoices("age", "ageGroup", "age_group")
    )
    tags: list[str] = Field(default_factory=list)
    is_narrator: bool = False
    language: str = "zh"
    category: str = "character"
    source: str = "custom"
    favorite: bool = False
    default_cfg: float | None = None
    sample_text: str = ""
    has_sample: bool = False
    timbre_tags: list[str] = Field(default_factory=list)
    persona_tags: list[str] = Field(default_factory=list)
    genres: list[str] = Field(default_factory=list)
    base_cps: float | None = None
    pack_name: str = ""

    # -- Voice Registry -------------------------------------------------
    archived: bool = False
    registry_version: str = ""
    registry_source: str = ""
    breeze_sha256: str = ""
    origin_type: str = "custom"

    @field_validator("timbre_tags", "persona_tags", "genres", mode="before")
    @classmethod
    def _default_tag_lists(cls, value: object) -> object:
        return [] if value is None else value

    @field_validator("pack_name", mode="before")
    @classmethod
    def _default_pack_name(cls, value: object) -> object:
        return "" if value is None else value


class VoicesResponse(BaseModel):
    voices: list[VoiceProfile] = Field(default_factory=list)


class VoiceSettings(BaseModel):
    speed: float = 1.0
    guidance_scale: float | None = None


class TtsStreamRequest(BaseModel):
    text: str
    model_id: str = "breeze-tts-2"
    language_code: str = "zh"
    instructions: str = ""
    voice_settings: VoiceSettings | None = None
    seed: int | None = None


class VoiceDesignRequest(BaseModel):
    voice_description: str
    text: str = ""
    guidance_scale: float = 3.5
    seed: int | None = None


class VoiceSaveRequest(BaseModel):
    name: str
    description: str = ""


class VoiceBakeRequest(BaseModel):
    voice_id: str = ""
    name: str
    description: str
    sample_text: str = Field(
        validation_alias=AliasChoices("sample_text", "sampleText")
    )
    gender: str = "U"
    age: str = Field(
        default="adult", validation_alias=AliasChoices("age", "ageGroup")
    )
    cfg_scale: float = 3.5
    seed: int = 42
    save: bool = False
    tags: list[str] = Field(default_factory=list)
    is_narrator: bool = False
    language: str = "zh"
    category: str = "character"
    source: str = "preset"


# ---------------------------------------------------------------------------
# Stage 2 -- persistent cast, chapter jobs and offline packs
# ---------------------------------------------------------------------------
class CastEntry(BaseModel):
    """A persistent character entry shared with the Android client.

    Field spellings intentionally mirror the Stage 2 contract consumed by
    :mod:`app.pipeline.director` (``ageGroup``, ``lockedByUser`` ...).
    """

    model_config = ConfigDict(extra="allow")

    name: str
    gender: str = "U"
    ageGroup: str = "adult"
    persona: str = ""
    voice_id: str = Field(
        default="", validation_alias=AliasChoices("voice_id", "voiceId")
    )
    voiceName: str = ""
    lockedByUser: bool = False
    lineCount: int = 0
    lastSeenChapterIndex: int = -1
    aliases: list[str] = Field(default_factory=list)
    genderConfidence: str = "low"
    genderVotes: dict[str, int] = Field(
        default_factory=lambda: {"M": 0, "F": 0}
    )
    personaTags: list[str] = Field(default_factory=list)
    timbreTags: list[str] = Field(default_factory=list)
    castStabilized: bool = False

    @field_validator("genderConfidence", mode="before")
    @classmethod
    def _default_gender_confidence(cls, value: object) -> object:
        return "low" if value is None else value

    @field_validator("genderVotes", mode="before")
    @classmethod
    def _default_gender_votes(cls, value: object) -> object:
        return {"M": 0, "F": 0} if value is None else value

    @field_validator("personaTags", mode="before")
    @classmethod
    def _default_persona_tags(cls, value: object) -> object:
        return [] if value is None else value

    @field_validator("timbreTags", mode="before")
    @classmethod
    def _default_timbre_tags(cls, value: object) -> object:
        return [] if value is None else value

    @field_validator("castStabilized", mode="before")
    @classmethod
    def _default_cast_stabilized(cls, value: object) -> object:
        return False if value is None else value


class NarratorBinding(BaseModel):
    """Per-book persisted narrator voice binding and lock state."""

    model_config = ConfigDict(extra="allow")

    voice_id: str = Field(
        default="", validation_alias=AliasChoices("voice_id", "voiceId")
    )
    voiceName: str = ""
    lockedByUser: bool = False


class ChapterSubmission(BaseModel):
    model_config = ConfigDict(extra="allow")

    chapterUrl: str = ""
    chapterIndex: int = 0
    chapterTitle: str = Field(
        default="",
        validation_alias=AliasChoices("chapterTitle", "title"),
    )
    paragraphs: list[str] = Field(default_factory=list)
    contentDigest: str = ""
    includesTitle: bool | None = None


class StudioJobSubmitRequest(BaseModel):
    model_config = ConfigDict(extra="allow")

    bookUrl: str
    bookTitle: str = ""
    bookHash: str = ""
    jobId: str = ""
    chapters: list[ChapterSubmission] = Field(default_factory=list)
    stylePreset: str = "default"
    dramaMode: str = "ai_director"
    narratorVoiceId: str = ""
    narratorVoiceName: str = ""
    pronunciationMap: dict[str, str] = Field(default_factory=dict)
    defaultVoices: dict[str, str] = Field(default_factory=dict)
    cast: list[CastEntry] = Field(default_factory=list)


class ManifestSegment(BaseModel):
    """One TTS segment as recorded in ``manifest.json`` / ``plan.json``."""

    model_config = ConfigDict(extra="allow")

    segmentId: str
    paragraphIndex: int = 0
    segmentIndex: int = 0
    isLastInParagraph: bool = False
    charOffsetInParagraph: int = 0
    charLength: int = 0
    text: str = ""
    ttsText: str = ""
    isDialogue: bool = False
    speaker: str = "旁白"
    voiceId: str = ""
    voiceName: str = ""
    emotion: str = ""
    emotionLevel: str = Field(
        default="",
        validation_alias=AliasChoices("emotionLevel", "emotion_level"),
    )
    vocalTag: str = ""
    seed: int = 42
    audioFile: str = ""
    durationMs: int = 0
    pauseAfterMs: int = 0
    qualityFlag: str = "ok"
    qualityNote: str = ""
    cfgScale: float | None = None

    @model_validator(mode="before")
    @classmethod
    def _normalize_emotion_level(cls, data: object) -> object:
        """Accept ``emotion_level`` and clamp the value to the known levels."""
        if not isinstance(data, Mapping):
            return data
        values = dict(data)
        legacy = values.pop("emotion_level", None)
        if values.get("emotionLevel") is None and legacy is not None:
            values["emotionLevel"] = legacy
        text = str(values.get("emotionLevel") or "").strip().lower()
        values["emotionLevel"] = (
            text if text in {"none", "mild", "strong"} else ""
        )
        return values


class ChapterManifest(BaseModel):
    model_config = ConfigDict(extra="allow")

    schemaVersion: int = 2
    packVersion: int = 1
    bookUrl: str = ""
    bookHash: str = ""
    chapterUrl: str = ""
    chapterIndex: int = 0
    chapterTitle: str = ""
    contentDigest: str = ""
    includesTitle: bool = False
    offsetEncoding: str = "utf16"
    audioCodec: str = "opus"
    sampleRate: int = 48000
    ttsProvider: str = ""
    directorMode: str = ""
    warnCount: int = 0
    segments: list[ManifestSegment] = Field(default_factory=list)


class ChapterStatusItem(BaseModel):
    contentDigest: str
    chapterIndex: int = 0
    chapterUrl: str = ""
    chapterTitle: str = ""
    status: str = "pending"
    progress: float = 0.0
    totalSegments: int = 0
    completedSegments: int = 0
    packVersion: int = 0
    warnCount: int = 0
    errorMessage: str = ""
    updatedAt: float = 0.0


class BookChaptersStatusResponse(BaseModel):
    bookHash: str
    bookUrl: str = ""
    total: int = 0
    ready: int = 0
    chapters: list[ChapterStatusItem] = Field(default_factory=list)


class JobSubmitResponse(BaseModel):
    jobId: str
    bookHash: str
    bookUrl: str = ""
    enqueued: int = 0
    total: int = 0
    status: str = "queued"


# ---------------------------------------------------------------------------
# Stage 3 -- cast editing, segment regeneration and book dashboard
# ---------------------------------------------------------------------------
class SegmentRegenRequest(BaseModel):
    speaker: str | None = None
    voiceId: str | None = Field(
        default=None, validation_alias=AliasChoices("voiceId", "voice_id")
    )
    emotion: str | None = None
    vocalTag: str | None = Field(
        default=None, validation_alias=AliasChoices("vocalTag", "vocal_tag")
    )
    ttsText: str | None = Field(
        default=None, validation_alias=AliasChoices("ttsText", "tts_text")
    )
    seed: int | None = None
    cfgScale: float | None = Field(
        default=None, validation_alias=AliasChoices("cfgScale", "cfg_scale")
    )
    pauseAfterMs: int | None = Field(
        default=None,
        validation_alias=AliasChoices("pauseAfterMs", "pause_after_ms"),
    )


class SegmentTakeItem(BaseModel):
    """One archived audio take for a single segment."""

    model_config = ConfigDict(extra="allow")

    takeId: str
    audioFile: str = ""
    durationMs: int = 0
    qualityFlag: str = "ok"
    qualityNote: str = ""
    seed: int = 42
    cfgScale: float | None = None
    pauseAfterMs: int = 0
    createdAt: float = 0.0


class SegmentTakesResponse(BaseModel):
    """The ``takes.json`` payload exposed by the desktop API."""

    segmentId: str
    activeTakeId: str = ""
    takes: list[SegmentTakeItem] = Field(default_factory=list)


class SegmentRegenResponse(BaseModel):
    bookHash: str
    contentDigest: str
    packVersion: int
    warnCount: int = 0
    segment: ManifestSegment
    segmentAudioUrl: str


class BookCastPayload(BaseModel):
    bookHash: str = ""
    bookUrl: str = ""
    cast: list[CastEntry] = Field(default_factory=list)
    pronunciationMap: dict[str, str] = Field(default_factory=dict)
    narrator: NarratorBinding | None = None


class CastAliasMergeRequest(BaseModel):
    primaryName: str
    aliasName: str


class BookSummaryItem(BaseModel):
    bookHash: str
    bookUrl: str = ""
    bookTitle: str = ""
    total: int = 0
    ready: int = 0
    pending: int = 0
    failed: int = 0
    warnCount: int = 0
    updatedAt: float = 0.0


__all__ = [
    "BookCastPayload",
    "BookChaptersStatusResponse",
    "BookSummaryItem",
    "CastAliasMergeRequest",
    "CastEntry",
    "ChapterManifest",
    "ChapterStatusItem",
    "ChapterSubmission",
    "JobSubmitResponse",
    "ManifestSegment",
    "NarratorBinding",
    "SegmentRegenRequest",
    "SegmentRegenResponse",
    "SegmentTakeItem",
    "SegmentTakesResponse",
    "StudioJobSubmitRequest",
    "TtsStreamRequest",
    "VoiceBakeRequest",
    "VoiceDesignRequest",
    "VoiceProfile",
    "VoiceSaveRequest",
    "VoiceSettings",
    "VoicesResponse",
]
