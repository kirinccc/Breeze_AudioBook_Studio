<script setup lang="ts">
import {
  computed,
  nextTick,
  onBeforeUnmount,
  onMounted,
  reactive,
  ref,
  watch,
} from "vue";

import {
  ApiError,
  api,
  type BookSummary,
  type ChapterManifest,
  type ChapterStatus,
  type ManifestSegment,
  type SegmentRegenRequest,
  type VoiceProfile,
} from "../api/client";
import AudioBar from "../components/AudioBar.vue";
import { appStore, pushToast, refreshTasks } from "../stores/appStore";

type FilterMode = "all" | "warn" | "dialogue";

interface FilterChip {
  value: FilterMode;
  label: string;
  count: number;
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

const VOCAL_TAGS: readonly string[] = ["[笑]", "[叹气]", "[咳嗽]", "[清嗓子]"];
const VOCAL_TAG_SPLIT_RE = /(\[笑\]|\[叹气\]|\[咳嗽\]|\[清嗓子\])/g;

const books = ref<BookSummary[]>([]);
const chapters = ref<ChapterStatus[]>([]);
const manifest = ref<ChapterManifest | null>(null);
const voices = ref<VoiceProfile[]>([]);

const bookHash = ref(appStore.selectedBookHash);
const contentDigest = ref(appStore.selectedContentDigest);

const filter = ref<FilterMode>("all");
const batchMode = ref(false);
const batchSpeaker = ref("");
const batchVoiceId = ref("");
const batchBusy = ref(false);
const selectedIds = ref<Set<string>>(new Set());

const currentIndex = ref(0);
const selectedIndex = ref<number | null>(null);
const regenerating = ref(false);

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
});

let chapterToken = 0;
let manifestToken = 0;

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

const filterChips = computed<FilterChip[]>(() => [
  { value: "all", label: "全部", count: segments.value.length },
  {
    value: "warn",
    label: "仅看告警",
    count: segments.value.filter((segment) => hasWarning(segment)).length,
  },
  {
    value: "dialogue",
    label: "仅看对白",
    count: segments.value.filter((segment) => segment.isDialogue).length,
  },
]);

const visibleSegments = computed<SegmentRow[]>(() =>
  segments.value
    .map((segment, index) => ({ segment, index }))
    .filter(({ segment }) => {
      if (filter.value === "warn") {
        return hasWarning(segment);
      }
      if (filter.value === "dialogue") {
        return Boolean(segment.isDialogue);
      }
      return true;
    }),
);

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

function chapterLabel(chapter: ChapterStatus): string {
  const prefix = `第 ${chapter.chapterIndex} 章`;
  const title = chapter.chapterTitle || chapter.chapterUrl || "未命名章节";
  return `${prefix} · ${title}`;
}

function syncDraft(segment: ManifestSegment): void {
  draft.ttsText = segment.ttsText || segment.text || "";
  draft.speaker = String(segment.speaker ?? "");
  draft.voiceId = String(segment.voiceId ?? "");
  draft.emotion = String(segment.emotion ?? "");
  const seed = Number(segment.seed);
  draft.seed = Number.isFinite(seed) ? seed : 0;
}

async function loadVoices(): Promise<void> {
  try {
    const response = await api.v1.listVoices({ page_size: 200 });
    voices.value = response.voices ?? [];
  } catch {
    voices.value = [];
  }
}

async function loadBooks(): Promise<void> {
  booksLoading.value = true;
  try {
    const response = await api.studio.listBooks();
    books.value = response.books ?? [];
  } catch (error) {
    pushToast(`读取书目失败：${failureText(error)}`, "err");
  } finally {
    booksLoading.value = false;
  }

  if (!books.value.length) {
    bookHash.value = "";
    contentDigest.value = "";
    chapters.value = [];
    manifest.value = null;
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

function onBookChange(): void {
  appStore.selectedBookHash = bookHash.value;
  appStore.selectedContentDigest = "";
  contentDigest.value = "";
  manifest.value = null;
  void loadChapters();
}

function onChapterChange(): void {
  appStore.selectedContentDigest = contentDigest.value;
  void loadManifest();
}

function selectRow(index: number): void {
  selectedIndex.value = index;
  currentIndex.value = index;
}

function playRow(index: number): void {
  selectedIndex.value = index;
  currentIndex.value = index;
  audioBarRef.value?.playIndex(index);
}

function closeInspector(): void {
  selectedIndex.value = null;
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

async function batchRegenerate(): Promise<void> {
  if (
    !bookHash.value ||
    !contentDigest.value ||
    !selectedIds.value.size ||
    batchBusy.value
  ) {
    return;
  }
  batchBusy.value = true;
  try {
    const task = await api.desktop.batchRegen(
      bookHash.value,
      contentDigest.value,
      {
        segmentIds: Array.from(selectedIds.value),
        speaker: batchSpeaker.value.trim() || undefined,
        voiceId: batchVoiceId.value || undefined,
      },
    );
    pushToast(`批量重生成任务已创建（${task.task_id}）`, "ok");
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
    };
    const response = await api.studio.regenerateSegment(
      bookHash.value,
      contentDigest.value,
      segment.segmentId,
      payload,
    );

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
    }
    syncDraft(response.segment);

    await nextTick();
    audioBarRef.value?.invalidateSegment(response.segment.segmentId);

    const index =
      manifest.value?.segments.findIndex(
        (item) => item.segmentId === response.segment.segmentId,
      ) ?? -1;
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
  selectedIndex.value = index;
  currentIndex.value = index;
  audioBarRef.value?.playIndex(index);
}

function onKeydown(event: KeyboardEvent): void {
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

  if (event.key === " ") {
    event.preventDefault();
    audioBarRef.value?.togglePlay();
    return;
  }
  if (event.key === "ArrowUp") {
    event.preventDefault();
    audioBarRef.value?.prev();
    return;
  }
  if (event.key === "ArrowDown") {
    event.preventDefault();
    audioBarRef.value?.next();
    return;
  }
  if (event.key === "n" || event.key === "N") {
    const index = nextWarningIndex();
    if (index >= 0) {
      jumpToIndex(index);
    }
    return;
  }
  if (event.key === "r" || event.key === "R") {
    if (!regenerating.value) {
      void regenerateSelected();
    }
  }
}

watch(selectedSegment, (segment) => {
  if (segment) {
    syncDraft(segment);
  }
});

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
  (value) => {
    if (!value || value === bookHash.value) {
      return;
    }
    if (!books.value.some((book) => book.bookHash === value)) {
      return;
    }
    bookHash.value = value;
    contentDigest.value = "";
    manifest.value = null;
    void loadChapters();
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
    contentDigest.value = value;
    void loadManifest();
  },
);

onMounted(() => {
  window.addEventListener("keydown", onKeydown);
  void (async () => {
    await loadVoices();
    await loadBooks();
  })();
});

onBeforeUnmount(() => {
  window.removeEventListener("keydown", onKeydown);
});
</script>

<template>
  <section class="flex h-full min-h-0 flex-col bg-ink-bg text-ink-text">
    <header class="border-b border-ink-line bg-ink-surface px-4 py-2.5">
      <div class="flex flex-wrap items-center gap-2.5">
        <h2 class="font-serif-book shrink-0 text-sm">精修台</h2>

        <div class="flex min-w-0 items-center gap-1.5">
          <label class="shrink-0 text-[11px] text-ink-secondary" for="proof-book">
            书目
          </label>
          <select
            id="proof-book"
            v-model="bookHash"
            class="ink-input w-[170px] py-1 text-xs"
            :disabled="booksLoading || !books.length"
            @change="onBookChange"
          >
            <option v-if="!books.length" value="" disabled>
              {{ booksLoading ? "读取中…" : "暂无书目" }}
            </option>
            <option
              v-for="book in books"
              :key="book.bookHash"
              :value="book.bookHash"
            >
              {{ book.bookTitle || book.bookUrl }}
            </option>
          </select>
        </div>

        <div class="flex min-w-0 items-center gap-1.5">
          <label
            class="shrink-0 text-[11px] text-ink-secondary"
            for="proof-chapter"
          >
            章节
          </label>
          <select
            id="proof-chapter"
            v-model="contentDigest"
            class="ink-input w-[230px] py-1 text-xs"
            :disabled="chaptersLoading || !chapters.length"
            @change="onChapterChange"
          >
            <option v-if="!chapters.length" value="" disabled>
              {{ chaptersLoading ? "读取中…" : "暂无章节" }}
            </option>
            <option
              v-for="chapter in chapters"
              :key="chapter.contentDigest"
              :value="chapter.contentDigest"
            >
              {{ chapterLabel(chapter) }}
            </option>
          </select>
        </div>

        <div class="ml-auto flex flex-wrap items-center gap-1.5">
          <button
            v-for="chip in filterChips"
            :key="chip.value"
            type="button"
            class="rounded-full border px-2.5 py-1 text-[11px] transition-colors"
            :class="
              filter === chip.value
                ? 'border-ink-text bg-ink-chip text-ink-text'
                : 'border-ink-line text-ink-secondary hover:text-ink-text'
            "
            :aria-pressed="filter === chip.value"
            @click="filter = chip.value"
          >
            {{ chip.label }} {{ chip.count }}
          </button>
          <button
            type="button"
            class="ink-btn px-2.5 py-1 text-xs"
            :class="{ 'border-ink-text bg-ink-chip': batchMode }"
            :aria-pressed="batchMode"
            @click="toggleBatchMode"
          >
            {{ batchMode ? "退出多选" : "批量多选" }}
          </button>
        </div>
      </div>
    </header>

    <div
      v-if="batchMode"
      class="flex flex-wrap items-center gap-2 border-b border-ink-line bg-ink-subtle px-4 py-2"
    >
      <span class="font-mono-num text-xs text-ink-secondary">
        已选 {{ selectedIds.size }} 句
      </span>
      <input
        v-model="batchSpeaker"
        type="text"
        class="ink-input w-[150px] py-1 text-xs"
        placeholder="角色名（可选）"
        aria-label="批量角色名"
      />
      <select
        v-model="batchVoiceId"
        class="ink-input w-[180px] py-1 text-xs"
        aria-label="批量音色"
      >
        <option value="">沿用原音色</option>
        <option v-for="voice in voices" :key="voice.voice_id" :value="voice.voice_id">
          {{ voice.name }}
        </option>
      </select>
      <button
        type="button"
        class="ink-btn ink-btn-solid px-3 py-1 text-xs"
        :disabled="!selectedIds.size || batchBusy"
        @click="batchRegenerate"
      >
        {{ batchBusy ? "提交中…" : "批量重生成" }}
      </button>
      <span
        v-if="currentChapter"
        class="font-mono-num ml-auto text-[11px] text-ink-tertiary"
      >
        {{ currentChapter.chapterTitle }} · 告警
        {{ currentChapter.warnCount }}
      </span>
    </div>

    <div class="flex min-h-0 flex-1">
      <div class="min-w-0 flex-1 overflow-y-auto">
        <p
          v-if="manifestLoading"
          class="font-serif-book px-4 py-16 text-center text-sm text-ink-secondary"
        >
          正在载入分句…
        </p>
        <div
          v-else-if="!segments.length"
          class="flex h-full flex-col items-center justify-center px-6 py-16 text-center"
        >
          <p class="font-serif-book text-lg">本章尚无分句</p>
          <p class="mt-2 max-w-md text-sm leading-relaxed text-ink-secondary">
            请先在书架中完成本章合成，或从上方切换到其他章节。
          </p>
        </div>
        <p
          v-else-if="!visibleSegments.length"
          class="font-serif-book px-4 py-16 text-center text-sm text-ink-secondary"
        >
          没有符合当前筛选条件的句子。
        </p>
        <div v-else class="py-1">
          <div
            v-for="row in visibleSegments"
            :key="row.segment.segmentId"
            :ref="(element) => setRowRef(row.index, element)"
            class="flex cursor-pointer items-start gap-2.5 px-3 py-2.5 transition-colors"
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
              class="font-mono-num mt-0.5 w-8 shrink-0 text-[11px] tabular-nums text-ink-tertiary"
            >
              {{ formatIndex(row.index) }}
            </span>
            <span
              class="mt-0.5 shrink-0 rounded-full px-2 py-0.5 text-[10px] leading-tight"
              :class="
                isNarrator(row.segment)
                  ? 'border border-dashed border-ink-line text-ink-secondary'
                  : 'border border-ink-line bg-ink-chip text-ink-text'
              "
            >
              {{ speakerLabel(row.segment) }}
            </span>
            <p class="font-serif-book min-w-0 flex-1 text-sm leading-relaxed">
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
            <div class="mt-0.5 flex shrink-0 items-center gap-1.5">
              <span class="font-mono-num text-[11px] tabular-nums text-ink-secondary">
                {{ formatDuration(row.segment.durationMs) }}
              </span>
              <span
                v-for="badge in qualityBadges(row.segment)"
                :key="badge.label"
                class="rounded-sm border border-ink-line px-1 py-0.5 text-[10px] leading-none text-ink-warn"
                :title="badge.title"
              >
                {{ badge.label }}
              </span>
            </div>
          </div>
        </div>
      </div>

      <aside
        v-if="selectedSegment"
        class="flex w-[320px] shrink-0 flex-col overflow-y-auto border-l border-ink-line bg-ink-surface"
      >
        <div
          class="flex shrink-0 items-center justify-between gap-2 border-b border-ink-line px-3 py-2"
        >
          <span
            class="font-mono-num min-w-0 truncate text-[11px] text-ink-secondary"
            :title="selectedSegment.segmentId"
          >
            {{ selectedSegment.segmentId }}
          </span>
          <button
            type="button"
            class="ink-btn shrink-0 px-2 py-0.5 text-xs"
            aria-label="关闭精修面板"
            @click="closeInspector"
          >
            ×
          </button>
        </div>

        <div class="flex flex-col gap-3 p-3">
          <div>
            <span class="mb-1 block text-[11px] text-ink-secondary">原文</span>
            <div
              class="ink-input font-serif-book whitespace-pre-wrap text-xs leading-relaxed"
            >
              {{ selectedSegment.text }}
            </div>
            <p class="mt-1 text-[10px] leading-relaxed text-ink-tertiary">
              原文只读（保护 UTF-16 翻页对齐）
            </p>
          </div>

          <div>
            <label
              class="mb-1 block text-[11px] text-ink-secondary"
              for="proof-tts-text"
            >
              朗读文本
            </label>
            <textarea
              id="proof-tts-text"
              ref="ttsTextarea"
              v-model="draft.ttsText"
              rows="5"
              class="ink-input font-serif-book resize-y text-xs leading-relaxed"
            ></textarea>
            <div class="mt-1.5 flex flex-wrap gap-1">
              <button
                v-for="tag in VOCAL_TAGS"
                :key="tag"
                type="button"
                class="rounded-sm border border-ink-line px-1.5 py-0.5 text-[10px] text-ink-secondary transition-colors hover:border-ink-text hover:text-ink-text"
                @click="insertTag(tag)"
              >
                {{ tag }}
              </button>
            </div>
          </div>

          <div class="grid grid-cols-2 gap-2">
            <div>
              <label
                class="mb-1 block text-[11px] text-ink-secondary"
                for="proof-speaker"
              >
                角色
              </label>
              <input
                id="proof-speaker"
                v-model="draft.speaker"
                type="text"
                class="ink-input py-1 text-xs"
              />
            </div>
            <div>
              <label
                class="mb-1 block text-[11px] text-ink-secondary"
                for="proof-voice"
              >
                音色
              </label>
              <select
                id="proof-voice"
                v-model="draft.voiceId"
                class="ink-input py-1 text-xs"
              >
                <option value="">沿用默认</option>
                <option
                  v-for="voice in voices"
                  :key="voice.voice_id"
                  :value="voice.voice_id"
                >
                  {{ voice.name }}
                </option>
              </select>
            </div>
          </div>

          <div>
            <label
              class="mb-1 block text-[11px] text-ink-secondary"
              for="proof-emotion"
            >
              情绪指令
            </label>
            <input
              id="proof-emotion"
              v-model="draft.emotion"
              type="text"
              class="ink-input py-1 text-xs"
              placeholder="例如：克制的悲伤"
            />
          </div>

          <div>
            <label
              class="mb-1 block text-[11px] text-ink-secondary"
              for="proof-seed"
            >
              随机种子
            </label>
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

          <button
            type="button"
            class="ink-btn ink-btn-solid w-full"
            :disabled="regenerating || !selectedSegment"
            @click="regenerateSelected"
          >
            {{ regenerating ? "重生成中…" : "重生成此句" }}
          </button>
          <p class="text-[10px] leading-relaxed text-ink-tertiary">
            生成后会刷新音频包版本并立即播放新音频。
          </p>
        </div>
      </aside>
    </div>

    <AudioBar
      ref="audioBarRef"
      v-model:current-index="currentIndex"
      :book-hash="bookHash"
      :content-digest="contentDigest"
      :pack-version="packVersion"
      :segments="segments"
    />
  </section>
</template>
