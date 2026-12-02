<script setup lang="ts">
import { computed, onBeforeUnmount, ref, watch } from "vue";

import { apiFetchBlobUrl, type ManifestSegment } from "../api/client";

const RATES: number[] = [1.0, 1.25, 1.5];

const props = defineProps<{
  bookHash: string;
  contentDigest: string;
  packVersion: number;
  segments: ManifestSegment[];
  currentIndex: number;
}>();

const emit = defineEmits<{
  "update:currentIndex": [index: number];
  playingChange: [playing: boolean];
}>();

const activeIndex = ref(clampIndex(props.currentIndex));
const playing = ref(false);
const autoContinue = ref(true);
const rate = ref(1.0);
const elapsed = ref(0);
const duration = ref(0);

let audio: HTMLAudioElement | null = null;
let loadedKey = "";
let pauseTimer: number | null = null;
let loadToken = 0;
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

const progressPercent = computed(() => {
  if (durationSeconds.value <= 0) {
    return 0;
  }
  return Math.min(100, Math.max(0, (elapsed.value / durationSeconds.value) * 100));
});

const elapsedLabel = computed(() => formatTime(elapsed.value));
const durationLabel = computed(() => formatTime(durationSeconds.value));
const rateLabel = computed(() => formatRate(rate.value));

const progressStyle = computed(() => ({
  width: `${progressPercent.value}%`,
}));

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
  if (playing.value === value) {
    return;
  }
  playing.value = value;
  emit("playingChange", value);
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

function preloadIndex(index: number): void {
  const segment = props.segments[index];
  if (!segment) {
    return;
  }
  void ensureBlobUrl(segment).catch(() => undefined);
}

function ensureAudio(): HTMLAudioElement {
  if (audio) {
    return audio;
  }
  const element = new Audio();
  element.preload = "auto";
  element.addEventListener("play", () => setPlaying(true));
  element.addEventListener("pause", () => setPlaying(false));
  element.addEventListener("ended", handleEnded);
  element.addEventListener("timeupdate", () => {
    elapsed.value = element.currentTime;
  });
  element.addEventListener("loadedmetadata", () => {
    if (Number.isFinite(element.duration)) {
      duration.value = element.duration;
    }
  });
  element.addEventListener("error", () => setPlaying(false));
  audio = element;
  return element;
}

function handleEnded(): void {
  setPlaying(false);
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
    const element = ensureAudio();
    loadedKey = cacheKey(segment.segmentId);
    element.src = url;
    element.playbackRate = rate.value;
    elapsed.value = 0;
    duration.value = segment.durationMs > 0 ? segment.durationMs / 1000 : 0;
    preloadIndex(target + 1);
    await element.play();
    if (token === loadToken) {
      setPlaying(true);
    }
  } catch {
    if (token === loadToken && !disposed) {
      setPlaying(false);
    }
  }
}

function pause(): void {
  clearPauseTimer();
  loadToken += 1;
  audio?.pause();
  setPlaying(false);
}

function togglePlay(): void {
  if (!props.segments.length) {
    return;
  }
  if (playing.value) {
    pause();
    return;
  }
  const segment = currentSegment.value;
  const element = audio;
  if (element && segment && loadedKey === cacheKey(segment.segmentId)) {
    clearPauseTimer();
    element.playbackRate = rate.value;
    if (element.ended) {
      element.currentTime = 0;
    }
    void element
      .play()
      .then(() => setPlaying(true))
      .catch(() => setPlaying(false));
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
  if (audio) {
    audio.playbackRate = rate.value;
  }
}

function toggleAutoContinue(): void {
  autoContinue.value = !autoContinue.value;
  if (!autoContinue.value) {
    clearPauseTimer();
  }
}

function onSeek(event: Event): void {
  const value = Number((event.target as HTMLInputElement).value);
  clearPauseTimer();
  elapsed.value = Number.isFinite(value) ? value : 0;
  if (audio && Number.isFinite(audio.duration) && audio.duration > 0) {
    audio.currentTime = Math.min(Math.max(elapsed.value, 0), audio.duration);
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
    audio?.pause();
    if (audio) {
      audio.removeAttribute("src");
    }
    loadedKey = "";
    elapsed.value = 0;
    duration.value = 0;
    setPlaying(false);
  }
}

function resetPlayback(): void {
  clearPauseTimer();
  loadToken += 1;
  if (audio) {
    audio.pause();
    audio.removeAttribute("src");
  }
  loadedKey = "";
  elapsed.value = 0;
  duration.value = 0;
  setPlaying(false);
  revokeAll();
  activeIndex.value = clampIndex(props.currentIndex);
}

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

onBeforeUnmount(() => {
  disposed = true;
  clearPauseTimer();
  loadToken += 1;
  if (audio) {
    audio.pause();
    audio.removeAttribute("src");
    audio = null;
  }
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
    class="flex h-[52px] w-full items-center gap-3 border-t border-ink-line bg-ink-subtle px-4 text-ink-text"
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
        <svg viewBox="0 0 24 24" fill="none" aria-hidden="true">
          <path d="M6 5v14" stroke="currentColor" stroke-width="1.6" stroke-linecap="round" />
          <path d="M18 5.5l-8 6.5 8 6.5z" fill="currentColor" />
        </svg>
      </button>
      <button
        type="button"
        class="ink-media-btn ink-media-btn-primary"
        :aria-label="playing ? '暂停' : '播放'"
        :title="playing ? '暂停' : '播放'"
        :disabled="!segments.length"
        @click="togglePlay"
      >
        <svg v-if="playing" viewBox="0 0 24 24" fill="currentColor" aria-hidden="true">
          <path d="M8 5h3v14H8zM13 5h3v14h-3z" />
        </svg>
        <svg v-else viewBox="0 0 24 24" fill="currentColor" aria-hidden="true">
          <path d="M7 4.5l13 7.5-13 7.5z" />
        </svg>
      </button>
      <button
        type="button"
        class="ink-media-btn"
        aria-label="下一句"
        title="下一句"
        :disabled="activeIndex + 1 >= segments.length"
        @click="next"
      >
        <svg viewBox="0 0 24 24" fill="none" aria-hidden="true">
          <path d="M18 5v14" stroke="currentColor" stroke-width="1.6" stroke-linecap="round" />
          <path d="M6 5.5l8 6.5-8 6.5z" fill="currentColor" />
        </svg>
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
      <div class="relative flex min-w-0 flex-1 items-center">
        <div
          class="pointer-events-none absolute inset-x-0 top-1/2 h-[2px] -translate-y-1/2 rounded-full bg-ink-line"
          aria-hidden="true"
        ></div>
        <div
          class="pointer-events-none absolute left-0 top-1/2 h-[2px] -translate-y-1/2 rounded-full bg-ink-text"
          :style="progressStyle"
          aria-hidden="true"
        ></div>
        <input
          class="ink-scrubber relative z-10 w-full min-w-0"
          type="range"
          min="0"
          :max="durationSeconds || 0"
          step="0.01"
          :value="elapsed"
          :disabled="!currentSegment"
          aria-label="播放进度"
          @input="onSeek"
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
      {{ rateLabel }}
    </button>
    <button
      type="button"
      class="ink-chip-btn shrink-0"
      :class="{ 'is-on': autoContinue }"
      :aria-pressed="autoContinue"
      title="连播"
      @click="toggleAutoContinue"
    >
      连播
    </button>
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

.ink-media-btn svg {
  display: block;
  width: 16px;
  height: 16px;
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

.ink-scrubber {
  height: 14px;
  padding: 0;
  border: 0;
  background: transparent;
  outline: none;
  cursor: pointer;
  -webkit-appearance: none;
  appearance: none;
}

.ink-scrubber:focus-visible {
  outline: 1px solid var(--ink-text-secondary);
  outline-offset: 4px;
}

.ink-scrubber:disabled {
  cursor: default;
  opacity: 0.5;
}

.ink-scrubber::-webkit-slider-runnable-track {
  height: 2px;
  background: transparent;
}

.ink-scrubber::-webkit-slider-thumb {
  width: 10px;
  height: 10px;
  margin-top: -4px;
  border: 0;
  border-radius: 50%;
  background: var(--ink-text);
  -webkit-appearance: none;
  appearance: none;
}

.ink-scrubber::-moz-range-track {
  height: 2px;
  background: transparent;
}

.ink-scrubber::-moz-range-thumb {
  width: 10px;
  height: 10px;
  border: 0;
  border-radius: 50%;
  background: var(--ink-text);
}

.ink-chip-btn {
  display: inline-flex;
  align-items: center;
  justify-content: center;
  min-width: 44px;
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

.ink-chip-btn.is-on {
  border-color: var(--ink-text);
  background: var(--ink-chip);
  color: var(--ink-text);
}
</style>
