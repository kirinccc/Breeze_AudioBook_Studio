<script setup lang="ts">
import {
  ArrowLeftRight,
  AudioLines,
  ChevronDown,
  Clock3,
  History,
  Layers,
  LoaderCircle,
  Lock,
  Pause,
  Play,
  RotateCcw,
  Search,
  SlidersHorizontal,
  SquareCheck,
  TriangleAlert,
  Users,
  X,
} from "lucide-vue-next";
import {
  computed,
  nextTick,
  onActivated,
  onBeforeUnmount,
  onDeactivated,
  onMounted,
  reactive,
  ref,
  watch,
} from "vue";

import {
  ApiError,
  api,
  type BatchRegenRequest,
  type BookCastPayload,
  type BookSummary,
  type ChapterManifest,
  type ChapterStatus,
  type ManifestSegment,
  type SegmentRegenRequest,
  type SegmentRegenResponse,
  type SegmentTakeItem,
  type UpdateSegmentTimingResponse,
  type VoiceProfile,
} from "../api/client";
import AudioBar, { type AudioPlayMode } from "../components/AudioBar.vue";
import CastVoiceDrawer from "../components/studio/CastVoiceDrawer.vue";
import ResizeHandle from "../components/studio/ResizeHandle.vue";
import SpeakerBadge from "../components/studio/SpeakerBadge.vue";
import StudioSelect from "../components/studio/StudioSelect.vue";
import StudioSlider from "../components/studio/StudioSlider.vue";
import VoicePicker from "../components/studio/VoicePicker.vue";
import {
  appStore,
  pushToast,
  refreshBooks,
  refreshTasks,
  refreshVoices,
  resolveVoiceDisplayName,
} from "../stores/appStore";
import * as audioHub from "../utils/audioHub";
import { hasActiveOverlay } from "../composables/useOverlayStack";
import { useResizablePane } from "../composables/useResizablePane";

const inspectorPane = useResizablePane({
  storageKey: "proofing.inspector",
  defaultSize: 360,
  minSize: 280,
  maxSize: () => Math.min(680, window.innerWidth * 0.55),
  axis: "x",
  edge: "left",
});

const PLAY_MODE_STORAGE_KEY = "inkpaper.proofing.playMode";
const TAKE_PREVIEW_OWNER = "proofing-take-preview";
const EMOTION_PRESETS: readonly string[] = [
  "平静",
  "轻快",
  "低沉",
  "愤怒",
  "悲伤",
  "惊讶",
  "耳语",
  "紧张",
];
const VOCAL_TAGS: readonly string[] = ["[笑]", "[叹气]", "[咳嗽]", "[清嗓子]"];
const VOCAL_TAG_SPLIT_RE = /(\[笑\]|\[叹气\]|\[咳嗽\]|\[清嗓子\])/g;

function loadInitialPlayMode(): AudioPlayMode {
  try {
    const raw = window.localStorage.getItem(PLAY_MODE_STORAGE_KEY);
    if (raw === "single" || raw === "continuous") {
      return raw;
    }
  } catch {
    // ignore storage errors
  }
  return "continuous";
}

interface SegmentRow {
  segment: ManifestSegment;
  index: number;
}

interface QualityBadge {
  label: string;
  title: string;
}

interface AudioBarHandle {
  togglePlay: () => void;
  playIndex: (index: number) => void;
  pause: () => void;
  prev: () => void;
  next: () => void;
  invalidateSegment: (segmentId: string) => void;
}

interface SelectOption {
  value: string;
  label: string;
  hint?: string;
}

interface CastDrawerState {
  open: boolean;
  characterName: string;
  segmentId?: string;
}

interface CastAppliedPayload {
  bookHash: string;
  contentDigest?: string;
  characterName: string;
  voiceId: string;
  scope: "chapter" | "book" | "segment";
  affectedSegments: string[];
  affectedDigests: string[];
}

interface ChapterCastItem {
  name: string;
  voiceName: string;
  count: number;
  locked: boolean;
}

const books = computed<BookSummary[]>(() => appStore.books);
const chapters = ref<ChapterStatus[]>([]);
const manifest = ref<ChapterManifest | null>(null);
const voices = computed<VoiceProfile[]>(() => appStore.voices);
const castPayload = ref<BookCastPayload | null>(null);

const bookHash = ref(appStore.selectedBookHash);
const contentDigest = ref(appStore.selectedContentDigest);

const roleFilter = ref("all");
const warnOnly = ref(false);
const keyword = ref("");
const batchMode = ref(false);
const batchVoiceId = ref("");
const batchEmotion = ref("");
const batchCfgEnabled = ref(false);
const batchCfgScale = ref(2.5);
const batchPauseEnabled = ref(false);
const batchPauseMs = ref(350);
const batchBusy = ref(false);
const selectedIds = ref<Set<string>>(new Set());

const currentIndex = ref(0);
const selectedIndex = ref<number | null>(null);
const playMode = ref<AudioPlayMode>(loadInitialPlayMode());
const playingSegmentId = ref<string | null>(null);
const regenerating = ref(false);
const savingTiming = ref(false);

const booksLoading = ref(true);
const chaptersLoading = ref(false);
const manifestLoading = ref(false);

const audioBarRef = ref<AudioBarHandle | null>(null);
const ttsTextarea = ref<HTMLTextAreaElement | null>(null);
const rowEls = new Map<number, HTMLElement>();

const draft = reactive({
  ttsText: "",
  speaker: "",
  voiceId: "",
  emotion: "",
  seed: 0,
  cfgAuto: true,
  cfgScale: 2.5,
  pauseAfterMs: 0,
});

const castDrawer = ref<CastDrawerState>({ open: false, characterName: "" });
const advancedOpen = ref(false);

const takes = ref<SegmentTakeItem[]>([]);
const activeTakeId = ref("");
const takesLoading = ref(false);
const takePlayingId = ref("");
const activatingTakeId = ref("");

const takeUrls = new Map<string, string>();
const takePending = new Map<string, Promise<string>>();

let chapterToken = 0;
let manifestToken = 0;
let takeToken = 0;
let takePlayToken = 0;
let disposed = false;
let activatedOnce = false;

const isActive = ref(true);
const draftBaseline = ref("");
const pendingDraftAction = ref<(() => void) | null>(null);

const segments = computed<ManifestSegment[]>(
  () => manifest.value?.segments ?? [],
);

const packVersion = computed(() => Number(manifest.value?.packVersion ?? 0));

const selectedSegment = computed<ManifestSegment | null>(() => {
  const index = selectedIndex.value;
  if (index === null) {
    return null;
  }
  return segments.value[index] ?? null;
});

const selectedSegmentId = computed(
  () => selectedSegment.value?.segmentId ?? "",
);

const selectedSegmentEffectiveVoice = computed(() => {
  const segment = selectedSegment.value;
  const speaker =
    (draft.speaker || segment?.speaker || "").trim() ||
    (segment?.isDialogue ? "" : "旁白");
  const roleBinding =
    speaker === "旁白" || !segment?.isDialogue
      ? castPayload.value?.narrator
      : castPayload.value?.cast.find((item) => item.name === speaker);
  const isOverride = Boolean(draft.voiceId);
  const voiceId = isOverride
    ? draft.voiceId
    : roleBinding?.voice_id || segment?.voiceId || "";
  const voiceName = resolveVoiceDisplayName(
    voiceId,
    roleBinding?.voiceName || segment?.voiceName,
  );
  return {
    voiceId,
    voiceName,
    isOverride,
    isLocked: Boolean(roleBinding?.lockedByUser),
  };
});

const hasDraftChanges = computed(
  () =>
    selectedSegment.value !== null &&
    JSON.stringify(draft) !== draftBaseline.value,
);

const isPlayingSelected = computed(() =>
  Boolean(
    selectedSegment.value &&
      playingSegmentId.value === selectedSegment.value.segmentId,
  ),
);

const bookOptions = computed<SelectOption[]>(() =>
  books.value.map((book) => ({
    value: book.bookHash,
    label: book.bookTitle || book.bookUrl || book.bookHash,
    hint: `${book.ready}/${book.total} 已生成`,
  })),
);

const chapterOptions = computed<SelectOption[]>(() =>
  chapters.value.map((chapter) => ({
    value: chapter.contentDigest,
    label: chapterLabel(chapter),
    hint: `${chapter.completedSegments}/${chapter.totalSegments} 句`,
  })),
);

const roleOptions = computed<SelectOption[]>(() => {
  const counts = new Map<string, number>();
  for (const segment of segments.value) {
    const name = speakerLabel(segment);
    counts.set(name, (counts.get(name) ?? 0) + 1);
  }
  const options: SelectOption[] = [{ value: "all", label: "全部角色" }];
  for (const [name, count] of counts) {
    options.push({ value: name, label: name, hint: `${count} 句` });
  }
  return options;
});

const chapterCastItems = computed<ChapterCastItem[]>(() => {
  const counts = new Map<string, { count: number; voiceId: string }>();
  for (const segment of segments.value) {
    const name = speakerLabel(segment);
    const voiceId = String(segment.voiceId ?? "");
    const item = counts.get(name);
    if (item) {
      item.count += 1;
      if (voiceId) {
        item.voiceId = voiceId;
      }
    } else {
      counts.set(name, { count: 1, voiceId });
    }
  }
  return [...counts.entries()]
    .map(([name, info]) => {
      const isNarrator = name === "旁白";
      const narrator = castPayload.value?.narrator;
      const entry = isNarrator
        ? undefined
        : castPayload.value?.cast.find((item) => item.name === name);
      const voiceId = isNarrator
        ? narrator?.voice_id || info.voiceId
        : entry?.voice_id || info.voiceId;
      const locked = Boolean(
        isNarrator ? narrator?.lockedByUser : entry?.lockedByUser,
      );
      const voiceName =
        resolveVoiceDisplayName(
          voiceId,
          isNarrator ? narrator?.voiceName : entry?.voiceName,
        ) || "未指定";
      return {
        name,
        count: info.count,
        voiceName,
        locked,
      };
    })
    .sort((left, right) => right.count - left.count);
});

const stats = computed(() => {
  const list = segments.value;
  let totalMs = 0;
  let warns = 0;
  const castNames = new Set<string>();
  for (const segment of list) {
    totalMs +=
      Math.max(0, Number(segment.durationMs) || 0) +
      Math.max(0, Number(segment.pauseAfterMs) || 0);
    if (hasWarning(segment)) {
      warns += 1;
    }
    if (!isNarrator(segment)) {
      castNames.add(speakerLabel(segment));
    }
  }
  return {
    total: list.length,
    totalMs,
    warns,
    cast: castNames.size,
  };
});

const visibleSegments = computed<SegmentRow[]>(() => {
  const keywordText = keyword.value.trim().toLocaleLowerCase();
  return segments.value
    .map((segment, index) => ({ segment, index }))
    .filter(({ segment }) => {
      if (roleFilter.value !== "all" && speakerLabel(segment) !== roleFilter.value) {
        return false;
      }
      if (warnOnly.value && !hasWarning(segment)) {
        return false;
      }
      if (keywordText) {
        const haystack = `${segment.text ?? ""}\n${segment.ttsText ?? ""}`
          .toLocaleLowerCase();
        if (!haystack.includes(keywordText)) {
          return false;
        }
      }
      return true;
    });
});

const currentChapter = computed<ChapterStatus | null>(
  () =>
    chapters.value.find(
      (chapter) => chapter.contentDigest === contentDigest.value,
    ) ?? null,
);

function failureText(error: unknown): string {
  if (error instanceof ApiError || error instanceof Error) {
    return error.message;
  }
  return String(error);
}

function isNotFound(error: unknown): boolean {
  return error instanceof ApiError && error.status === 404;
}

function hasWarning(segment: ManifestSegment): boolean {
  const flag = String(segment.qualityFlag ?? "");
  return Boolean(flag) && flag !== "ok";
}

function tokenize(text: string): Array<{ text: string; tag: boolean }> {
  const source = String(text ?? "");
  if (!source) {
    return [];
  }
  return source
    .split(VOCAL_TAG_SPLIT_RE)
    .filter((part) => part !== "")
    .map((part) => ({ text: part, tag: VOCAL_TAGS.includes(part) }));
}

function qualityBadges(segment: ManifestSegment): QualityBadge[] {
  const flag = String(segment.qualityFlag ?? "");
  if (!flag || flag === "ok") {
    return [];
  }
  if (flag === "warn_speed") {
    return [{ label: "语速", title: segment.qualityNote || "语速告警" }];
  }
  if (flag === "warn_asr") {
    return [{ label: "ASR", title: segment.qualityNote || "ASR 告警" }];
  }
  return [{ label: flag, title: segment.qualityNote || flag }];
}

function speakerLabel(segment: ManifestSegment): string {
  const name = String(segment.speaker ?? "").trim();
  if (name) {
    return name;
  }
  return segment.isDialogue ? "对白" : "旁白";
}

function isNarrator(segment: ManifestSegment): boolean {
  const name = String(segment.speaker ?? "").trim();
  return !segment.isDialogue || !name || name === "旁白";
}

function formatIndex(index: number): string {
  return String(index + 1).padStart(3, "0");
}

function formatDuration(durationMs: number): string {
  const value = Number(durationMs);
  return `${(Number.isFinite(value) && value > 0 ? value / 1000 : 0).toFixed(1)}s`;
}

function formatClock(totalMs: number): string {
  const total = Math.max(0, Math.round(Number(totalMs) / 1000));
  const hours = Math.floor(total / 3600);
  const minutes = Math.floor((total % 3600) / 60);
  const seconds = total % 60;
  if (hours > 0) {
    return `${hours}:${String(minutes).padStart(2, "0")}:${String(
      seconds,
    ).padStart(2, "0")}`;
  }
  return `${minutes}:${String(seconds).padStart(2, "0")}`;
}

function formatTakeTime(createdAt: number): string {
  const value = Number(createdAt);
  if (!Number.isFinite(value) || value <= 0) {
    return "—";
  }
  try {
    return new Date(value * 1000).toLocaleString("zh-CN", {
      month: "2-digit",
      day: "2-digit",
      hour: "2-digit",
      minute: "2-digit",
    });
  } catch {
    return "—";
  }
}

function chapterLabel(chapter: ChapterStatus): string {
  const prefix = `第 ${chapter.chapterIndex} 章`;
  const title = chapter.chapterTitle || chapter.chapterUrl || "未命名章节";
  return `${prefix} · ${title}`;
}

function clampPause(value: number): number {
  if (!Number.isFinite(value)) {
    return 0;
  }
  return Math.min(3000, Math.max(0, Math.round(value / 50) * 50));
}

function syncDraft(segment: ManifestSegment): void {
  draft.ttsText = segment.ttsText || segment.text || "";
  draft.speaker = String(segment.speaker ?? "");
  draft.voiceId = String(segment.voiceId ?? "");
  draft.emotion = String(segment.emotion ?? "");
  const seed = Number(segment.seed);
  draft.seed = Number.isFinite(seed) ? seed : 0;
  const cfg = Number(segment.cfgScale);
  draft.cfgAuto = segment.cfgScale === null || segment.cfgScale === undefined;
  draft.cfgScale = Number.isFinite(cfg) ? cfg : 2.5;
  draft.pauseAfterMs = clampPause(Number(segment.pauseAfterMs) || 0);
  draftBaseline.value = JSON.stringify(draft);
}

function discardDraft(): void {
  const segment = selectedSegment.value;
  if (segment) {
    syncDraft(segment);
  }
}

function cancelDraftChange(): void {
  pendingDraftAction.value = null;
}

function confirmDiscardAndSwitch(): void {
  const action = pendingDraftAction.value;
  pendingDraftAction.value = null;
  discardDraft();
  action?.();
}

function guardDraftSwitch(action: () => void): void {
  if (hasDraftChanges.value) {
    pendingDraftAction.value = action;
    return;
  }
  action();
}

async function loadVoices(force = false): Promise<void> {
  await refreshVoices(force);
}

async function loadCast(): Promise<void> {
  if (!bookHash.value) {
    castPayload.value = null;
    return;
  }
  try {
    castPayload.value = await api.studio.getBookCast(bookHash.value);
  } catch {
    castPayload.value = null;
  }
}

async function loadBooks(force = false): Promise<void> {
  booksLoading.value = true;
  try {
    await refreshBooks(force);
  } finally {
    booksLoading.value = false;
  }

  if (!books.value.length) {
    bookHash.value = "";
    contentDigest.value = "";
    chapters.value = [];
    manifest.value = null;
    castPayload.value = null;
    return;
  }

  const preferred =
    books.value.find((book) => book.bookHash === bookHash.value) ??
    books.value.find((book) => book.bookHash === appStore.selectedBookHash) ??
    books.value[0];
  bookHash.value = preferred.bookHash;
  appStore.selectedBookHash = bookHash.value;
  await loadChapters();
}

async function loadChapters(): Promise<void> {
  if (!bookHash.value) {
    chapters.value = [];
    manifest.value = null;
    return;
  }
  const token = ++chapterToken;
  chaptersLoading.value = true;
  try {
    const response = await api.studio.getBookChapters(bookHash.value);
    if (token !== chapterToken) {
      return;
    }
    chapters.value = response.chapters ?? [];
  } catch (error) {
    if (token !== chapterToken) {
      return;
    }
    chapters.value = [];
    pushToast(`读取章节失败：${failureText(error)}`, "err");
  } finally {
    if (token === chapterToken) {
      chaptersLoading.value = false;
    }
  }
  if (token !== chapterToken) {
    return;
  }

  const stored = chapters.value.find(
    (chapter) => chapter.contentDigest === appStore.selectedContentDigest,
  );
  const ready = chapters.value.find((chapter) => chapter.status === "ready");
  const target = stored ?? ready ?? chapters.value[0] ?? null;
  contentDigest.value = target?.contentDigest ?? "";
  appStore.selectedContentDigest = contentDigest.value;

  if (contentDigest.value) {
    await loadManifest();
  } else {
    manifest.value = null;
  }
}

async function loadManifest(): Promise<void> {
  selectedIds.value = new Set();
  revokeTakeUrls();
  closeCastDrawer();
  if (!bookHash.value || !contentDigest.value) {
    manifest.value = null;
    return;
  }
  const token = ++manifestToken;
  manifestLoading.value = true;
  selectedIndex.value = null;
  try {
    const data = await api.studio.getManifest(
      bookHash.value,
      contentDigest.value,
    );
    if (token !== manifestToken) {
      return;
    }
    manifest.value = data;
    currentIndex.value = 0;
  } catch (error) {
    if (token !== manifestToken) {
      return;
    }
    manifest.value = null;
    if (isNotFound(error)) {
      pushToast("该章节尚未生成可精修的音频包", "warn");
    } else {
      pushToast(`读取分句失败：${failureText(error)}`, "err");
    }
  } finally {
    if (token === manifestToken) {
      manifestLoading.value = false;
    }
  }
}

function onBookSelect(value: string): void {
  if (!value || value === bookHash.value) {
    return;
  }
  bookHash.value = value;
  appStore.selectedBookHash = value;
  appStore.selectedContentDigest = "";
  contentDigest.value = "";
  manifest.value = null;
  castPayload.value = null;
  revokeTakeUrls();
  closeCastDrawer();
  void (async () => {
    await loadChapters();
    await loadCast();
  })();
}

function onChapterSelect(value: string): void {
  if (!value) {
    return;
  }
  contentDigest.value = value;
  appStore.selectedContentDigest = value;
  revokeTakeUrls();
  closeCastDrawer();
  void loadManifest();
}

function selectRow(index: number): void {
  const apply = () => {
    selectedIndex.value = index;
    currentIndex.value = index;
  };
  if (index !== selectedIndex.value) {
    guardDraftSwitch(apply);
    return;
  }
  apply();
}

function playRow(index: number): void {
  const segment = segments.value[index];
  if (!segment) {
    return;
  }
  const apply = () => {
    selectedIndex.value = index;
    currentIndex.value = index;
    if (playingSegmentId.value === segment.segmentId) {
      audioBarRef.value?.pause();
      return;
    }
    audioBarRef.value?.playIndex(index);
  };
  if (index !== selectedIndex.value) {
    guardDraftSwitch(apply);
    return;
  }
  apply();
}

function setPlayMode(mode: AudioPlayMode): void {
  playMode.value = mode;
  try {
    window.localStorage.setItem(PLAY_MODE_STORAGE_KEY, mode);
  } catch {
    // ignore storage errors
  }
}

function togglePlaySelected(): void {
  const index = selectedIndex.value;
  if (index === null) {
    return;
  }
  if (isPlayingSelected.value) {
    audioBarRef.value?.pause();
    return;
  }
  currentIndex.value = index;
  audioBarRef.value?.playIndex(index);
}

function closeInspector(): void {
  guardDraftSwitch(() => {
    selectedIndex.value = null;
  });
}

function setRowRef(index: number, element: unknown): void {
  if (element instanceof HTMLElement) {
    rowEls.set(index, element);
  } else {
    rowEls.delete(index);
  }
}

function isRowActive(index: number): boolean {
  return index === currentIndex.value || index === selectedIndex.value;
}

function toggleBatchMode(): void {
  batchMode.value = !batchMode.value;
  if (!batchMode.value) {
    selectedIds.value = new Set();
  }
}

function toggleSelect(segmentId: string): void {
  const next = new Set(selectedIds.value);
  if (next.has(segmentId)) {
    next.delete(segmentId);
  } else {
    next.add(segmentId);
  }
  selectedIds.value = next;
}

function selectAllFiltered(): void {
  selectedIds.value = new Set(
    visibleSegments.value.map((row) => row.segment.segmentId),
  );
}

function selectAllWarnings(): void {
  selectedIds.value = new Set(
    segments.value
      .filter((segment) => hasWarning(segment))
      .map((segment) => segment.segmentId),
  );
}

function clearSelection(): void {
  selectedIds.value = new Set();
}

function randomSeed(): void {
  draft.seed = Math.floor(Math.random() * 2_147_483_647);
}

function insertTag(tag: string): void {
  const element = ttsTextarea.value;
  if (!element) {
    draft.ttsText += tag;
    return;
  }
  const start = element.selectionStart ?? draft.ttsText.length;
  const end = element.selectionEnd ?? start;
  draft.ttsText =
    draft.ttsText.slice(0, start) + tag + draft.ttsText.slice(end);
  void nextTick(() => {
    element.focus();
    const caret = start + tag.length;
    element.setSelectionRange(caret, caret);
  });
}

function applySegmentResponse(
  response: SegmentRegenResponse | UpdateSegmentTimingResponse,
  syncAll: boolean,
): number {
  const current = manifest.value;
  if (current) {
    current.packVersion = response.packVersion;
    current.warnCount = response.warnCount;
    const index = current.segments.findIndex(
      (item) => item.segmentId === response.segment.segmentId,
    );
    if (index >= 0) {
      Object.assign(current.segments[index], response.segment);
    }
    if (selectedSegment.value?.segmentId === response.segment.segmentId) {
      if (syncAll) {
        syncDraft(response.segment);
      } else {
        draft.pauseAfterMs = clampPause(
          Number(response.segment.pauseAfterMs) || 0,
        );
      }
    }
    return index;
  }
  return -1;
}

async function saveTiming(): Promise<void> {
  const segment = selectedSegment.value;
  if (!segment || !bookHash.value || !contentDigest.value || savingTiming.value) {
    return;
  }
  const pauseAfterMs = clampPause(draft.pauseAfterMs);
  savingTiming.value = true;
  try {
    const response = await api.desktop.updateSegmentTiming(
      bookHash.value,
      contentDigest.value,
      segment.segmentId,
      pauseAfterMs,
    );
    applySegmentResponse(response, false);
    draft.pauseAfterMs = pauseAfterMs;
    pushToast(`已保存停顿 ${pauseAfterMs} ms（未重算）`, "ok");
  } catch (error) {
    pushToast(`保存停顿失败：${failureText(error)}`, "err");
  } finally {
    savingTiming.value = false;
  }
}

async function batchRegenerate(): Promise<void> {
  if (
    !bookHash.value ||
    !contentDigest.value ||
    !selectedIds.value.size ||
    batchBusy.value
  ) {
    return;
  }
  const payload: BatchRegenRequest = {
    segmentIds: Array.from(selectedIds.value),
  };
  if (batchVoiceId.value) {
    payload.voiceId = batchVoiceId.value;
  }
  const emotion = batchEmotion.value.trim();
  if (emotion) {
    payload.emotion = emotion;
  }
  if (batchCfgEnabled.value) {
    payload.cfgScale = Number(batchCfgScale.value.toFixed(2));
  }
  if (batchPauseEnabled.value) {
    payload.pauseAfterMs = clampPause(batchPauseMs.value);
  }
  batchBusy.value = true;
  try {
    const task = await api.desktop.batchRegen(
      bookHash.value,
      contentDigest.value,
      payload,
    );
    pushToast(
      `批量重生成任务已创建（${task.task_id}），共 ${payload.segmentIds.length} 句`,
      "ok",
    );
    selectedIds.value = new Set();
    await refreshTasks();
  } catch (error) {
    pushToast(`批量重生成失败：${failureText(error)}`, "err");
  } finally {
    batchBusy.value = false;
  }
}

async function regenerateSelected(): Promise<void> {
  let segment = selectedSegment.value;
  if (!segment && segments.value.length) {
    const fallbackIndex = Math.min(
      Math.max(currentIndex.value, 0),
      segments.value.length - 1,
    );
    segment = segments.value[fallbackIndex] ?? null;
    if (segment) {
      selectedIndex.value = fallbackIndex;
      syncDraft(segment);
    }
  }
  if (!segment || !bookHash.value || !contentDigest.value || regenerating.value) {
    return;
  }
  const ttsText = draft.ttsText.trim();
  if (!ttsText) {
    pushToast("朗读文本不能为空", "warn");
    return;
  }
  regenerating.value = true;
  try {
    const seed = Number(draft.seed);
    const payload: SegmentRegenRequest = {
      ttsText,
      speaker: draft.speaker.trim() || undefined,
      voiceId: draft.voiceId || undefined,
      emotion: draft.emotion.trim(),
      seed: Number.isFinite(seed) ? Math.trunc(seed) : undefined,
      cfgScale: draft.cfgAuto
        ? null
        : Number(draft.cfgScale.toFixed(2)),
      pauseAfterMs: clampPause(draft.pauseAfterMs),
    };
    const response = await api.studio.regenerateSegment(
      bookHash.value,
      contentDigest.value,
      segment.segmentId,
      payload,
    );
    const index = applySegmentResponse(response, true);
    await nextTick();
    audioBarRef.value?.invalidateSegment(response.segment.segmentId);
    if (index >= 0) {
      currentIndex.value = index;
      selectedIndex.value = index;
      audioBarRef.value?.playIndex(index);
    }
    pushToast(`已重生成 ${response.segment.segmentId}`, "ok");
    void refreshTasks();
  } catch (error) {
    pushToast(`重生成失败：${failureText(error)}`, "err");
  } finally {
    regenerating.value = false;
  }
}

function nextWarningIndex(): number {
  const list = segments.value;
  if (!list.length) {
    return -1;
  }
  const start = Math.min(Math.max(currentIndex.value, 0), list.length - 1);
  for (let offset = 1; offset < list.length; offset += 1) {
    const index = (start + offset) % list.length;
    const segment = list[index];
    if (segment && hasWarning(segment)) {
      return index;
    }
  }
  return -1;
}

function jumpToIndex(index: number): void {
  if (index < 0) {
    return;
  }
  const apply = () => {
    selectedIndex.value = index;
    currentIndex.value = index;
    audioBarRef.value?.playIndex(index);
  };
  if (index !== selectedIndex.value) {
    guardDraftSwitch(apply);
    return;
  }
  apply();
}

function onKeydown(event: KeyboardEvent): void {
  if (!isActive.value) {
    return;
  }
  if (event.ctrlKey || event.metaKey || event.altKey || event.isComposing) {
    return;
  }
  if (hasActiveOverlay()) {
    return;
  }
  const target = event.target as HTMLElement | null;
  if (target) {
    const tag = target.tagName;
    if (
      tag === "INPUT" ||
      tag === "TEXTAREA" ||
      tag === "SELECT" ||
      target.isContentEditable
    ) {
      return;
    }
  }

  const interactiveEl = target?.closest(
    'button, a, [role="button"], [role="option"], [role="tab"], summary',
  );
  if (event.key === "Enter" && !interactiveEl) {
    if (selectedIndex.value !== null) {
      event.preventDefault();
      togglePlaySelected();
    }
    return;
  }
  if (event.key === " ") {
    event.preventDefault();
    audioBarRef.value?.togglePlay();
    return;
  }
  if (event.key === "ArrowUp") {
    event.preventDefault();
    const targetIndex = Math.max(
      (selectedIndex.value ?? currentIndex.value) - 1,
      0,
    );
    if (
      selectedSegment.value !== null &&
      targetIndex !== selectedIndex.value
    ) {
      guardDraftSwitch(() => audioBarRef.value?.prev());
    } else {
      audioBarRef.value?.prev();
    }
    return;
  }
  if (event.key === "ArrowDown") {
    event.preventDefault();
    const base = selectedIndex.value ?? currentIndex.value;
    const targetIndex = Math.min(base + 1, segments.value.length - 1);
    if (
      selectedSegment.value !== null &&
      targetIndex !== selectedIndex.value
    ) {
      guardDraftSwitch(() => audioBarRef.value?.next());
    } else {
      audioBarRef.value?.next();
    }
    return;
  }
  if (event.key === "n" || event.key === "N") {
    event.preventDefault();
    const index = nextWarningIndex();
    if (index >= 0) {
      jumpToIndex(index);
    }
    return;
  }
  if (event.key === "r" || event.key === "R") {
    event.preventDefault();
    if (selectedSegment.value !== null && !regenerating.value) {
      void regenerateSelected();
    }
  }
}

function revokeTakeUrls(): void {
  for (const url of takeUrls.values()) {
    URL.revokeObjectURL(url);
  }
  takeUrls.clear();
  takePending.clear();
  takePlayToken += 1;
  takePlayingId.value = "";
  audioHub.pauseOwner(TAKE_PREVIEW_OWNER);
}

function takeCacheKey(segmentId: string, takeId: string): string {
  return `${bookHash.value}:${contentDigest.value}:${segmentId}:${takeId}`;
}

function ensureTakeUrl(segmentId: string, takeId: string): Promise<string> {
  const key = takeCacheKey(segmentId, takeId);
  const cached = takeUrls.get(key);
  if (cached) {
    return Promise.resolve(cached);
  }
  const pending = takePending.get(key);
  if (pending) {
    return pending;
  }
  const task = api.desktop
    .fetchSegmentTakeBlobUrl(
      bookHash.value,
      contentDigest.value,
      segmentId,
      takeId,
    )
    .then((url) => {
      if (disposed) {
        URL.revokeObjectURL(url);
        throw new Error("proofing view disposed");
      }
      takeUrls.set(key, url);
      return url;
    })
    .finally(() => {
      if (takePending.get(key) === task) {
        takePending.delete(key);
      }
    });
  takePending.set(key, task);
  return task;
}

async function loadTakes(): Promise<void> {
  const segment = selectedSegment.value;
  const token = ++takeToken;
  if (!segment || !bookHash.value || !contentDigest.value) {
    takes.value = [];
    activeTakeId.value = "";
    takesLoading.value = false;
    return;
  }
  takesLoading.value = true;
  try {
    const response = await api.desktop.listSegmentTakes(
      bookHash.value,
      contentDigest.value,
      segment.segmentId,
    );
    if (token !== takeToken) {
      return;
    }
    takes.value = response.takes ?? [];
    activeTakeId.value = response.activeTakeId || "";
  } catch {
    if (token === takeToken) {
      takes.value = [];
      activeTakeId.value = "";
    }
  } finally {
    if (token === takeToken) {
      takesLoading.value = false;
    }
  }
}

async function toggleTakePreview(take: SegmentTakeItem): Promise<void> {
  const segment = selectedSegment.value;
  if (!segment) {
    return;
  }
  if (takePlayingId.value === take.takeId) {
    audioHub.pauseOwner(TAKE_PREVIEW_OWNER);
    takePlayingId.value = "";
    return;
  }
  const token = ++takePlayToken;
  try {
    const url = await ensureTakeUrl(segment.segmentId, take.takeId);
    if (token !== takePlayToken || disposed) {
      return;
    }
    takePlayingId.value = take.takeId;
    await audioHub.playExclusive(TAKE_PREVIEW_OWNER, url, 1, {
      onPlay: () => {
        if (token === takePlayToken) {
          takePlayingId.value = take.takeId;
        }
      },
      onPause: () => {
        if (token === takePlayToken) {
          takePlayingId.value = "";
        }
      },
      onEnded: () => {
        if (token === takePlayToken) {
          takePlayingId.value = "";
        }
      },
      onError: () => {
        if (token === takePlayToken) {
          takePlayingId.value = "";
        }
      },
    });
  } catch (error) {
    if (token === takePlayToken) {
      takePlayingId.value = "";
    }
    pushToast(`试听历史版本失败：${failureText(error)}`, "err");
  }
}

async function rollbackTake(take: SegmentTakeItem): Promise<void> {
  const segment = selectedSegment.value;
  if (
    !segment ||
    !bookHash.value ||
    !contentDigest.value ||
    activatingTakeId.value
  ) {
    return;
  }
  activatingTakeId.value = take.takeId;
  try {
    const response = await api.desktop.activateSegmentTake(
      bookHash.value,
      contentDigest.value,
      segment.segmentId,
      take.takeId,
    );
    applySegmentResponse(response, true);
    await nextTick();
    audioBarRef.value?.invalidateSegment(response.segment.segmentId);
    const index =
      manifest.value?.segments.findIndex(
        (item) => item.segmentId === response.segment.segmentId,
      ) ?? -1;
    selectedIndex.value = index >= 0 ? index : null;
    await loadTakes();
    pushToast(`已回滚到 Take ${take.takeId}`, "ok");
    void refreshTasks();
  } catch (error) {
    pushToast(`回滚历史版本失败：${failureText(error)}`, "err");
  } finally {
    activatingTakeId.value = "";
  }
}

function openCastDrawer(name: string, segmentId?: string): void {
  castDrawer.value = {
    open: true,
    characterName: String(name ?? "").trim() || "旁白",
    segmentId,
  };
}

function closeCastDrawer(): void {
  castDrawer.value = { open: false, characterName: "" };
}

async function refreshManifestForCast(): Promise<void> {
  if (!bookHash.value || !contentDigest.value) {
    return;
  }
  const token = ++manifestToken;
  const activeSegmentId = selectedSegmentId.value;
  try {
    const data = await api.studio.getManifest(bookHash.value, contentDigest.value);
    if (token !== manifestToken) {
      return;
    }
    manifest.value = data;
    const index = activeSegmentId
      ? data.segments.findIndex((item) => item.segmentId === activeSegmentId)
      : -1;
    if (index >= 0) {
      selectedIndex.value = index;
      currentIndex.value = index;
    }
  } catch {
    // 保留当前 manifest，避免换声后因网络抖动清空列表
  }
}

async function onCastApplied(payload: CastAppliedPayload): Promise<void> {
  closeCastDrawer();
  if (payload.bookHash === bookHash.value) {
    await Promise.all([refreshManifestForCast(), loadCast()]);
  }
  for (const segmentId of payload.affectedSegments) {
    audioBarRef.value?.invalidateSegment(segmentId);
  }
  void refreshTasks();
  const scopeLabel =
    payload.scope === "segment"
      ? "当前句"
      : payload.scope === "chapter"
        ? "本章"
        : "全书";
  pushToast(
    `${payload.characterName} 已换声并重算${scopeLabel}，点击句子即可试听新效果`,
    "ok",
  );
}
watch(selectedSegment, (segment) => {
  if (segment) {
    syncDraft(segment);
  }
});

watch(
  () => [selectedSegmentId.value, packVersion.value] as const,
  (value, previous) => {
    if (value[0] !== previous?.[0]) {
      takePlayToken += 1;
      audioHub.pauseOwner(TAKE_PREVIEW_OWNER);
      takePlayingId.value = "";
    }
    void loadTakes();
  },
);

watch(currentIndex, (index) => {
  void nextTick(() => {
    rowEls.get(index)?.scrollIntoView({
      behavior: "smooth",
      block: "nearest",
    });
  });
});

watch(
  () => appStore.selectedBookHash,
  async (value) => {
    if (!value || value === bookHash.value) {
      return;
    }
    if (!books.value.some((book) => book.bookHash === value)) {
      await loadBooks(true);
    }
    if (!books.value.some((book) => book.bookHash === value)) {
      return;
    }
    if (value === bookHash.value) {
      return;
    }
    onBookSelect(value);
  },
);

watch(
  () => appStore.selectedContentDigest,
  (value) => {
    if (!value || value === contentDigest.value) {
      return;
    }
    if (!chapters.value.some((chapter) => chapter.contentDigest === value)) {
      return;
    }
    onChapterSelect(value);
  },
);

async function syncActiveTargets(): Promise<void> {
  const target = appStore.selectedBookHash;
  if (!target) {
    return;
  }
  if (!books.value.some((book) => book.bookHash === target)) {
    await loadBooks(true);
  }
  if (!books.value.some((book) => book.bookHash === target)) {
    return;
  }
  if (target !== bookHash.value) {
    bookHash.value = target;
    appStore.selectedBookHash = target;
    contentDigest.value = "";
    manifest.value = null;
    castPayload.value = null;
    revokeTakeUrls();
    closeCastDrawer();
    await loadChapters();
    await loadCast();
  }
  const digest = appStore.selectedContentDigest;
  if (digest && digest !== contentDigest.value) {
    if (chapters.value.some((chapter) => chapter.contentDigest === digest)) {
      onChapterSelect(digest);
    }
  }
}

onMounted(() => {
  void (async () => {
    await loadVoices(false);
    await loadBooks(false);
    await loadCast();
  })();
});

onActivated(async () => {
  isActive.value = true;
  window.addEventListener("keydown", onKeydown);
  if (!activatedOnce) {
    activatedOnce = true;
    return;
  }
  void loadVoices(false);
  const target = appStore.selectedBookHash;
  if (target && !books.value.some((book) => book.bookHash === target)) {
    await loadBooks(true);
  }
  await syncActiveTargets();
});

onDeactivated(() => {
  isActive.value = false;
  window.removeEventListener("keydown", onKeydown);
  audioHub.pauseOwner(TAKE_PREVIEW_OWNER);
  takePlayToken += 1;
  takePlayingId.value = "";
  audioBarRef.value?.pause();
  closeCastDrawer();
});

onBeforeUnmount(() => {
  disposed = true;
  takeToken += 1;
  takePlayToken += 1;
  window.removeEventListener("keydown", onKeydown);
  audioHub.pauseOwner(TAKE_PREVIEW_OWNER);
  revokeTakeUrls();
  closeCastDrawer();
});
</script>

<template>
  <section class="flex h-full min-h-0 flex-col bg-ink-bg text-ink-text">
    <header class="border-b border-ink-line bg-ink-surface px-4 py-3">
      <div class="flex flex-wrap items-center gap-2.5">
        <div class="flex shrink-0 items-center gap-2">
          <AudioLines
            :size="17"
            :stroke-width="1.75"
            class="text-ink-text-secondary"
            aria-hidden="true"
          />
          <h2 class="text-sm font-semibold tracking-tight">精修工作台</h2>
        </div>

        <div class="flex min-w-0 items-center gap-1.5">
          <label class="shrink-0 text-[11px] text-ink-secondary" for="proof-book">
            书目
          </label>
          <StudioSelect
            id="proof-book"
            class="w-[180px]"
            :model-value="bookHash"
            :options="bookOptions"
            placeholder="选择书目"
            searchable
            :disabled="booksLoading || !books.length"
            @update:model-value="onBookSelect"
          />
        </div>

        <div class="flex min-w-0 items-center gap-1.5">
          <label
            class="shrink-0 text-[11px] text-ink-secondary"
            for="proof-chapter"
          >
            章节
          </label>
          <StudioSelect
            id="proof-chapter"
            class="w-[250px]"
            :model-value="contentDigest"
            :options="chapterOptions"
            placeholder="选择章节"
            searchable
            :disabled="chaptersLoading || !chapters.length"
            @update:model-value="onChapterSelect"
          />
        </div>

        <div class="ml-auto flex flex-wrap items-center gap-2">
          <button
            type="button"
            role="switch"
            class="warn-switch"
            :class="{ 'is-on': warnOnly }"
            :aria-checked="warnOnly"
            @click="warnOnly = !warnOnly"
          >
            <span class="switch-track" aria-hidden="true">
              <span class="switch-knob"></span>
            </span>
            <TriangleAlert :size="13" :stroke-width="1.75" aria-hidden="true" />
            仅看告警
          </button>

          <div class="keyword-box">
            <Search
              :size="14"
              :stroke-width="1.75"
              class="text-ink-tertiary"
              aria-hidden="true"
            />
            <input
              v-model="keyword"
              type="text"
              class="keyword-input"
              placeholder="搜索关键词"
              aria-label="句内关键词搜索"
            />
          </div>
        </div>
      </div>

      <div class="mt-2.5 flex flex-wrap items-center gap-1.5">
        <span class="stat-pill">
          <Layers :size="12" :stroke-width="1.75" aria-hidden="true" />
          总句数 <strong>{{ stats.total }}</strong>
        </span>
        <span class="stat-pill">
          <Clock3 :size="12" :stroke-width="1.75" aria-hidden="true" />
          总时长 <strong>{{ formatClock(stats.totalMs) }}</strong>
        </span>
        <span class="stat-pill" :class="{ 'is-warn': stats.warns > 0 }">
          <TriangleAlert :size="12" :stroke-width="1.75" aria-hidden="true" />
          告警 <strong>{{ stats.warns }}</strong>
        </span>
        <span class="stat-pill">
          <Users :size="12" :stroke-width="1.75" aria-hidden="true" />
          出场角色 <strong>{{ stats.cast }}</strong>
        </span>

        <div class="ml-2 w-[150px]">
          <StudioSelect
            :model-value="roleFilter"
            :options="roleOptions"
            placeholder="按角色筛选"
            searchable
            @update:model-value="roleFilter = $event"
          />
        </div>

        <button
          type="button"
          class="ink-btn ml-auto px-2.5 py-1 text-xs"
          :class="{ 'border-ink-text bg-ink-chip': batchMode }"
          :aria-pressed="batchMode"
          @click="toggleBatchMode"
        >
          <SquareCheck :size="14" :stroke-width="1.75" aria-hidden="true" />
          {{ batchMode ? "退出多选" : "批量多选" }}
        </button>
      </div>
    </header>

    <div
      v-if="chapterCastItems.length"
      class="chapter-cast-strip flex items-center gap-1.5 overflow-x-auto border-b border-ink-line bg-ink-surface px-4 py-1.5"
    >
      <span class="flex shrink-0 items-center gap-1 text-[10px] text-ink-tertiary">
        <Users :size="11" :stroke-width="1.75" aria-hidden="true" />
        本章出场
      </span>
      <button
        v-for="item in chapterCastItems"
        :key="item.name"
        type="button"
        class="cast-capsule"
        :title="`${item.name} · 当前音色 ${item.voiceName} · ${item.count} 句`"
        @click="openCastDrawer(item.name)"
      >
        <span class="cast-capsule-name">{{ item.name }}</span>
        <span class="cast-capsule-voice">{{ item.voiceName }}</span>
        <Lock
          v-if="item.locked"
          :size="11"
          class="shrink-0 text-ink-accent"
          title="已锁定音色"
          aria-label="已锁定音色"
        />
        <span class="font-mono-num cast-capsule-count">{{ item.count }} 句</span>
      </button>
    </div>

    <div
      v-if="batchMode"
      class="flex flex-wrap items-center gap-2 border-b border-ink-line bg-ink-subtle px-4 py-2"
    >
      <span class="font-mono-num text-xs text-ink-secondary">
        已选 {{ selectedIds.size }} 句
      </span>
      <button
        type="button"
        class="batch-chip"
        :disabled="!visibleSegments.length"
        @click="selectAllFiltered"
      >
        全选当前筛选
      </button>
      <button
        type="button"
        class="batch-chip"
        :disabled="!stats.warns"
        @click="selectAllWarnings"
      >
        全选告警句
      </button>
      <button
        type="button"
        class="batch-chip"
        :disabled="!selectedIds.size"
        @click="clearSelection"
      >
        清空
      </button>

      <div class="ml-1 w-[170px]">
        <VoicePicker
          v-model="batchVoiceId"
          :voices="voices"
          allow-empty
          empty-label="沿用原音色"
          placeholder="指定音色"
          compact
        />
      </div>

      <input
        v-model="batchEmotion"
        type="text"
        class="ink-input w-[150px] py-1 text-xs"
        placeholder="批量情绪指令（可选）"
        aria-label="批量情绪指令"
      />

      <label class="batch-check">
        <input v-model="batchCfgEnabled" type="checkbox" />
        CFG
      </label>
      <div class="w-[150px]">
        <StudioSlider
          v-model="batchCfgScale"
          :min="1"
          :max="3.5"
          :step="0.05"
          :disabled="!batchCfgEnabled"
          label="CFG"
        />
      </div>

      <label class="batch-check">
        <input v-model="batchPauseEnabled" type="checkbox" />
        停顿
      </label>
      <div class="w-[170px]">
        <StudioSlider
          v-model="batchPauseMs"
          :min="0"
          :max="3000"
          :step="50"
          :disabled="!batchPauseEnabled"
          label="停顿"
          unit="ms"
        />
      </div>

      <button
        type="button"
        class="ink-btn ink-btn-solid ml-auto px-3 py-1 text-xs"
        :disabled="!selectedIds.size || batchBusy"
        @click="batchRegenerate"
      >
        <SlidersHorizontal :size="13" :stroke-width="1.75" aria-hidden="true" />
        {{ batchBusy ? "提交中…" : "批量重生成" }}
      </button>
      <span
        v-if="currentChapter"
        class="font-mono-num text-[11px] text-ink-tertiary"
      >
        {{ currentChapter.chapterTitle }} · 告警 {{ currentChapter.warnCount }}
      </span>
    </div>

    <div class="flex min-h-0 flex-1">
      <div class="min-w-0 flex-1 overflow-y-auto">
        <p
          v-if="manifestLoading"
          class="flex items-center justify-center gap-2 px-4 py-16 text-center text-sm text-ink-secondary"
        >
          <LoaderCircle
            class="icon-spin"
            :size="16"
            :stroke-width="1.75"
            aria-hidden="true"
          />
          正在载入分句…
        </p>
        <div
          v-else-if="!segments.length"
          class="flex h-full flex-col items-center justify-center px-6 py-16 text-center"
        >
          <AudioLines
            :size="28"
            :stroke-width="1.5"
            class="text-ink-tertiary"
            aria-hidden="true"
          />
          <p class="mt-3 text-lg font-semibold">本章尚无分句</p>
          <p class="mt-2 max-w-md text-sm leading-relaxed text-ink-secondary">
            请先在书架中完成本章合成，或从上方切换到其他章节。
          </p>
        </div>
        <p
          v-else-if="!visibleSegments.length"
          class="px-4 py-16 text-center text-sm text-ink-secondary"
        >
          没有符合当前筛选条件的句子。
        </p>
        <div v-else class="py-1">
          <div
            v-for="row in visibleSegments"
            :key="row.segment.segmentId"
            :ref="(element) => setRowRef(row.index, element)"
            class="proof-row flex cursor-pointer items-start gap-2.5 px-3 py-2.5 transition-colors"
            :class="
              isRowActive(row.index)
                ? 'border-l-2 border-ink-text bg-ink-subtle'
                : 'border-l-2 border-transparent hover:bg-ink-subtle'
            "
            @click="selectRow(row.index)"
            @dblclick="playRow(row.index)"
          >
            <input
              v-if="batchMode"
              type="checkbox"
              class="mt-1 h-3.5 w-3.5 shrink-0 accent-ink-text"
              :checked="selectedIds.has(row.segment.segmentId)"
              :aria-label="`选择第 ${row.index + 1} 句`"
              @click.stop
              @change="toggleSelect(row.segment.segmentId)"
            />
            <span
              class="font-mono-num mt-1 w-8 shrink-0 text-[11px] tabular-nums text-ink-tertiary"
            >
              {{ formatIndex(row.index) }}
            </span>

            <SpeakerBadge
              class="mt-0.5 shrink-0"
              :speaker="speakerLabel(row.segment)"
              :is-narrator="isNarrator(row.segment)"
              clickable
              @click.stop="
                openCastDrawer(speakerLabel(row.segment), row.segment.segmentId)
              "
            />

            <div class="min-w-0 flex-1">
              <p class="text-sm leading-relaxed">
                <template
                  v-for="(token, tokenIndex) in tokenize(
                    row.segment.ttsText || row.segment.text,
                  )"
                  :key="tokenIndex"
                >
                  <span
                    v-if="token.tag"
                    class="inline-block border border-ink-line px-1 py-0.5 align-baseline text-[11px] leading-none text-ink-secondary"
                  >
                    {{ token.text }}
                  </span>
                  <template v-else>{{ token.text }}</template>
                </template>
              </p>
              <div
                class="mt-1 flex flex-wrap items-center gap-1.5 text-[10px] text-ink-tertiary"
              >
                <span class="font-mono-num">{{ formatDuration(row.segment.durationMs) }}</span>
                <span class="row-sep" aria-hidden="true"></span>
                <span class="font-mono-num">停顿 {{ row.segment.pauseAfterMs }} ms</span>
                <template v-if="qualityBadges(row.segment).length">
                  <span
                    v-for="badge in qualityBadges(row.segment)"
                    :key="badge.label"
                    class="rounded-sm border border-ink-line px-1 py-0.5 leading-none text-ink-warn"
                    :title="badge.title"
                  >
                    {{ badge.label }}
                  </span>
                </template>
                <span
                  v-else
                  class="rounded-sm border border-ink-line px-1 py-0.5 leading-none text-ink-tertiary"
                >
                  正常
                </span>
              </div>
            </div>

            <button
              type="button"
              class="row-play mt-0.5 shrink-0"
              :aria-label="
                playingSegmentId === row.segment.segmentId ? '暂停' : '播放此句'
              "
              :title="
                playingSegmentId === row.segment.segmentId ? '暂停' : '播放此句'
              "
              @click.stop="playRow(row.index)"
            >
              <Pause
                v-if="playingSegmentId === row.segment.segmentId"
                :size="14"
                :stroke-width="1.75"
                aria-hidden="true"
              />
              <Play v-else :size="14" :stroke-width="1.75" aria-hidden="true" />
            </button>
          </div>
        </div>
      </div>

      <ResizeHandle
        v-if="selectedSegment"
        axis="x"
        :dragging="inspectorPane.dragging.value"
        class="hidden lg:flex"
        aria-label="调整单句精修面板宽度，双击恢复默认"
        @pointerdown="inspectorPane.onPointerDown"
        @keydown="inspectorPane.onKeyDown"
        @dblclick="inspectorPane.resetSize"
      />

      <aside
        v-if="selectedSegment"
        class="relative flex max-w-full shrink-0 flex-col overflow-y-auto border-l border-ink-line bg-ink-surface"
        :style="{ width: `${inspectorPane.size.value}px` }"
      >
        <div
          class="sticky top-0 z-10 flex shrink-0 items-center justify-between gap-2 border-b border-ink-line bg-ink-surface px-3 py-2"
        >
          <span
            class="font-mono-num min-w-0 truncate text-[11px] text-ink-secondary"
            :title="selectedSegment.segmentId"
          >
            {{ selectedSegment.segmentId }}
          </span>
          <button
            type="button"
            class="icon-btn shrink-0"
            aria-label="关闭精修面板"
            @click="closeInspector"
          >
            <X :size="14" :stroke-width="1.75" aria-hidden="true" />
          </button>
        </div>

        <div
          v-if="pendingDraftAction"
          class="flex flex-wrap items-center gap-2 border-b border-ink-line bg-ink-subtle px-3 py-2"
        >
          <span class="text-[11px] text-ink-secondary">
            当前句草稿未重算，切换将丢弃修改。
          </span>
          <div class="ml-auto flex items-center gap-1">
            <button
              type="button"
              class="ink-btn px-2 py-0.5 text-[11px]"
              @click="confirmDiscardAndSwitch"
            >
              放弃草稿并切换
            </button>
            <button
              type="button"
              class="ink-btn ink-btn-solid px-2 py-0.5 text-[11px]"
              @click="cancelDraftChange"
            >
              留在此句
            </button>
          </div>
        </div>

        <div
          v-if="hasDraftChanges"
          class="flex items-center justify-between gap-2 border-b border-ink-line bg-ink-subtle px-3 py-1.5"
        >
          <span class="text-[11px] text-ink-secondary">草稿未重算</span>
          <button
            type="button"
            class="ink-btn px-2 py-0.5 text-[11px]"
            @click="discardDraft"
          >
            放弃草稿
          </button>
        </div>

        <div
          class="flex shrink-0 items-center gap-2 border-b border-ink-line bg-ink-subtle px-3 py-2"
        >
          <button
            type="button"
            class="ink-btn shrink-0 px-2.5 py-1 text-xs"
            @click="togglePlaySelected"
          >
            <Pause
              v-if="isPlayingSelected"
              :size="13"
              :stroke-width="1.75"
              aria-hidden="true"
            />
            <Play v-else :size="13" :stroke-width="1.75" aria-hidden="true" />
            {{ isPlayingSelected ? "暂停试听" : "试听此句" }}
          </button>
          <div
            class="ink-mode-switch ml-auto shrink-0"
            role="group"
            aria-label="选中播放模式"
          >
            <button
              type="button"
              class="ink-mode-btn"
              :class="{ 'is-active': playMode === 'single' }"
              :aria-pressed="playMode === 'single'"
              title="当前句播完后自动停止"
              @click="setPlayMode('single')"
            >
              播完即停
            </button>
            <button
              type="button"
              class="ink-mode-btn"
              :class="{ 'is-active': playMode === 'continuous' }"
              :aria-pressed="playMode === 'continuous'"
              title="播完当前句后自动接着播放下一句"
              @click="setPlayMode('continuous')"
            >
              连播
            </button>
          </div>
        </div>

        <div class="flex flex-col gap-3.5 p-3">
          <div>
            <span class="field-label">原文</span>
            <div
              class="ink-input whitespace-pre-wrap text-xs leading-relaxed"
            >
              {{ selectedSegment.text }}
            </div>
            <p class="mt-1 text-[10px] leading-relaxed text-ink-tertiary">
              原文只读（保护 UTF-16 翻页对齐）
            </p>
          </div>

          <div>
            <label class="field-label" for="proof-tts-text">朗读文本</label>
            <textarea
              id="proof-tts-text"
              ref="ttsTextarea"
              v-model="draft.ttsText"
              rows="5"
              class="ink-input resize-y text-xs leading-relaxed"
            ></textarea>
            <div class="mt-1.5 flex flex-wrap gap-1">
              <button
                v-for="tag in VOCAL_TAGS"
                :key="tag"
                type="button"
                class="tag-chip"
                @click="insertTag(tag)"
              >
                {{ tag }}
              </button>
            </div>
          </div>

          <div
            class="flex items-center justify-between gap-2 rounded-lg border border-ink-line bg-ink-bg px-2.5 py-1.5 text-[11px]"
          >
            <span class="shrink-0 text-ink-tertiary">当前音色</span>
            <span
              class="min-w-0 flex-1 truncate font-medium text-ink-text"
              :title="selectedSegmentEffectiveVoice.voiceName || '未指定'"
            >
              {{ selectedSegmentEffectiveVoice.voiceName || "未指定" }}
            </span>
            <span
              class="shrink-0 rounded-full border border-ink-line px-1.5 py-0.5 text-[10px] text-ink-secondary"
            >
              {{
                selectedSegmentEffectiveVoice.isOverride
                  ? "单句覆写"
                  : "沿用角色"
              }}
            </span>
          </div>

          <div class="grid grid-cols-2 gap-2">
            <div>
              <label class="field-label" for="proof-speaker">角色</label>
              <input
                id="proof-speaker"
                v-model="draft.speaker"
                type="text"
                class="ink-input py-1 text-xs"
              />
            </div>
            <div>
              <span class="field-label">音色</span>
              <VoicePicker
                v-model="draft.voiceId"
                :voices="voices"
                allow-empty
                :empty-label="
                  selectedSegmentEffectiveVoice.voiceName
                    ? `沿用默认（${selectedSegmentEffectiveVoice.voiceName}）`
                    : '沿用默认'
                "
                :fallback-label="resolveVoiceDisplayName(draft.voiceId)"
                placeholder="选择音色"
                compact
              />
            </div>
          </div>

          <button
            type="button"
            class="ink-btn w-full px-3 py-1 text-xs"
            title="打开换声抽屉，仅修改当前句或重算本章/全书"
            @click="
              openCastDrawer(
                speakerLabel(selectedSegment),
                selectedSegment.segmentId,
              )
            "
          >
            <ArrowLeftRight :size="13" :stroke-width="1.75" aria-hidden="true" />
            换声试听
          </button>

          <div>
            <label class="field-label" for="proof-emotion">情绪指令</label>
            <div class="mb-1.5 flex flex-wrap gap-1">
              <button
                v-for="preset in EMOTION_PRESETS"
                :key="preset"
                type="button"
                class="emotion-chip"
                :class="{ 'is-active': draft.emotion === preset }"
                :aria-pressed="draft.emotion === preset"
                @click="draft.emotion = preset"
              >
                {{ preset }}
              </button>
            </div>
            <input
              id="proof-emotion"
              v-model="draft.emotion"
              type="text"
              class="ink-input py-1 text-xs"
              placeholder="例如：克制的悲伤"
            />
          </div>

          <button
            type="button"
            class="ink-btn ink-btn-solid w-full"
            :disabled="regenerating || !selectedSegment"
            @click="regenerateSelected"
          >
            <LoaderCircle
              v-if="regenerating"
              class="icon-spin"
              :size="14"
              :stroke-width="1.75"
              aria-hidden="true"
            />
            <AudioLines v-else :size="14" :stroke-width="1.75" aria-hidden="true" />
            {{ regenerating ? "重生成中…" : "重生成此句" }}
          </button>

          <div class="border-t border-ink-line pt-3">
            <button
              type="button"
              class="flex w-full items-center justify-between gap-2 text-left"
              :aria-expanded="advancedOpen"
              @click="advancedOpen = !advancedOpen"
            >
              <span class="flex min-w-0 items-center gap-1.5">
                <SlidersHorizontal
                  class="text-ink-secondary"
                  :size="14"
                  :stroke-width="1.75"
                  aria-hidden="true"
                />
                <span class="text-xs font-medium">高级参数</span>
                <span class="truncate text-[10px] text-ink-tertiary">
                  CFG · 停顿 · 种子 · 抽卡历史
                </span>
              </span>
              <ChevronDown
                class="shrink-0 text-ink-tertiary transition-transform"
                :class="{ 'rotate-180': advancedOpen }"
                :size="14"
                :stroke-width="1.75"
                aria-hidden="true"
              />
            </button>
          </div>

          <div v-if="advancedOpen" class="flex flex-col gap-3.5">
            <div>
              <div class="mb-1 flex items-center justify-between gap-2">
                <span class="text-[11px] text-ink-secondary">CFG 强度</span>
                <label class="batch-check">
                  <input v-model="draft.cfgAuto" type="checkbox" />
                  自动
                </label>
              </div>
              <StudioSlider
                v-model="draft.cfgScale"
                :min="1"
                :max="3.5"
                :step="0.05"
                :disabled="draft.cfgAuto"
                :label="draft.cfgAuto ? 'CFG（自动）' : 'CFG'"
              />
            </div>

          <div>
            <StudioSlider
              v-model="draft.pauseAfterMs"
              :min="0"
              :max="3000"
              :step="50"
              label="句尾停顿"
              unit="ms"
            />
            <button
              type="button"
              class="ink-btn mt-2 w-full px-3 py-1 text-xs"
              :disabled="savingTiming || !selectedSegment"
              @click="saveTiming"
            >
              <LoaderCircle
                v-if="savingTiming"
                class="icon-spin"
                :size="13"
                :stroke-width="1.75"
                aria-hidden="true"
              />
              <Clock3 v-else :size="13" :stroke-width="1.75" aria-hidden="true" />
              {{ savingTiming ? "保存中…" : "仅保存停顿（免重算）" }}
            </button>
          </div>

          <div>
            <label class="field-label" for="proof-seed">随机种子</label>
            <div class="flex items-center gap-1.5">
              <input
                id="proof-seed"
                v-model.number="draft.seed"
                type="number"
                class="ink-input font-mono-num py-1 text-xs"
              />
              <button
                type="button"
                class="ink-btn shrink-0 px-2 py-1 text-xs"
                @click="randomSeed"
              >
                随机
              </button>
            </div>
          </div>

          <div class="border-t border-ink-line pt-3">
            <div class="flex items-center gap-1.5">
              <History
                :size="14"
                :stroke-width="1.75"
                class="text-ink-secondary"
                aria-hidden="true"
              />
              <span class="text-xs font-medium">抽卡历史 Takes (1..5)</span>
              <LoaderCircle
                v-if="takesLoading"
                class="icon-spin text-ink-tertiary"
                :size="12"
                :stroke-width="1.75"
                aria-hidden="true"
              />
              <span class="font-mono-num ml-auto text-[10px] text-ink-tertiary">
                {{ takes.length }}/5
              </span>
            </div>

            <p
              v-if="!takes.length && !takesLoading"
              class="mt-2 text-[11px] leading-relaxed text-ink-tertiary"
            >
              暂无历史版本。重生成后会自动归档最近 5 次。
            </p>

            <div v-else class="mt-2 flex flex-col gap-1.5">
              <div
                v-for="(take, takeIndex) in takes"
                :key="take.takeId"
                class="take-row"
                :class="{ 'is-active': activeTakeId === take.takeId }"
              >
                <div class="flex items-center gap-1.5">
                  <span class="font-mono-num text-[11px] font-medium">
                    Take {{ takeIndex + 1 }}
                  </span>
                  <span
                    v-if="activeTakeId === take.takeId"
                    class="take-current"
                  >
                    当前
                  </span>
                  <span
                    v-if="take.qualityFlag && take.qualityFlag !== 'ok'"
                    class="ml-auto text-[10px] text-ink-warn"
                    :title="take.qualityNote || take.qualityFlag"
                  >
                    {{ take.qualityFlag }}
                  </span>
                </div>
                <p class="font-mono-num mt-0.5 text-[10px] text-ink-tertiary">
                  seed {{ take.seed }} · cfg
                  {{ take.cfgScale === null ? "自动" : take.cfgScale }} ·
                  {{ formatDuration(take.durationMs) }} ·
                  {{ formatTakeTime(take.createdAt) }}
                </p>
                <div class="mt-1 flex items-center gap-1">
                  <button
                    type="button"
                    class="take-btn"
                    @click="toggleTakePreview(take)"
                  >
                    <Pause
                      v-if="takePlayingId === take.takeId"
                      :size="11"
                      :stroke-width="1.75"
                      aria-hidden="true"
                    />
                    <Play
                      v-else
                      :size="11"
                      :stroke-width="1.75"
                      aria-hidden="true"
                    />
                    {{ takePlayingId === take.takeId ? "停止" : "试听" }}
                  </button>
                  <button
                    type="button"
                    class="take-btn"
                    :disabled="activatingTakeId === take.takeId"
                    @click="rollbackTake(take)"
                  >
                    <RotateCcw
                      :size="11"
                      :stroke-width="1.75"
                      aria-hidden="true"
                    />
                    {{
                      activatingTakeId === take.takeId ? "回滚中…" : "回滚激活"
                    }}
                  </button>
                </div>
              </div>
            </div>
          </div>
          </div>
        </div>
      </aside>
    </div>

    <AudioBar
      ref="audioBarRef"
      v-model:current-index="currentIndex"
      v-model:play-mode="playMode"
      :book-hash="bookHash"
      :content-digest="contentDigest"
      :pack-version="packVersion"
      :segments="segments"
      @playing-segment-change="playingSegmentId = $event"
    />

    <CastVoiceDrawer
      :open="castDrawer.open"
      :book-hash="bookHash"
      :character-name="castDrawer.characterName"
      :content-digest="contentDigest"
      :segment-id="castDrawer.segmentId"
      :voices="voices"
      @close="closeCastDrawer"
      @applied="onCastApplied"
      @cast-updated="loadCast"
    />
  </section>
</template>

<style scoped>
.stat-pill {
  display: inline-flex;
  align-items: center;
  gap: 4px;
  height: 24px;
  padding: 0 9px;
  border: 1px solid var(--ink-line);
  border-radius: 999px;
  background: var(--ink-surface-subtle);
  color: var(--ink-text-secondary);
  font-size: 10.5px;
  line-height: 1;
  white-space: nowrap;
}

.stat-pill strong {
  color: var(--ink-text);
  font-family: "JetBrains Mono", "Cascadia Mono", Consolas, monospace;
  font-size: 11px;
  font-weight: 600;
  font-variant-numeric: tabular-nums;
}

.stat-pill.is-warn {
  border-color: var(--ink-semantic-warn);
  color: var(--ink-semantic-warn);
}

.warn-switch {
  display: inline-flex;
  align-items: center;
  gap: 5px;
  height: 28px;
  padding: 0 9px;
  border: 1px solid var(--ink-line);
  border-radius: 999px;
  background: var(--ink-surface);
  color: var(--ink-text-secondary);
  font: inherit;
  font-size: 11px;
  line-height: 1;
  cursor: pointer;
  transition:
    border-color 120ms ease,
    color 120ms ease,
    background-color 120ms ease;
}

.warn-switch:hover {
  border-color: var(--ink-text-tertiary);
  color: var(--ink-text);
}

.warn-switch:focus-visible {
  outline: none;
  box-shadow: 0 0 0 3px var(--studio-ring);
}

.warn-switch.is-on {
  border-color: var(--ink-semantic-warn);
  background: var(--ink-surface-subtle);
  color: var(--ink-semantic-warn);
}

.switch-track {
  position: relative;
  display: inline-block;
  width: 22px;
  height: 12px;
  border-radius: 999px;
  background: var(--ink-line);
  transition: background-color 120ms ease;
}

.warn-switch.is-on .switch-track {
  background: var(--ink-semantic-warn);
}

.switch-knob {
  position: absolute;
  top: 2px;
  left: 2px;
  width: 8px;
  height: 8px;
  border-radius: 50%;
  background: var(--ink-surface);
  transition: transform 120ms ease;
}

.warn-switch.is-on .switch-knob {
  transform: translateX(10px);
}

.keyword-box {
  display: flex;
  align-items: center;
  gap: 5px;
  height: 28px;
  padding: 0 8px;
  border: 1px solid var(--ink-line);
  border-radius: 8px;
  background: var(--ink-surface);
}

.keyword-box:focus-within {
  border-color: var(--studio-accent);
  box-shadow: 0 0 0 3px var(--studio-ring);
}

.keyword-input {
  width: 130px;
  border: 0;
  background: transparent;
  color: var(--ink-text);
  font: inherit;
  font-size: 11.5px;
  line-height: 1.2;
  outline: none;
}

.keyword-input::placeholder {
  color: var(--ink-text-tertiary);
}

.batch-chip {
  display: inline-flex;
  align-items: center;
  height: 24px;
  padding: 0 9px;
  border: 1px solid var(--ink-line);
  border-radius: 999px;
  background: var(--ink-surface);
  color: var(--ink-text-secondary);
  font: inherit;
  font-size: 11px;
  line-height: 1;
  white-space: nowrap;
  cursor: pointer;
  transition:
    border-color 120ms ease,
    color 120ms ease,
    background-color 120ms ease;
}

.batch-chip:hover:not(:disabled) {
  border-color: var(--ink-text-secondary);
  background: var(--ink-chip);
  color: var(--ink-text);
}

.batch-chip:focus-visible {
  outline: none;
  box-shadow: 0 0 0 3px var(--studio-ring);
}

.batch-chip:disabled {
  opacity: 0.45;
  cursor: not-allowed;
}

.batch-check {
  display: inline-flex;
  align-items: center;
  gap: 4px;
  color: var(--ink-text-secondary);
  font-size: 11px;
  white-space: nowrap;
  cursor: pointer;
}

.batch-check input {
  width: 13px;
  height: 13px;
  accent-color: var(--studio-accent);
}

.row-sep {
  width: 1px;
  height: 8px;
  background: var(--ink-line);
}

.row-play {
  display: inline-flex;
  align-items: center;
  justify-content: center;
  width: 26px;
  height: 26px;
  padding: 0;
  border: 1px solid var(--ink-line);
  border-radius: 50%;
  background: var(--ink-surface);
  color: var(--ink-text-secondary);
  cursor: pointer;
  transition:
    border-color 120ms ease,
    background-color 120ms ease,
    color 120ms ease;
}

.row-play:hover {
  border-color: var(--studio-accent);
  background: var(--studio-accent-soft);
  color: var(--studio-accent);
}

.row-play:focus-visible {
  outline: none;
  box-shadow: 0 0 0 3px var(--studio-ring);
}

.icon-btn {
  display: inline-flex;
  align-items: center;
  justify-content: center;
  width: 24px;
  height: 24px;
  padding: 0;
  border: 1px solid transparent;
  border-radius: 6px;
  background: transparent;
  color: var(--ink-text-secondary);
  cursor: pointer;
  transition:
    border-color 120ms ease,
    background-color 120ms ease,
    color 120ms ease;
}

.icon-btn:hover {
  border-color: var(--ink-line);
  background: var(--ink-chip);
  color: var(--ink-text);
}

.icon-btn:focus-visible {
  outline: none;
  box-shadow: 0 0 0 3px var(--studio-ring);
}

.field-label {
  display: block;
  margin-bottom: 4px;
  color: var(--ink-text-secondary);
  font-size: 11px;
}

.tag-chip {
  padding: 1px 5px;
  border: 1px solid var(--ink-line);
  border-radius: 4px;
  background: transparent;
  color: var(--ink-text-secondary);
  font: inherit;
  font-size: 10px;
  line-height: 1.4;
  cursor: pointer;
  transition:
    border-color 120ms ease,
    color 120ms ease;
}

.tag-chip:hover {
  border-color: var(--ink-text);
  color: var(--ink-text);
}

.emotion-chip {
  padding: 2px 8px;
  border: 1px solid var(--ink-line);
  border-radius: 999px;
  background: transparent;
  color: var(--ink-text-secondary);
  font: inherit;
  font-size: 10.5px;
  line-height: 1.5;
  cursor: pointer;
  transition:
    border-color 120ms ease,
    background-color 120ms ease,
    color 120ms ease;
}

.emotion-chip:hover {
  border-color: var(--ink-text-secondary);
  color: var(--ink-text);
}

.emotion-chip.is-active {
  border-color: var(--studio-accent);
  background: var(--studio-accent-soft);
  color: var(--studio-accent);
}

.emotion-chip:focus-visible {
  outline: none;
  box-shadow: 0 0 0 3px var(--studio-ring);
}

.take-row {
  padding: 7px 8px;
  border: 1px solid var(--ink-line);
  border-radius: 10px;
  background: var(--ink-surface-subtle);
}

.take-row.is-active {
  border-color: var(--studio-accent);
  background: var(--studio-accent-soft);
}

.take-current {
  padding: 0 4px;
  border: 1px solid var(--studio-accent);
  border-radius: 4px;
  color: var(--studio-accent);
  font-size: 9.5px;
  line-height: 14px;
}

.take-btn {
  display: inline-flex;
  align-items: center;
  gap: 3px;
  height: 22px;
  padding: 0 7px;
  border: 1px solid var(--ink-line);
  border-radius: 999px;
  background: var(--ink-surface);
  color: var(--ink-text-secondary);
  font: inherit;
  font-size: 10.5px;
  line-height: 1;
  cursor: pointer;
  transition:
    border-color 120ms ease,
    color 120ms ease;
}

.take-btn:hover:not(:disabled) {
  border-color: var(--studio-accent);
  color: var(--studio-accent);
}

.take-btn:disabled {
  opacity: 0.5;
  cursor: not-allowed;
}

.take-btn:focus-visible {
  outline: none;
  box-shadow: 0 0 0 3px var(--studio-ring);
}

.chapter-cast-strip {
  scrollbar-width: thin;
}

.cast-capsule {
  display: inline-flex;
  flex: none;
  align-items: center;
  gap: 5px;
  height: 22px;
  padding: 0 8px;
  border: 1px solid var(--ink-line);
  border-radius: 999px;
  background: var(--ink-surface-subtle);
  color: var(--ink-text-secondary);
  font: inherit;
  font-size: 10.5px;
  line-height: 1;
  white-space: nowrap;
  cursor: pointer;
  transition:
    border-color 120ms ease,
    background-color 120ms ease,
    color 120ms ease;
}

.cast-capsule:hover {
  border-color: var(--studio-accent);
  background: var(--studio-accent-soft);
  color: var(--studio-accent);
}

.cast-capsule:focus-visible {
  outline: none;
  box-shadow: 0 0 0 3px var(--studio-ring);
}

.cast-capsule-name {
  font-weight: 600;
  color: var(--ink-text);
}

.cast-capsule:hover .cast-capsule-name {
  color: var(--studio-accent);
}

.cast-capsule-voice {
  max-width: 120px;
  overflow: hidden;
  text-overflow: ellipsis;
}

.cast-capsule-count {
  color: var(--ink-text-tertiary);
}

.ink-mode-switch {
  display: inline-flex;
  align-items: center;
  gap: 2px;
  height: 26px;
  padding: 2px;
  border: 1px solid var(--ink-line);
  border-radius: 999px;
  background: var(--ink-surface);
}

.ink-mode-btn {
  display: inline-flex;
  align-items: center;
  justify-content: center;
  height: 20px;
  padding: 0 8px;
  border: 1px solid transparent;
  border-radius: 999px;
  background: transparent;
  color: var(--ink-text-secondary);
  font: inherit;
  font-size: 11px;
  line-height: 1;
  white-space: nowrap;
  cursor: pointer;
  transition:
    background-color 120ms ease,
    border-color 120ms ease,
    color 120ms ease;
}

.ink-mode-btn:hover {
  color: var(--ink-text);
}

.ink-mode-btn:focus-visible {
  outline: 1px solid var(--ink-text-secondary);
  outline-offset: 1px;
}

.ink-mode-btn.is-active {
  border-color: var(--ink-text);
  background: var(--ink-text);
  color: var(--ink-surface);
}

.icon-spin {
  animation: proof-spin 900ms linear infinite;
}

@keyframes proof-spin {
  to {
    transform: rotate(360deg);
  }
}

@media (prefers-reduced-motion: reduce) {
  .icon-spin {
    animation: none;
  }

  .proof-row,
  .stat-pill,
  .emotion-chip,
  .batch-chip,
  .take-row {
    transition: none;
  }
}
</style>
