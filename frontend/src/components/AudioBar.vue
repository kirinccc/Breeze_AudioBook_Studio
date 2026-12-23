<script setup lang="ts">
import {
  computed,
  onActivated,
  onBeforeUnmount,
  onDeactivated,
  ref,
  watch,
} from "vue";
import {
  Pause,
  Play,
  Repeat,
  SkipBack,
  SkipForward,
  Volume2,
} from "lucide-vue-next";

import { apiFetchBlobUrl, type ManifestSegment } from "../api/client";
import {
  extractWaveformPeaks,
  pauseOwner,
  playExclusive,
  seekOwner,
  setOwnerRate,
} from "../utils/audioHub";
import WaveformCanvas from "./studio/WaveformCanvas.vue";

const RATES: number[] = [1.0, 1.25, 1.5];
const PLAY_MODE_STORAGE_KEY = "inkpaper.proofing.playMode";
const OWNER_ID = "proofing-audiobar";

export type AudioPlayMode = "single" | "continuous";

function loadStoredPlayMode(): AudioPlayMode {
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

const props = defineProps<{
  bookHash: string;
  contentDigest: string;
  packVersion: number;
  segments: ManifestSegment[];
  currentIndex: number;
  playMode?: AudioPlayMode;
}>();

const emit = defineEmits<{
  "update:currentIndex": [index: number];
  "update:playMode": [mode: AudioPlayMode];
  playingChange: [playing: boolean];
  playingSegmentChange: [segmentId: string | null];
}>();

const activeIndex = ref(clampIndex(props.currentIndex));
const playing = ref(false);
const internalPlayMode = ref<AudioPlayMode>(
  props.playMode ?? loadStoredPlayMode(),
);
const currentPlayMode = computed<AudioPlayMode>(
  () => props.playMode ?? internalPlayMode.value,
);
const autoContinue = computed(() => currentPlayMode.value === "continuous");
const rate = ref(1.0);
const elapsed = ref(0);
const duration = ref(0);
const peaks = ref<number[]>([]);

let loadedKey = "";
let loadedSegmentId = "";
let pauseTimer: number | null = null;
let loadToken = 0;
let waveToken = 0;
let pendingSeekSeconds: number | null = null;
let disposed = false;

const blobUrls = new Map<string, string>();
const pendingUrls = new Map<string, Promise<string>>();

const currentSegment = computed<ManifestSegment | null>(
  () => props.segments[activeIndex.value] ?? null,
);

const speakerLabel = computed(() => {
  const segment = currentSegment.value;
  if (!segment) {
    return "—";
  }
  const speaker = String(segment.speaker ?? "").trim();
  if (speaker) {
    return speaker;
  }
  return segment.isDialogue ? "对白" : "旁白";
});

const durationSeconds = computed(() => {
  if (duration.value > 0) {
    return duration.value;
  }
  const fallbackMs = currentSegment.value?.durationMs ?? 0;
  return fallbackMs > 0 ? fallbackMs / 1000 : 0;
});

const progress = computed(() => {
  if (durationSeconds.value <= 0) {
    return 0;
  }
  return Math.min(
    1,
    Math.max(0, elapsed.value / durationSeconds.value),
  );
});

const pauseTailRatio = computed(() => {
  const segment = currentSegment.value;
  if (!segment) {
    return 0;
  }
  const pauseMs = Math.max(0, Number(segment.pauseAfterMs) || 0);
  const durationMs = Math.max(0, Number(segment.durationMs) || 0);
  const total = durationMs + pauseMs;
  return total > 0 ? Math.min(1, Math.max(0, pauseMs / total)) : 0;
});

const elapsedLabel = computed(() => formatTime(elapsed.value));
const durationLabel = computed(() => formatTime(durationSeconds.value));
const rateLabel = computed(() => formatRate(rate.value));

function clampIndex(index: number): number {
  const last = Math.max(0, props.segments.length - 1);
  const value = Number.isFinite(index) ? Math.trunc(index) : 0;
  return Math.min(Math.max(0, value), last);
}

function cacheKey(segmentId: string): string {
  const { bookHash, contentDigest, packVersion } = props;
  return `${bookHash}:${contentDigest}:${segmentId}:v${packVersion}`;
}

function segmentUrl(segment: ManifestSegment): string {
  const { bookHash, contentDigest, packVersion } = props;
  const base = `/api/studio/packs/${encodeURIComponent(
    bookHash,
  )}/${encodeURIComponent(contentDigest)}/segments/${encodeURIComponent(
    segment.segmentId,
  )}.opus`;
  return `${base}?v=${packVersion}`;
}

function formatTime(seconds: number): string {
  if (!Number.isFinite(seconds) || seconds <= 0) {
    return "0:00";
  }
  const total = Math.round(seconds);
  const minutes = Math.floor(total / 60);
  const rest = total % 60;
  return `${minutes}:${String(rest).padStart(2, "0")}`;
}

function formatRate(value: number): string {
  return `${value.toFixed(2).replace(/0$/, "")}x`;
}

function setPlaying(value: boolean): void {
  const activeId = value && loadedSegmentId ? loadedSegmentId : null;
  if (playing.value !== value) {
    playing.value = value;
    emit("playingChange", value);
  }
  emit("playingSegmentChange", activeId);
}

function clearPauseTimer(): void {
  if (pauseTimer !== null) {
    window.clearTimeout(pauseTimer);
    pauseTimer = null;
  }
}

function revokeAll(): void {
  for (const url of blobUrls.values()) {
    URL.revokeObjectURL(url);
  }
  blobUrls.clear();
  pendingUrls.clear();
}

async function ensureBlobUrl(segment: ManifestSegment): Promise<string> {
  const key = cacheKey(segment.segmentId);
  const cached = blobUrls.get(key);
  if (cached) {
    return cached;
  }
  const pending = pendingUrls.get(key);
  if (pending) {
    return pending;
  }
  const task = apiFetchBlobUrl(segmentUrl(segment))
    .then((url) => {
      if (pendingUrls.get(key) !== task) {
        URL.revokeObjectURL(url);
        throw new Error("segment cache invalidated");
      }
      blobUrls.set(key, url);
      return url;
    })
    .finally(() => {
      if (pendingUrls.get(key) === task) {
        pendingUrls.delete(key);
      }
    });
  pendingUrls.set(key, task);
  return task;
}

async function refreshWaveform(segment: ManifestSegment): Promise<void> {
  const token = ++waveToken;
  const key = cacheKey(segment.segmentId);
  try {
    const url = await ensureBlobUrl(segment);
    const values = await extractWaveformPeaks(key, url, 64);
    if (token !== waveToken || disposed) {
      return;
    }
    peaks.value = values;
  } catch {
    if (token === waveToken) {
      peaks.value = [];
    }
  }
}

function preloadIndex(index: number): void {
  const segment = props.segments[index];
  if (!segment) {
    return;
  }
  void ensureBlobUrl(segment)
    .then((url) => extractWaveformPeaks(cacheKey(segment.segmentId), url, 64))
    .catch(() => undefined);
}

function playbackCallbacks() {
  return {
    onPlay: () => setPlaying(true),
    onPause: () => setPlaying(false),
    onEnded: handleEnded,
    onTimeUpdate: (currentTime: number, total: number) => {
      elapsed.value = currentTime;
      if (Number.isFinite(total) && total > 0) {
        duration.value = total;
      }
    },
    onError: () => setPlaying(false),
  };
}

function handleEnded(): void {
  setPlaying(false);
  elapsed.value = durationSeconds.value;
  const segment = currentSegment.value;
  const nextIndex = activeIndex.value + 1;
  if (!autoContinue.value || nextIndex >= props.segments.length) {
    return;
  }
  clearPauseTimer();
  const delay = Math.max(
    0,
    Math.round((segment?.pauseAfterMs ?? 0) / rate.value),
  );
  pauseTimer = window.setTimeout(() => {
    pauseTimer = null;
    void playIndex(nextIndex);
  }, delay);
}

async function startPlayback(
  segment: ManifestSegment,
  url: string,
  token: number,
): Promise<void> {
  if (token !== loadToken || disposed) {
    return;
  }
  const key = cacheKey(segment.segmentId);
  if (loadedKey !== key) {
    elapsed.value = 0;
    duration.value = segment.durationMs > 0 ? segment.durationMs / 1000 : 0;
  }
  loadedKey = key;
  loadedSegmentId = segment.segmentId;
  await playExclusive(OWNER_ID, url, rate.value, playbackCallbacks());
  if (pendingSeekSeconds !== null) {
    const target = pendingSeekSeconds;
    pendingSeekSeconds = null;
    seekOwner(OWNER_ID, target);
    elapsed.value = target;
  }
}

async function playIndex(index: number): Promise<void> {
  const target = clampIndex(index);
  const segment = props.segments[target];
  if (!segment) {
    return;
  }
  clearPauseTimer();
  if (target !== activeIndex.value) {
    activeIndex.value = target;
  }
  emit("update:currentIndex", target);
  const token = ++loadToken;
  try {
    const url = await ensureBlobUrl(segment);
    if (token !== loadToken || disposed) {
      return;
    }
    void refreshWaveform(segment);
    preloadIndex(target + 1);
    await startPlayback(segment, url, token);
  } catch {
    if (token === loadToken && !disposed) {
      setPlaying(false);
    }
  }
}

function pause(): void {
  clearPauseTimer();
  loadToken += 1;
  pauseOwner(OWNER_ID);
  setPlaying(false);
}

async function togglePlay(): Promise<void> {
  if (!props.segments.length) {
    return;
  }
  const segment = currentSegment.value;
  if (!segment) {
    return;
  }
  if (playing.value) {
    pause();
    return;
  }
  if (loadedKey === cacheKey(segment.segmentId)) {
    clearPauseTimer();
    const token = ++loadToken;
    try {
      const url = await ensureBlobUrl(segment);
      await startPlayback(segment, url, token);
    } catch {
      if (token === loadToken) {
        setPlaying(false);
      }
    }
    return;
  }
  void playIndex(activeIndex.value);
}

function prev(): void {
  if (!props.segments.length) {
    return;
  }
  const target = activeIndex.value > 0 ? activeIndex.value - 1 : 0;
  void playIndex(target);
}

function next(): void {
  if (activeIndex.value + 1 >= props.segments.length) {
    return;
  }
  void playIndex(activeIndex.value + 1);
}

function cycleRate(): void {
  const index = RATES.indexOf(rate.value);
  rate.value = RATES[(index + 1) % RATES.length];
  setOwnerRate(OWNER_ID, rate.value);
}

function setPlayMode(mode: AudioPlayMode): void {
  internalPlayMode.value = mode;
  emit("update:playMode", mode);
  try {
    window.localStorage.setItem(PLAY_MODE_STORAGE_KEY, mode);
  } catch {
    // ignore storage errors
  }
  if (mode === "single") {
    clearPauseTimer();
  }
}

function onSeek(ratio: number): void {
  if (!Number.isFinite(ratio)) {
    return;
  }
  const clamped = Math.min(1, Math.max(0, ratio));
  const seconds = clamped * durationSeconds.value;
  clearPauseTimer();
  elapsed.value = seconds;
  if (loadedKey === cacheKey(loadedSegmentId)) {
    pendingSeekSeconds = null;
    seekOwner(OWNER_ID, seconds);
  } else {
    pendingSeekSeconds = seconds;
  }
}

function invalidateSegment(segmentId: string): void {
  const key = cacheKey(segmentId);
  const url = blobUrls.get(key);
  if (url) {
    URL.revokeObjectURL(url);
    blobUrls.delete(key);
  }
  pendingUrls.delete(key);
  if (loadedKey === key) {
    clearPauseTimer();
    loadToken += 1;
    waveToken += 1;
    pendingSeekSeconds = null;
    pauseOwner(OWNER_ID);
    loadedKey = "";
    loadedSegmentId = "";
    elapsed.value = 0;
    duration.value = 0;
    peaks.value = [];
    setPlaying(false);
  }
}

function resetPlayback(): void {
  clearPauseTimer();
  loadToken += 1;
  waveToken += 1;
  pendingSeekSeconds = null;
  pauseOwner(OWNER_ID);
  loadedKey = "";
  loadedSegmentId = "";
  elapsed.value = 0;
  duration.value = 0;
  peaks.value = [];
  setPlaying(false);
  revokeAll();
  activeIndex.value = clampIndex(props.currentIndex);
}

watch(
  () => props.playMode,
  (mode) => {
    if (mode === "single" || mode === "continuous") {
      internalPlayMode.value = mode;
      if (mode === "single") {
        clearPauseTimer();
      }
    }
  },
);

watch(
  () => [props.bookHash, props.contentDigest, props.packVersion] as const,
  () => resetPlayback(),
);

watch(
  () => props.currentIndex,
  (value) => {
    const target = clampIndex(value);
    if (target !== activeIndex.value) {
      activeIndex.value = target;
    }
  },
);

watch(
  () => props.segments.length,
  () => {
    const target = clampIndex(activeIndex.value);
    if (target !== activeIndex.value) {
      activeIndex.value = target;
    }
  },
);

watch(
  () => currentSegment.value?.segmentId ?? "",
  () => {
    peaks.value = [];
    pendingSeekSeconds = null;
    const segment = currentSegment.value;
    if (segment) {
      void refreshWaveform(segment);
    }
  },
  { immediate: true },
);

onDeactivated(() => {
  pause();
  waveToken += 1;
});

onActivated(() => {
  const segment = currentSegment.value;
  if (segment && peaks.value.length === 0) {
    void refreshWaveform(segment);
  }
});

onBeforeUnmount(() => {
  disposed = true;
  clearPauseTimer();
  loadToken += 1;
  waveToken += 1;
  pauseOwner(OWNER_ID);
  loadedKey = "";
  revokeAll();
});

defineExpose({
  togglePlay,
  playIndex,
  pause,
  prev,
  next,
  invalidateSegment,
});
</script>

<template>
  <div
    data-studio-audiobar
    class="flex h-[56px] w-full items-center gap-3 border-t border-ink-line bg-ink-subtle px-4 text-ink-text"
  >
    <div class="flex shrink-0 items-center gap-1">
      <button
        type="button"
        class="ink-media-btn"
        aria-label="上一句"
        title="上一句"
        :disabled="!segments.length"
        @click="prev"
      >
        <SkipBack :size="16" :stroke-width="1.75" aria-hidden="true" />
      </button>
      <button
        type="button"
        class="ink-media-btn ink-media-btn-primary"
        :aria-label="playing ? '暂停' : '播放'"
        :title="playing ? '暂停' : '播放'"
        :disabled="!segments.length"
        @click="togglePlay"
      >
        <Pause v-if="playing" :size="16" :stroke-width="1.75" aria-hidden="true" />
        <Play v-else :size="16" :stroke-width="1.75" aria-hidden="true" />
      </button>
      <button
        type="button"
        class="ink-media-btn"
        aria-label="下一句"
        title="下一句"
        :disabled="activeIndex + 1 >= segments.length"
        @click="next"
      >
        <SkipForward :size="16" :stroke-width="1.75" aria-hidden="true" />
      </button>
    </div>

    <span
      v-if="currentSegment"
      class="hidden shrink-0 items-center gap-1.5 rounded-full border border-ink-line bg-ink-chip px-2.5 py-0.5 text-xs text-ink-text sm:inline-flex"
    >
      <span class="ink-speaker-dot" aria-hidden="true" />
      <span class="max-w-[8rem] truncate">{{ speakerLabel }}</span>
    </span>

    <span
      class="font-mono-num shrink-0 text-[11px] tabular-nums text-ink-secondary"
    >
      第 {{ segments.length ? activeIndex + 1 : 0 }} 句 / 共 {{ segments.length }} 句
    </span>

    <div class="flex min-w-0 flex-1 items-center gap-2">
      <span
        class="font-mono-num w-9 shrink-0 text-right text-[11px] tabular-nums text-ink-secondary"
      >
        {{ elapsedLabel }}
      </span>
      <div class="relative min-w-0 flex-1">
        <WaveformCanvas
          :peaks="peaks"
          :progress="progress"
          :pause-tail-ratio="pauseTailRatio"
          :height="32"
          active-color="var(--ink-text)"
          @seek="onSeek"
        />
      </div>
      <span
        class="font-mono-num w-9 shrink-0 text-[11px] tabular-nums text-ink-secondary"
      >
        {{ durationLabel }}
      </span>
    </div>

    <button
      type="button"
      class="ink-chip-btn font-mono-num shrink-0"
      title="切换播放速度"
      @click="cycleRate"
    >
      <Volume2 :size="13" :stroke-width="1.75" aria-hidden="true" />
      <span>{{ rateLabel }}</span>
    </button>
    <div
      class="ink-mode-switch shrink-0"
      role="group"
      aria-label="播放模式"
    >
      <button
        type="button"
        class="ink-mode-btn"
        :class="{ 'is-active': !autoContinue }"
        :aria-pressed="!autoContinue"
        title="当前句播完后自动停止"
        @click="setPlayMode('single')"
      >
        播完即停
      </button>
      <button
        type="button"
        class="ink-mode-btn"
        :class="{ 'is-active': autoContinue }"
        :aria-pressed="autoContinue"
        title="播完当前句后自动接着播放下一句"
        @click="setPlayMode('continuous')"
      >
        <Repeat :size="12" :stroke-width="1.75" aria-hidden="true" />
        连播
      </button>
    </div>
  </div>
</template>

<style scoped>
.ink-media-btn {
  display: inline-flex;
  align-items: center;
  justify-content: center;
  width: 28px;
  height: 28px;
  padding: 0;
  border: 1px solid transparent;
  border-radius: 6px;
  background: transparent;
  color: var(--ink-text);
  cursor: pointer;
  transition:
    background-color 120ms ease,
    border-color 120ms ease,
    color 120ms ease;
}

.ink-media-btn:hover:not(:disabled) {
  border-color: var(--ink-line);
  background: var(--ink-chip);
}

.ink-media-btn:focus-visible {
  outline: 1px solid var(--ink-text-secondary);
  outline-offset: 2px;
}

.ink-media-btn:disabled {
  color: var(--ink-text-tertiary);
  cursor: not-allowed;
}

.ink-media-btn-primary {
  border-color: var(--ink-line);
  background: var(--ink-surface);
}

.ink-speaker-dot {
  display: inline-block;
  flex: none;
  width: 6px;
  height: 6px;
  border-radius: 50%;
  background: var(--ink-text-secondary);
}

.ink-chip-btn {
  display: inline-flex;
  align-items: center;
  justify-content: center;
  gap: 4px;
  min-width: 56px;
  height: 26px;
  padding: 0 8px;
  border: 1px solid var(--ink-line);
  border-radius: 999px;
  background: transparent;
  color: var(--ink-text-secondary);
  font: inherit;
  font-size: 11px;
  line-height: 1;
  cursor: pointer;
  transition:
    background-color 120ms ease,
    border-color 120ms ease,
    color 120ms ease;
}

.ink-chip-btn:hover {
  border-color: var(--ink-text-secondary);
  background: var(--ink-chip);
  color: var(--ink-text);
}

.ink-chip-btn:focus-visible {
  outline: 1px solid var(--ink-text-secondary);
  outline-offset: 2px;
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
  gap: 3px;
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
</style>
