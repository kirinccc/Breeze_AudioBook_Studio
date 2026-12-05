<script setup lang="ts">
import { computed, nextTick, onBeforeUnmount, ref, watch } from "vue";
import {
  Bookmark,
  Check,
  ChevronDown,
  LoaderCircle,
  Pause,
  Play,
  Search,
  Star,
} from "lucide-vue-next";

import { api, type VoiceProfile } from "../../api/client";
import { pauseOwner, playExclusive } from "../../utils/audioHub";

type GenderFilter = "all" | "male" | "female";
type AgeFilter = "all" | "child" | "teen" | "adult" | "middle" | "elder";

const props = withDefaults(
  defineProps<{
    modelValue: string;
    voices: VoiceProfile[];
    allowEmpty?: boolean;
    emptyLabel?: string;
    placeholder?: string;
    compact?: boolean;
    disabled?: boolean;
  }>(),
  {
    allowEmpty: false,
    emptyLabel: "不指定",
    placeholder: "选择音色",
    compact: false,
    disabled: false,
  },
);

const emit = defineEmits<{
  "update:modelValue": [value: string];
}>();

const GENDER_FILTERS: { value: GenderFilter; label: string }[] = [
  { value: "all", label: "全部" },
  { value: "male", label: "男" },
  { value: "female", label: "女" },
];

const AGE_FILTERS: { value: AgeFilter; label: string }[] = [
  { value: "all", label: "全" },
  { value: "child", label: "童" },
  { value: "teen", label: "青" },
  { value: "adult", label: "成" },
  { value: "middle", label: "中" },
  { value: "elder", label: "老" },
];

const rootRef = ref<HTMLDivElement | null>(null);
const triggerRef = ref<HTMLButtonElement | null>(null);
const panelRef = ref<HTMLDivElement | null>(null);
const searchRef = ref<HTMLInputElement | null>(null);

const open = ref(false);
const dropUp = ref(false);
const query = ref("");
const genderFilter = ref<GenderFilter>("all");
const ageFilter = ref<AgeFilter>("all");
const narratorOnly = ref(false);
const favoriteOnly = ref(false);

const previewVoiceId = ref<string | null>(null);
const previewPlaying = ref(false);
const previewLoading = ref(false);

const sampleUrls = new Map<string, string>();
const pendingSamples = new Map<string, Promise<string>>();
const ownerId = `voice-picker-${Math.random().toString(36).slice(2, 10)}`;

let disposed = false;
let playToken = 0;

const selectedVoice = computed<VoiceProfile | null>(
  () => props.voices.find((voice) => voice.voice_id === props.modelValue) ?? null,
);

const triggerLabel = computed(() => {
  if (selectedVoice.value) {
    return selectedVoice.value.name;
  }
  if (props.allowEmpty && props.emptyLabel) {
    return props.emptyLabel;
  }
  return props.modelValue || props.placeholder;
});

const filteredVoices = computed<VoiceProfile[]>(() => {
  const keyword = query.value.trim().toLocaleLowerCase();
  return props.voices.filter((voice) => {
    if (
      genderFilter.value !== "all" &&
      genderBucket(voice.gender) !== genderFilter.value
    ) {
      return false;
    }
    if (
      ageFilter.value !== "all" &&
      ageBucket(voice.age) !== ageFilter.value
    ) {
      return false;
    }
    if (narratorOnly.value && !voice.is_narrator) {
      return false;
    }
    if (favoriteOnly.value && !voice.favorite) {
      return false;
    }
    if (!keyword) {
      return true;
    }
    const haystack = [
      voice.name,
      voice.description,
      ...(voice.tags ?? []),
      ...(voice.timbre_tags ?? []),
      ...(voice.persona_tags ?? []),
      ...(voice.genres ?? []),
      voice.pack_name ?? "",
    ]
      .join(" ")
      .toLocaleLowerCase();
    return haystack.includes(keyword);
  });
});

function genderBucket(gender: string): "male" | "female" | "unknown" {
  const text = (gender ?? "").trim().toLocaleLowerCase();
  if (!text) {
    return "unknown";
  }
  if (text.includes("女") || text.startsWith("f")) {
    return "female";
  }
  if (text.includes("男") || text.startsWith("m")) {
    return "male";
  }
  return "unknown";
}

function genderLabel(gender: string): string {
  const bucket = genderBucket(gender);
  if (bucket === "male") {
    return "男";
  }
  if (bucket === "female") {
    return "女";
  }
  return "";
}

function ageBucket(age: string): AgeFilter {
  const text = (age ?? "").trim().toLocaleLowerCase();
  if (!text) {
    return "all";
  }
  if (/[童孩]|child|kid/.test(text)) {
    return "child";
  }
  if (/[少青]|teen|youth|young/.test(text)) {
    return "teen";
  }
  if (/中|middle|mid/.test(text)) {
    return "middle";
  }
  if (/老|elder|senior|old/.test(text)) {
    return "elder";
  }
  if (/成|adult/.test(text)) {
    return "adult";
  }
  return "all";
}

function ageLabel(age: string): string {
  switch (ageBucket(age)) {
    case "child":
      return "童";
    case "teen":
      return "青";
    case "adult":
      return "成";
    case "middle":
      return "中";
    case "elder":
      return "老";
    default:
      return "";
  }
}

function voiceAttrs(voice: VoiceProfile): string[] {
  const attrs: string[] = [];
  const pushAttr = (value: string | undefined): void => {
    const text = String(value ?? "").trim();
    if (text && !attrs.includes(text)) {
      attrs.push(text);
    }
  };
  pushAttr(genderLabel(voice.gender));
  pushAttr(ageLabel(voice.age));

  const genres = (voice.genres ?? [])
    .map((tag) => String(tag ?? "").trim())
    .filter(Boolean);
  const timbres = (voice.timbre_tags ?? [])
    .map((tag) => String(tag ?? "").trim())
    .filter(Boolean);
  pushAttr(genres[0]);
  pushAttr(timbres[0]);

  pushAttr(voice.category);

  for (const tag of [...genres.slice(1), ...timbres.slice(1), ...(voice.tags ?? [])]) {
    if (attrs.length >= 4) {
      break;
    }
    pushAttr(String(tag ?? ""));
  }
  return attrs;
}

function visibleAttrs(voice: VoiceProfile): string[] {
  return voiceAttrs(voice).slice(0, props.compact ? 2 : 4);
}

function openPanel(): void {
  if (props.disabled || open.value) {
    return;
  }
  open.value = true;
  query.value = "";
  void nextTick(() => {
    updatePlacement();
    searchRef.value?.focus();
  });
}

function closePanel(): void {
  if (!open.value) {
    return;
  }
  open.value = false;
  query.value = "";
  stopPreview();
}

function togglePanel(): void {
  if (open.value) {
    closePanel();
    return;
  }
  openPanel();
}

function choose(voiceId: string): void {
  if (props.disabled) {
    return;
  }
  emit("update:modelValue", voiceId);
  closePanel();
  triggerRef.value?.focus();
}

function stopPreview(): void {
  playToken += 1;
  pauseOwner(ownerId);
  previewPlaying.value = false;
  previewLoading.value = false;
  previewVoiceId.value = null;
}

function ensureSampleUrl(voiceId: string): Promise<string> {
  const cached = sampleUrls.get(voiceId);
  if (cached) {
    return Promise.resolve(cached);
  }
  const pending = pendingSamples.get(voiceId);
  if (pending) {
    return pending;
  }
  const task = api.desktop
    .fetchVoiceSampleBlobUrl(voiceId)
    .then((url) => {
      if (disposed) {
        URL.revokeObjectURL(url);
        throw new Error("voice picker disposed");
      }
      sampleUrls.set(voiceId, url);
      return url;
    })
    .finally(() => {
      if (pendingSamples.get(voiceId) === task) {
        pendingSamples.delete(voiceId);
      }
    });
  pendingSamples.set(voiceId, task);
  return task;
}

async function togglePreview(voice: VoiceProfile): Promise<void> {
  if (props.disabled) {
    return;
  }
  const voiceId = voice.voice_id;
  if (previewVoiceId.value === voiceId && previewLoading.value) {
    return;
  }
  if (previewVoiceId.value === voiceId && previewPlaying.value) {
    pauseOwner(ownerId);
    previewPlaying.value = false;
    return;
  }

  const token = ++playToken;
  previewVoiceId.value = voiceId;
  previewPlaying.value = false;
  previewLoading.value = !sampleUrls.has(voiceId);

  try {
    const url = await ensureSampleUrl(voiceId);
    if (disposed || token !== playToken) {
      return;
    }
    await playExclusive(ownerId, url, 1, {
      onPlay: () => {
        if (token === playToken) {
          previewLoading.value = false;
          previewPlaying.value = true;
        }
      },
      onPause: () => {
        if (token === playToken) {
          previewPlaying.value = false;
        }
      },
      onEnded: () => {
        if (token === playToken) {
          previewPlaying.value = false;
          previewVoiceId.value = null;
        }
      },
      onError: () => {
        if (token === playToken) {
          previewLoading.value = false;
          previewPlaying.value = false;
          previewVoiceId.value = null;
        }
      },
    });
    if (token === playToken && !disposed) {
      previewLoading.value = false;
    }
  } catch {
    if (token === playToken) {
      previewLoading.value = false;
      previewPlaying.value = false;
      previewVoiceId.value = null;
    }
  }
}

function isPreviewLoading(voiceId: string): boolean {
  return previewVoiceId.value === voiceId && previewLoading.value;
}

function isPreviewPlaying(voiceId: string): boolean {
  return previewVoiceId.value === voiceId && previewPlaying.value;
}

function stopEvent(event: Event): void {
  event.stopPropagation();
}

function updatePlacement(): void {
  const trigger = triggerRef.value;
  const panel = panelRef.value;
  if (!trigger || !panel || typeof window === "undefined") {
    return;
  }
  const rect = trigger.getBoundingClientRect();
  const panelHeight = panel.offsetHeight || 380;
  const spaceBelow = window.innerHeight - rect.bottom;
  const spaceAbove = rect.top;
  dropUp.value = spaceBelow < panelHeight + 12 && spaceAbove > spaceBelow;
}

function onDocumentPointerDown(event: PointerEvent): void {
  const root = rootRef.value;
  if (!root || !(event.target instanceof Node)) {
    return;
  }
  if (!root.contains(event.target)) {
    closePanel();
  }
}

function onViewportChange(): void {
  updatePlacement();
}

function onWrapperKeydown(event: KeyboardEvent): void {
  if (event.key === "Escape" && open.value) {
    event.preventDefault();
    closePanel();
    triggerRef.value?.focus();
  }
}

watch(open, (isOpen) => {
  if (typeof document === "undefined") {
    return;
  }
  if (isOpen) {
    document.addEventListener("pointerdown", onDocumentPointerDown, true);
    window.addEventListener("resize", onViewportChange);
    window.addEventListener("scroll", onViewportChange, true);
  } else {
    document.removeEventListener("pointerdown", onDocumentPointerDown, true);
    window.removeEventListener("resize", onViewportChange);
    window.removeEventListener("scroll", onViewportChange, true);
  }
});

watch(
  [query, genderFilter, ageFilter, narratorOnly, favoriteOnly, filteredVoices],
  () => {
    void nextTick(updatePlacement);
  },
);

watch(
  () => props.disabled,
  (disabled) => {
    if (disabled) {
      closePanel();
    }
  },
);

onBeforeUnmount(() => {
  disposed = true;
  playToken += 1;
  pauseOwner(ownerId);
  for (const url of sampleUrls.values()) {
    URL.revokeObjectURL(url);
  }
  sampleUrls.clear();
  pendingSamples.clear();
  if (typeof document !== "undefined") {
    document.removeEventListener("pointerdown", onDocumentPointerDown, true);
    window.removeEventListener("resize", onViewportChange);
    window.removeEventListener("scroll", onViewportChange, true);
  }
});
</script>

<template>
  <div
    ref="rootRef"
    class="voice-picker"
    :class="{ 'is-open': open, 'is-disabled': disabled, 'is-compact': compact }"
    @keydown="onWrapperKeydown"
  >
    <button
      ref="triggerRef"
      type="button"
      class="picker-trigger"
      aria-haspopup="listbox"
      :aria-expanded="open"
      :disabled="disabled"
      @click="togglePanel"
      @keydown.down.prevent="openPanel"
      @keydown.up.prevent="openPanel"
    >
      <span
        class="trigger-label"
        :class="{ 'is-placeholder': !selectedVoice }"
      >
        {{ triggerLabel }}
      </span>
      <ChevronDown
        class="trigger-chevron"
        :class="{ 'is-flipped': open }"
        :size="15"
        :stroke-width="1.75"
        aria-hidden="true"
      />
    </button>

    <Transition name="picker-pop">
      <div
        v-if="open"
        ref="panelRef"
        class="picker-panel"
        :class="{ 'is-drop-up': dropUp }"
        role="listbox"
      >
        <div class="picker-search">
          <Search
            class="search-icon"
            :size="14"
            :stroke-width="1.75"
            aria-hidden="true"
          />
          <input
            ref="searchRef"
            v-model="query"
            type="text"
            class="search-input"
            placeholder="搜索名称、描述或标签"
            aria-label="搜索音色"
            autocomplete="off"
            spellcheck="false"
          />
        </div>

        <div class="picker-filters">
          <div class="filter-line">
            <span class="filter-caption">性别</span>
            <button
              v-for="item in GENDER_FILTERS"
              :key="item.value"
              type="button"
              class="filter-pill"
              :class="{ 'is-active': genderFilter === item.value }"
              :aria-pressed="genderFilter === item.value"
              @click="genderFilter = item.value"
            >
              {{ item.label }}
            </button>
          </div>
          <div class="filter-line">
            <span class="filter-caption">年龄</span>
            <button
              v-for="item in AGE_FILTERS"
              :key="item.value"
              type="button"
              class="filter-pill"
              :class="{ 'is-active': ageFilter === item.value }"
              :aria-pressed="ageFilter === item.value"
              @click="ageFilter = item.value"
            >
              {{ item.label }}
            </button>
          </div>
          <div class="filter-line">
            <button
              type="button"
              class="filter-pill filter-toggle"
              :class="{ 'is-active': narratorOnly }"
              :aria-pressed="narratorOnly"
              @click="narratorOnly = !narratorOnly"
            >
              <Bookmark :size="11" :stroke-width="1.75" aria-hidden="true" />
              仅旁白
            </button>
            <button
              type="button"
              class="filter-pill filter-toggle"
              :class="{ 'is-active': favoriteOnly }"
              :aria-pressed="favoriteOnly"
              @click="favoriteOnly = !favoriteOnly"
            >
              <Star
                :size="11"
                :stroke-width="1.75"
                aria-hidden="true"
              />
              仅收藏
            </button>
          </div>
        </div>

        <div class="picker-list">
          <template v-if="allowEmpty && !query.trim()">
            <div
              class="voice-row empty-row"
              :class="{ 'is-selected': !modelValue }"
              role="option"
              tabindex="0"
              :aria-selected="!modelValue"
              @click="choose('')"
              @keydown.enter.prevent="choose('')"
              @keydown.space.prevent="choose('')"
            >
              <span class="empty-dot" aria-hidden="true"></span>
              <span class="voice-name">{{ emptyLabel }}</span>
              <Check
                v-if="!modelValue"
                class="row-check"
                :size="14"
                :stroke-width="1.75"
                aria-hidden="true"
              />
            </div>
          </template>

          <div
            v-for="voice in filteredVoices"
            :key="voice.voice_id"
            class="voice-row"
            :class="{ 'is-selected': voice.voice_id === modelValue }"
            role="option"
            tabindex="0"
            :aria-selected="voice.voice_id === modelValue"
            @click="choose(voice.voice_id)"
            @keydown.enter.prevent="choose(voice.voice_id)"
            @keydown.space.prevent="choose(voice.voice_id)"
          >
            <div class="voice-main">
              <div class="voice-title-line">
                <span class="voice-name">{{ voice.name }}</span>
                <span v-if="voice.is_narrator" class="voice-flag">旁白</span>
                <Star
                  v-if="voice.favorite"
                  class="favorite-star"
                  :size="11"
                  :stroke-width="1.75"
                  aria-hidden="true"
                />
              </div>
              <p v-if="voice.description" class="voice-desc">
                {{ voice.description }}
              </p>
              <div v-if="visibleAttrs(voice).length" class="voice-attrs">
                <span
                  v-for="attr in visibleAttrs(voice)"
                  :key="attr"
                  class="voice-attr"
                >
                  {{ attr }}
                </span>
              </div>
            </div>

            <button
              type="button"
              class="sample-btn"
              :class="{
                'is-playing': isPreviewPlaying(voice.voice_id),
                'is-loading': isPreviewLoading(voice.voice_id),
              }"
              :disabled="disabled"
              :aria-label="
                isPreviewPlaying(voice.voice_id) ? '暂停样音' : '播放样音'
              "
              :title="
                isPreviewPlaying(voice.voice_id) ? '暂停样音' : '播放样音'
              "
              @click.stop="togglePreview(voice)"
              @keydown="stopEvent"
            >
              <LoaderCircle
                v-if="isPreviewLoading(voice.voice_id)"
                class="icon-spin"
                :size="14"
                :stroke-width="1.75"
                aria-hidden="true"
              />
              <Pause
                v-else-if="isPreviewPlaying(voice.voice_id)"
                class="icon-pulse"
                :size="14"
                :stroke-width="1.75"
                aria-hidden="true"
              />
              <Play
                v-else
                :size="14"
                :stroke-width="1.75"
                aria-hidden="true"
              />
            </button>

            <Check
              v-if="voice.voice_id === modelValue"
              class="row-check"
              :size="14"
              :stroke-width="1.75"
              aria-hidden="true"
            />
          </div>

          <p v-if="filteredVoices.length === 0" class="picker-empty">
            没有匹配的音色
          </p>
        </div>
      </div>
    </Transition>
  </div>
</template>

<style scoped>
.voice-picker {
  position: relative;
  width: 100%;
}

.picker-trigger {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 8px;
  width: 100%;
  min-height: 36px;
  padding: 0 10px 0 12px;
  border: 1px solid var(--ink-line);
  border-radius: 10px;
  background: var(--ink-surface);
  color: var(--ink-text);
  font: inherit;
  font-size: 13px;
  line-height: 1.3;
  text-align: left;
  cursor: pointer;
  transition:
    border-color 120ms ease,
    background-color 120ms ease;
}

.is-compact .picker-trigger {
  min-height: 30px;
  padding: 0 8px 0 10px;
  border-radius: 8px;
  font-size: 12px;
}

.picker-trigger:hover:not(:disabled) {
  border-color: var(--ink-text-tertiary);
}

.picker-trigger:focus-visible {
  outline: none;
  border-color: var(--studio-accent);
  box-shadow: 0 0 0 3px var(--studio-ring);
}

.picker-trigger:disabled {
  color: var(--ink-text-tertiary);
  background: var(--ink-surface-subtle);
  cursor: not-allowed;
}

.trigger-label {
  min-width: 0;
  overflow: hidden;
  white-space: nowrap;
  text-overflow: ellipsis;
}

.trigger-label.is-placeholder {
  color: var(--ink-text-tertiary);
}

.trigger-chevron {
  flex: none;
  color: var(--ink-text-tertiary);
  transition: transform 140ms ease;
}

.trigger-chevron.is-flipped {
  transform: rotate(180deg);
}

.picker-panel {
  position: absolute;
  z-index: 45;
  top: calc(100% + 6px);
  right: 0;
  left: 0;
  display: flex;
  max-height: min(72vh, 440px);
  min-width: 280px;
  flex-direction: column;
  overflow: hidden;
  border: 1px solid var(--ink-line);
  border-radius: 12px;
  background: var(--ink-surface);
  box-shadow: var(--studio-shadow-md);
}

.picker-panel.is-drop-up {
  top: auto;
  bottom: calc(100% + 6px);
}

.picker-search {
  display: flex;
  flex: none;
  align-items: center;
  gap: 6px;
  margin: 8px 8px 0;
  padding: 0 8px;
  border: 1px solid var(--ink-line);
  border-radius: 8px;
  background: var(--ink-surface-subtle);
}

.picker-search:focus-within {
  border-color: var(--studio-accent);
}

.search-icon {
  flex: none;
  color: var(--ink-text-tertiary);
}

.search-input {
  width: 100%;
  padding: 7px 0;
  border: 0;
  background: transparent;
  color: var(--ink-text);
  font: inherit;
  font-size: 12.5px;
  line-height: 1.2;
  outline: none;
}

.search-input::placeholder {
  color: var(--ink-text-tertiary);
}

.picker-filters {
  display: flex;
  flex: none;
  flex-direction: column;
  gap: 5px;
  padding: 8px;
  border-bottom: 1px solid var(--ink-line);
}

.filter-line {
  display: flex;
  align-items: center;
  gap: 4px;
  flex-wrap: wrap;
}

.filter-caption {
  width: 26px;
  flex: none;
  color: var(--ink-text-tertiary);
  font-size: 10.5px;
}

.filter-pill {
  display: inline-flex;
  align-items: center;
  gap: 3px;
  height: 22px;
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
    background-color 100ms ease,
    border-color 100ms ease,
    color 100ms ease;
}

.filter-pill:hover {
  background: var(--ink-chip);
  color: var(--ink-text);
}

.filter-pill:focus-visible {
  outline: 1px solid var(--studio-accent);
  outline-offset: 1px;
}

.filter-pill.is-active {
  border-color: var(--studio-accent);
  background: var(--studio-accent-soft);
  color: var(--studio-accent);
}

.filter-toggle {
  border-color: var(--ink-line);
}

.picker-list {
  min-height: 0;
  flex: 1;
  padding: 4px 6px 6px;
  overflow-y: auto;
}

.voice-row {
  display: flex;
  align-items: center;
  gap: 8px;
  padding: 7px 8px;
  border: 1px solid transparent;
  border-radius: 9px;
  cursor: pointer;
  transition:
    background-color 100ms ease,
    border-color 100ms ease;
}

.voice-row:hover {
  background: var(--ink-chip);
}

.voice-row:focus-visible {
  outline: 2px solid var(--studio-ring);
  outline-offset: -2px;
}

.voice-row.is-selected {
  border-color: var(--studio-accent);
  background: var(--studio-accent-soft);
}

.empty-row {
  gap: 6px;
}

.empty-dot {
  width: 6px;
  height: 6px;
  flex: none;
  border: 1px solid var(--ink-text-tertiary);
  border-radius: 50%;
}

.empty-row .voice-name {
  color: var(--ink-text-secondary);
}

.voice-main {
  min-width: 0;
  flex: 1;
}

.voice-title-line {
  display: flex;
  align-items: center;
  gap: 5px;
  min-width: 0;
}

.voice-name {
  overflow: hidden;
  color: var(--ink-text);
  font-size: 12.5px;
  font-weight: 500;
  line-height: 1.35;
  white-space: nowrap;
  text-overflow: ellipsis;
}

.voice-flag {
  flex: none;
  padding: 0 4px;
  border: 1px solid var(--ink-line);
  border-radius: 4px;
  color: var(--ink-text-tertiary);
  font-size: 10px;
  line-height: 14px;
}

.favorite-star {
  flex: none;
  color: var(--studio-accent);
  opacity: 0.85;
}

.voice-desc {
  margin: 1px 0 0;
  overflow: hidden;
  color: var(--ink-text-secondary);
  font-size: 11px;
  line-height: 1.4;
  white-space: nowrap;
  text-overflow: ellipsis;
}

.voice-attrs {
  display: flex;
  flex-wrap: wrap;
  gap: 4px;
  margin-top: 3px;
}

.voice-attr {
  padding: 0 5px;
  border: 1px solid var(--ink-line);
  border-radius: 4px;
  background: var(--ink-surface-subtle);
  color: var(--ink-text-secondary);
  font-size: 10px;
  line-height: 15px;
  white-space: nowrap;
}

.sample-btn {
  display: inline-flex;
  flex: none;
  align-items: center;
  justify-content: center;
  width: 28px;
  height: 28px;
  padding: 0;
  border: 1px solid var(--ink-line);
  border-radius: 50%;
  background: var(--ink-surface);
  color: var(--ink-text-secondary);
  cursor: pointer;
  transition:
    background-color 100ms ease,
    border-color 100ms ease,
    color 100ms ease;
}

.sample-btn:hover:not(:disabled) {
  border-color: var(--studio-accent);
  background: var(--studio-accent-soft);
  color: var(--studio-accent);
}

.sample-btn:focus-visible {
  outline: 2px solid var(--studio-ring);
  outline-offset: 1px;
}

.sample-btn.is-playing,
.sample-btn.is-loading {
  border-color: var(--studio-accent);
  background: var(--studio-accent-soft);
  color: var(--studio-accent);
}

.sample-btn:disabled {
  opacity: 0.5;
  cursor: not-allowed;
}

.icon-spin {
  animation: picker-spin 900ms linear infinite;
}

.icon-pulse {
  animation: picker-pulse 1.1s ease-in-out infinite;
}

.row-check {
  flex: none;
  color: var(--studio-accent);
}

.picker-empty {
  margin: 0;
  padding: 20px 8px;
  color: var(--ink-text-tertiary);
  font-size: 12px;
  text-align: center;
}

.picker-pop-enter-active,
.picker-pop-leave-active {
  transition:
    opacity 120ms ease,
    transform 120ms ease;
}

.picker-pop-enter-from,
.picker-pop-leave-to {
  opacity: 0;
  transform: translateY(-4px);
}

@keyframes picker-spin {
  to {
    transform: rotate(360deg);
  }
}

@keyframes picker-pulse {
  0%,
  100% {
    transform: scale(1);
    opacity: 1;
  }
  50% {
    transform: scale(0.85);
    opacity: 0.7;
  }
}

@media (prefers-reduced-motion: reduce) {
  .picker-trigger,
  .trigger-chevron,
  .filter-pill,
  .voice-row,
  .sample-btn,
  .picker-pop-enter-active,
  .picker-pop-leave-active {
    transition: none;
  }

  .icon-spin,
  .icon-pulse {
    animation: none;
  }
}
</style>
