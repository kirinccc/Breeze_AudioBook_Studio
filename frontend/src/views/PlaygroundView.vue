<script setup lang="ts">
import {
  ArrowDown,
  ArrowUp,
  Download,
  Eraser,
  History,
  LoaderCircle,
  MessagesSquare,
  Mic,
  Pause,
  Play,
  Plus,
  Shuffle,
  Sparkles,
  Trash2,
  Users,
  WandSparkles,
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
} from "vue";

import {
  api,
  type PlaygroundDialogueLine,
  type PlaygroundDialogueLineTiming,
  type VoiceProfile,
} from "../api/client";
import SpeakerBadge from "../components/studio/SpeakerBadge.vue";
import ResizeHandle from "../components/studio/ResizeHandle.vue";
import StudioSlider from "../components/studio/StudioSlider.vue";
import VoicePicker from "../components/studio/VoicePicker.vue";
import WaveformCanvas from "../components/studio/WaveformCanvas.vue";
import { useResizablePane } from "../composables/useResizablePane";
import {
  appStore,
  pushToast,
  refreshVoices,
} from "../stores/appStore";
import * as audioHub from "../utils/audioHub";

const paramsPane = useResizablePane({
  storageKey: "playground.params",
  defaultSize: 320,
  minSize: 260,
  maxSize: () => Math.min(540, window.innerWidth * 0.45),
  axis: "x",
  edge: "left",
});

type PlaygroundMode = "solo" | "dialogue";
type AudioFormat = "opus" | "mp3" | "wav";

interface FormatOption {
  value: AudioFormat;
  label: string;
  hint: string;
}

interface SoloHistoryItem {
  id: string;
  url: string;
  peaks: number[];
  voiceId: string;
  voiceName: string;
  text: string;
  instruction: string;
  cfgScale: number;
  seed: number;
  durationMs: number;
  format: AudioFormat;
  createdAt: number;
}

interface DialogueLine {
  id: number;
  speaker: string;
  voiceId: string;
  text: string;
  instruction: string;
  pauseAfterMs: number;
}

interface DialogueResult {
  url: string;
  peaks: number[];
  durationMs: number;
  format: AudioFormat;
  lineTimings: PlaygroundDialogueLineTiming[];
}

interface SampleLine {
  speaker: string;
  text: string;
  instruction: string;
  pauseAfterMs: number;
}

const HISTORY_LIMIT = 20;
const MAX_DIALOGUE_LINES = 30;
const MAX_PAUSE_MS = 3000;
const SOLO_OWNER = "playground-solo";
const DIALOGUE_OWNER = "playground-dialogue";
const SPEEDS = [
  { rate: 0.8, label: "0.8x" },
  { rate: 1, label: "1.0x" },
  { rate: 1.2, label: "1.2x" },
  { rate: 1.5, label: "1.5x" },
] as const;
const INSERT_TOKENS = ["[笑]", "[叹气]", "[咳嗽]", "[清嗓子]"] as const;
const EMOTION_PRESETS = [
  "平静叙述",
  "温柔亲切",
  "低沉克制",
  "轻快愉悦",
  "紧张悬疑",
  "激昂有力",
] as const;

const FORMAT_OPTIONS: FormatOption[] = [
  { value: "opus", label: "Opus", hint: "体积小，适合长内容" },
  { value: "mp3", label: "MP3", hint: "通用兼容" },
  { value: "wav", label: "WAV", hint: "无损音质" },
];

const SAMPLE_LINES: SampleLine[] = [
  {
    speaker: "旁白",
    text: "夜色像一层薄墨，慢慢铺满了整条长街，风从巷口吹来，带着一点凉意。",
    instruction: "平静叙述",
    pauseAfterMs: 500,
  },
  {
    speaker: "林见月",
    text: "你终于来了。我等了整整一个晚上。",
    instruction: "温柔亲切",
    pauseAfterMs: 350,
  },
  {
    speaker: "沈砚",
    text: "抱歉，路上遇到了一点麻烦。",
    instruction: "低沉克制",
    pauseAfterMs: 0,
  },
];

const mode = ref<PlaygroundMode>("solo");
const voices = computed<VoiceProfile[]>(() => appStore.voices);
const voicesLoading = ref(false);
const voicesError = ref("");
const soloTextarea = ref<HTMLTextAreaElement | null>(null);

const solo = reactive({
  text: "",
  instruction: "",
  voiceId: "",
  cfgScale: 2.5,
  seed: "",
  format: "opus" as AudioFormat,
});

const soloHistory = ref<SoloHistoryItem[]>([]);
const soloCurrentId = ref("");
const soloPlaying = ref(false);
const soloProgress = ref(0);
const soloDurationSec = ref(0);
const soloRate = ref(1);
const soloBusy = ref(false);

const dialogueLines = ref<DialogueLine[]>([]);
const dialogueFormat = ref<AudioFormat>("opus");
const dialogueBusy = ref(false);
const dialogueResult = ref<DialogueResult | null>(null);
const dialoguePlaying = ref(false);
const dialogueProgress = ref(0);
const dialogueDurationSec = ref(0);
const activeDialogueIndex = ref(-1);

let nextLineId = 0;
let disposed = false;
let activatedOnce = false;
let isViewActive = true;

const soloVoice = computed<VoiceProfile | null>(
  () => voices.value.find((voice) => voice.voice_id === solo.voiceId) ?? null,
);

const currentSolo = computed<SoloHistoryItem | null>(
  () =>
    soloHistory.value.find((item) => item.id === soloCurrentId.value) ?? null,
);

const soloCharCount = computed(() => solo.text.length);

const dialogueLineCount = computed(() => dialogueLines.value.length);

const dialogueDurationLabel = computed(() => {
  const result = dialogueResult.value;
  if (!result) {
    return "";
  }
  return formatDuration(dialogueDurationSec.value * 1000 || result.durationMs);
});

function failureText(error: unknown): string {
  return error instanceof Error ? error.message : String(error);
}

function clampCfg(value: number): number {
  if (!Number.isFinite(value)) {
    return 2.5;
  }
  return Math.min(4.5, Math.max(1, Math.round(value * 10) / 10));
}

function clampPause(value: number): number {
  const parsed = Number(value);
  if (!Number.isFinite(parsed)) {
    return 0;
  }
  return Math.min(MAX_PAUSE_MS, Math.max(0, Math.round(parsed)));
}

function formatDuration(milliseconds: number): string {
  const total = Math.max(0, Math.round(milliseconds / 1000));
  const minutes = Math.floor(total / 60);
  const seconds = total % 60;
  return `${minutes}:${String(seconds).padStart(2, "0")}`;
}

function formatTime(timestamp: number): string {
  const date = new Date(timestamp);
  return `${String(date.getHours()).padStart(2, "0")}:${String(
    date.getMinutes(),
  ).padStart(2, "0")}`;
}

function formatLabel(format: AudioFormat): string {
  return format.toUpperCase();
}

function base64ToBlobUrl(audioBase64: string, mimeType: string): string {
  const binary = atob(audioBase64);
  const bytes = new Uint8Array(binary.length);
  for (let index = 0; index < binary.length; index += 1) {
    bytes[index] = binary.charCodeAt(index);
  }
  return URL.createObjectURL(
    new Blob([bytes], { type: mimeType || "audio/wav" }),
  );
}

function safeFileStem(value: string): string {
  return value.replace(/[\\/:*?"<>|]/g, "").trim().slice(0, 24) || "audio";
}

function downloadBlob(url: string, fileName: string): void {
  if (!url) {
    return;
  }
  const anchor = document.createElement("a");
  anchor.href = url;
  anchor.download = fileName;
  anchor.rel = "noopener";
  document.body.appendChild(anchor);
  anchor.click();
  anchor.remove();
}

function applyVoiceDefault(voiceId: string): void {
  const voice = voices.value.find((item) => item.voice_id === voiceId);
  const cfg = voice?.default_cfg;
  if (typeof cfg === "number" && Number.isFinite(cfg)) {
    solo.cfgScale = clampCfg(cfg);
  }
}

function selectSoloVoice(voiceId: string): void {
  solo.voiceId = voiceId;
  applyVoiceDefault(voiceId);
}

function setMode(next: PlaygroundMode): void {
  mode.value = next;
}

function insertToken(token: string): void {
  const textarea = soloTextarea.value;
  if (!textarea) {
    solo.text += token;
    return;
  }
  const start = textarea.selectionStart;
  const end = textarea.selectionEnd;
  solo.text = `${solo.text.slice(0, start)}${token}${solo.text.slice(end)}`;
  const cursor = start + token.length;
  void nextTick(() => {
    textarea.focus();
    textarea.setSelectionRange(cursor, cursor);
  });
}

function clearSoloText(): void {
  solo.text = "";
  void nextTick(() => soloTextarea.value?.focus());
}

function applyEmotion(label: string): void {
  solo.instruction = solo.instruction.trim() === label ? "" : label;
}

function randomizeSeed(): void {
  solo.seed = String(Math.floor(Math.random() * 1_000_000));
}

function clearSeed(): void {
  solo.seed = "";
}

function readSeed(): number | null {
  const text = solo.seed.trim();
  if (!text) {
    return null;
  }
  const value = Number(text);
  return Number.isFinite(value) ? Math.trunc(value) : null;
}

function createLine(partial: Partial<Omit<DialogueLine, "id">> = {}): DialogueLine {
  nextLineId += 1;
  return {
    id: nextLineId,
    speaker: partial.speaker ?? "",
    voiceId: partial.voiceId ?? "",
    text: partial.text ?? "",
    instruction: partial.instruction ?? "",
    pauseAfterMs: clampPause(partial.pauseAfterMs ?? 350),
  };
}

function sampleVoiceId(index: number): string {
  const pool = voices.value;
  if (pool.length === 0) {
    return "";
  }
  const narrator = pool.find((voice) => voice.is_narrator);
  if (index === 0) {
    return (narrator ?? pool[0]).voice_id;
  }
  const characters = pool.filter(
    (voice) => voice.voice_id !== narrator?.voice_id,
  );
  const list = characters.length > 0 ? characters : pool;
  return (list[(index - 1) % list.length] ?? pool[0]).voice_id;
}

function resetDialogueLines(): void {
  dialogueLines.value = SAMPLE_LINES.map((sample, index) =>
    createLine({ ...sample, voiceId: sampleVoiceId(index) }),
  );
}

function fillDialogueVoiceDefaults(): void {
  const fallback =
    voices.value.find((voice) => voice.is_narrator)?.voice_id ??
    voices.value[0]?.voice_id ??
    "";
  if (!fallback) {
    return;
  }
  for (const line of dialogueLines.value) {
    if (!line.voiceId) {
      line.voiceId = fallback;
    }
  }
}

function addDialogueLine(): void {
  if (dialogueLines.value.length >= MAX_DIALOGUE_LINES) {
    pushToast(`最多只能编排 ${MAX_DIALOGUE_LINES} 行台词`, "warn");
    return;
  }
  const previous = dialogueLines.value[dialogueLines.value.length - 1];
  dialogueLines.value.push(
    createLine({
      voiceId: previous?.voiceId ?? solo.voiceId,
    }),
  );
}

function removeDialogueLine(index: number): void {
  if (dialogueLines.value.length <= 1) {
    pushToast("至少保留一行台词", "warn");
    return;
  }
  dialogueLines.value.splice(index, 1);
}

function moveDialogueLine(index: number, direction: -1 | 1): void {
  const target = index + direction;
  if (target < 0 || target >= dialogueLines.value.length) {
    return;
  }
  const [line] = dialogueLines.value.splice(index, 1);
  if (line) {
    dialogueLines.value.splice(target, 0, line);
  }
}

function normalizePause(line: DialogueLine): void {
  line.pauseAfterMs = clampPause(line.pauseAfterMs);
}

function buildDialoguePayload(): PlaygroundDialogueLine[] {
  return dialogueLines.value.map((line) => ({
    voiceId: line.voiceId,
    speaker: line.speaker.trim() || "旁白",
    text: line.text.trim(),
    instruction: line.instruction.trim() || undefined,
    pauseAfterMs: clampPause(line.pauseAfterMs),
  }));
}

function soloCallbacks(): audioHub.AudioPlayCallbacks {
  return {
    onPlay: () => {
      soloPlaying.value = true;
    },
    onPause: () => {
      soloPlaying.value = false;
    },
    onEnded: () => {
      soloPlaying.value = false;
      soloProgress.value = 0;
    },
    onTimeUpdate: (current: number, duration: number) => {
      if (duration > 0) {
        soloDurationSec.value = duration;
      }
      soloProgress.value = duration > 0 ? Math.min(1, current / duration) : 0;
    },
    onError: (reason: string) => {
      soloPlaying.value = false;
      pushToast(`音频播放失败：${reason}`, "err");
    },
  };
}

function playSoloItem(item: SoloHistoryItem, resetProgress = false): void {
  if (soloCurrentId.value !== item.id) {
    soloCurrentId.value = item.id;
    soloDurationSec.value = item.durationMs / 1000;
    soloProgress.value = 0;
  } else if (resetProgress) {
    soloProgress.value = 0;
  }
  void audioHub.playExclusive(
    SOLO_OWNER,
    item.url,
    soloRate.value,
    soloCallbacks(),
  );
}

function toggleSoloPlay(): void {
  const item = currentSolo.value;
  if (!item) {
    return;
  }
  if (soloPlaying.value) {
    audioHub.pauseOwner(SOLO_OWNER);
    return;
  }
  playSoloItem(item);
}

function replayHistory(item: SoloHistoryItem): void {
  if (soloPlaying.value && soloCurrentId.value === item.id) {
    audioHub.pauseOwner(SOLO_OWNER);
    return;
  }
  playSoloItem(item);
}

function seekSolo(ratio: number): void {
  const item = currentSolo.value;
  if (!item) {
    return;
  }
  const duration = soloDurationSec.value || item.durationMs / 1000;
  soloProgress.value = ratio;
  audioHub.seekOwner(SOLO_OWNER, ratio * duration);
}

function setSoloRate(rate: number): void {
  soloRate.value = rate;
  audioHub.setOwnerRate(SOLO_OWNER, rate);
}

function trimHistory(): void {
  while (soloHistory.value.length > HISTORY_LIMIT) {
    const removed = soloHistory.value.pop();
    if (!removed) {
      continue;
    }
    if (soloCurrentId.value === removed.id) {
      soloCurrentId.value = soloHistory.value[0]?.id ?? "";
      soloProgress.value = 0;
    }
    URL.revokeObjectURL(removed.url);
  }
}

async function synthesizeSolo(): Promise<void> {
  if (soloBusy.value) {
    return;
  }
  if (!solo.voiceId) {
    pushToast("请先选择音色", "warn");
    return;
  }
  const text = solo.text.trim();
  if (!text) {
    pushToast("请输入要演播的文本", "warn");
    return;
  }
  const seedText = solo.seed.trim();
  const seed = readSeed();
  if (seedText && seed === null) {
    pushToast("Seed 需要填写整数", "warn");
    return;
  }

  soloBusy.value = true;
  try {
    const response = await api.desktop.playgroundSynthesize({
      voiceId: solo.voiceId,
      text,
      instruction: solo.instruction.trim() || undefined,
      cfgScale: clampCfg(solo.cfgScale),
      seed,
      format: solo.format,
    });
    if (disposed) {
      return;
    }
    const url = base64ToBlobUrl(response.audioBase64, response.mimeType);
    const peaks = await audioHub.extractWaveformPeaks(
      `playground-solo:${Date.now()}`,
      url,
      64,
    );
    if (disposed) {
      URL.revokeObjectURL(url);
      return;
    }
    const item: SoloHistoryItem = {
      id: `${Date.now()}-${Math.random().toString(36).slice(2, 8)}`,
      url,
      peaks,
      voiceId: solo.voiceId,
      voiceName: soloVoice.value?.name ?? solo.voiceId,
      text,
      instruction: solo.instruction.trim(),
      cfgScale: response.cfgScale,
      seed: response.seed,
      durationMs: response.durationMs,
      format: solo.format,
      createdAt: Date.now(),
    };
    soloHistory.value.unshift(item);
    trimHistory();
    soloCurrentId.value = item.id;
    soloDurationSec.value = item.durationMs / 1000;
    soloProgress.value = 0;
    if (isViewActive) {
      playSoloItem(item);
    }
    pushToast("演播音频已合成", "ok");
  } catch (error) {
    if (!disposed) {
      pushToast(`合成演播失败：${failureText(error)}`, "err");
    }
  } finally {
    if (!disposed) {
      soloBusy.value = false;
    }
  }
}

function downloadSoloItem(item: SoloHistoryItem): void {
  downloadBlob(
    item.url,
    `${safeFileStem(`演播-${item.voiceName}`)}-${item.createdAt}.${item.format}`,
  );
}

function downloadCurrentSolo(): void {
  const item = currentSolo.value;
  if (item) {
    downloadSoloItem(item);
  }
}

function dialogueCallbacks(): audioHub.AudioPlayCallbacks {
  return {
    onPlay: () => {
      dialoguePlaying.value = true;
    },
    onPause: () => {
      dialoguePlaying.value = false;
    },
    onEnded: () => {
      dialoguePlaying.value = false;
      dialogueProgress.value = 1;
      activeDialogueIndex.value = -1;
    },
    onTimeUpdate: (current: number, duration: number) => {
      if (duration > 0) {
        dialogueDurationSec.value = duration;
      }
      dialogueProgress.value =
        duration > 0 ? Math.min(1, current / duration) : 0;
      activeDialogueIndex.value = resolveDialogueLine(current);
    },
    onError: (reason: string) => {
      dialoguePlaying.value = false;
      pushToast(`对话播放失败：${reason}`, "err");
    },
  };
}

function resolveDialogueLine(seconds: number): number {
  const result = dialogueResult.value;
  if (!result) {
    return -1;
  }
  const milliseconds = Math.max(0, seconds * 1000);
  let active = -1;
  for (const timing of result.lineTimings) {
    if (milliseconds + 0.5 >= timing.startMs) {
      active = timing.index;
    } else {
      break;
    }
  }
  return active;
}

function toggleDialoguePlay(): void {
  const result = dialogueResult.value;
  if (!result) {
    return;
  }
  if (dialoguePlaying.value) {
    audioHub.pauseOwner(DIALOGUE_OWNER);
    return;
  }
  if (dialogueProgress.value >= 0.999) {
    dialogueProgress.value = 0;
    audioHub.seekOwner(DIALOGUE_OWNER, 0);
  }
  void audioHub.playExclusive(
    DIALOGUE_OWNER,
    result.url,
    1,
    dialogueCallbacks(),
  );
}

function seekDialogue(ratio: number): void {
  const result = dialogueResult.value;
  if (!result) {
    return;
  }
  const total = dialogueDurationSec.value || result.durationMs / 1000;
  const seconds = ratio * total;
  dialogueProgress.value = ratio;
  activeDialogueIndex.value = resolveDialogueLine(seconds);
  audioHub.seekOwner(DIALOGUE_OWNER, seconds);
}

function jumpToDialogueLine(index: number): void {
  const result = dialogueResult.value;
  if (!result) {
    return;
  }
  const timing =
    result.lineTimings.find((item) => item.index === index) ??
    result.lineTimings[index];
  if (!timing) {
    return;
  }
  const seconds = timing.startMs / 1000;
  const total = dialogueDurationSec.value || result.durationMs / 1000;
  dialogueProgress.value = total > 0 ? Math.min(1, seconds / total) : 0;
  activeDialogueIndex.value = index;
  if (dialoguePlaying.value) {
    audioHub.seekOwner(DIALOGUE_OWNER, seconds);
    return;
  }
  void (async () => {
    await audioHub.playExclusive(
      DIALOGUE_OWNER,
      result.url,
      1,
      dialogueCallbacks(),
    );
    audioHub.seekOwner(DIALOGUE_OWNER, seconds);
  })();
}

function downloadDialogue(): void {
  const result = dialogueResult.value;
  if (!result) {
    return;
  }
  downloadBlob(
    result.url,
    `${safeFileStem("多角色对话剧场")}-${Date.now()}.${result.format}`,
  );
}

async function synthesizeDialogue(): Promise<void> {
  if (dialogueBusy.value) {
    return;
  }
  if (dialogueLines.value.length === 0) {
    pushToast("请先添加台词行", "warn");
    return;
  }
  const incomplete = dialogueLines.value.findIndex(
    (line) => !line.voiceId || !line.text.trim(),
  );
  if (incomplete >= 0) {
    pushToast(`第 ${incomplete + 1} 行缺少音色或台词`, "warn");
    return;
  }

  dialogueBusy.value = true;
  try {
    const response = await api.desktop.playgroundDialogue({
      lines: buildDialoguePayload(),
      format: dialogueFormat.value,
    });
    if (disposed) {
      return;
    }
    const url = base64ToBlobUrl(response.audioBase64, response.mimeType);
    const peaks = await audioHub.extractWaveformPeaks(
      `playground-dialogue:${Date.now()}`,
      url,
      96,
    );
    if (disposed) {
      URL.revokeObjectURL(url);
      return;
    }
    if (dialogueResult.value) {
      URL.revokeObjectURL(dialogueResult.value.url);
    }
    dialogueResult.value = {
      url,
      peaks,
      durationMs: response.totalDurationMs,
      format: dialogueFormat.value,
      lineTimings: response.lineTimings ?? [],
    };
    dialogueDurationSec.value = response.totalDurationMs / 1000;
    dialogueProgress.value = 0;
    activeDialogueIndex.value = -1;
    if (isViewActive) {
      void audioHub.playExclusive(
        DIALOGUE_OWNER,
        url,
        1,
        dialogueCallbacks(),
      );
    }
    pushToast("整段对话已拼接合成", "ok");
  } catch (error) {
    if (!disposed) {
      pushToast(`对话合成失败：${failureText(error)}`, "err");
    }
  } finally {
    if (!disposed) {
      dialogueBusy.value = false;
    }
  }
}

async function loadVoices(force = false): Promise<void> {
  voicesLoading.value = true;
  voicesError.value = "";
  try {
    // The shared store dedupes in-flight requests and always asks for
    // page_size=200, matching the voice catalogue used elsewhere.
    await refreshVoices(force);
    if (disposed) {
      return;
    }
    const preferred =
      voices.value.find((voice) => voice.is_narrator) ?? voices.value[0];
    if (!solo.voiceId && preferred) {
      solo.voiceId = preferred.voice_id;
      applyVoiceDefault(preferred.voice_id);
    }
    fillDialogueVoiceDefaults();
  } catch (error) {
    if (!disposed) {
      voicesError.value = failureText(error);
      pushToast(`音色加载失败：${voicesError.value}`, "err");
    }
  } finally {
    if (!disposed) {
      voicesLoading.value = false;
    }
  }
}

onMounted(() => {
  resetDialogueLines();
  void loadVoices(false);
});

onActivated(() => {
  isViewActive = true;
  if (!activatedOnce) {
    activatedOnce = true;
    return;
  }
  void loadVoices(false);
});

onDeactivated(() => {
  isViewActive = false;
  audioHub.pauseOwner(SOLO_OWNER);
  audioHub.pauseOwner(DIALOGUE_OWNER);
});

onBeforeUnmount(() => {
  disposed = true;
  audioHub.stopAll();
  for (const item of soloHistory.value) {
    URL.revokeObjectURL(item.url);
  }
  soloHistory.value = [];
  soloCurrentId.value = "";
  if (dialogueResult.value) {
    URL.revokeObjectURL(dialogueResult.value.url);
    dialogueResult.value = null;
  }
});
</script>

<template>
  <section class="flex h-full min-h-0 flex-col bg-ink-bg text-ink-text">
    <header
      class="shrink-0 border-b border-ink-line bg-ink-surface px-4 py-3"
    >
      <div class="flex flex-wrap items-center gap-3">
        <div class="flex min-w-0 items-center gap-2.5">
          <span
            class="flex h-9 w-9 shrink-0 items-center justify-center rounded-xl bg-[var(--studio-accent-soft)] text-[var(--studio-accent)]"
          >
            <Mic :size="18" :stroke-width="1.75" aria-hidden="true" />
          </span>
          <div class="min-w-0">
            <h1 class="truncate text-sm font-semibold tracking-tight">
              演播室
            </h1>
            <p class="mt-0.5 truncate text-[11px] text-ink-secondary">
              单人自由演播，或多角色对话剧场拼接连播。
            </p>
          </div>
        </div>

        <div
          class="ml-auto flex items-center gap-0.5 rounded-[10px] border border-ink-line bg-ink-subtle p-0.5"
          role="tablist"
          aria-label="演播模式"
        >
          <button
            type="button"
            class="flex items-center gap-1.5 rounded-[8px] px-3 py-1.5 text-xs transition-colors"
            :class="
              mode === 'solo'
                ? 'bg-ink-surface text-ink-text shadow-studio-sm'
                : 'text-ink-secondary hover:text-ink-text'
            "
            role="tab"
            :aria-selected="mode === 'solo'"
            @click="setMode('solo')"
          >
            <Mic :size="14" :stroke-width="1.75" aria-hidden="true" />
            单人演播
          </button>
          <button
            type="button"
            class="flex items-center gap-1.5 rounded-[8px] px-3 py-1.5 text-xs transition-colors"
            :class="
              mode === 'dialogue'
                ? 'bg-ink-surface text-ink-text shadow-studio-sm'
                : 'text-ink-secondary hover:text-ink-text'
            "
            role="tab"
            :aria-selected="mode === 'dialogue'"
            @click="setMode('dialogue')"
          >
            <Users :size="14" :stroke-width="1.75" aria-hidden="true" />
            多角色对话剧场
          </button>
        </div>
      </div>

      <p v-if="voicesLoading" class="mt-2 text-[11px] text-ink-tertiary">
        正在读取音色列表…
      </p>
      <p v-else-if="voicesError" class="mt-2 text-[11px] text-ink-err">
        音色列表读取失败：{{ voicesError }}
      </p>
    </header>

    <div class="min-h-0 flex-1 overflow-y-auto p-4">
      <!-- 单人演播 -->
      <div v-if="mode === 'solo'" class="flex flex-col gap-4">
        <div class="flex flex-col gap-4 xl:flex-row">
          <section class="ink-card flex min-w-0 flex-1 flex-col gap-3 p-4">
            <div class="flex flex-wrap items-center justify-between gap-2">
              <div class="flex items-center gap-2">
                <Mic
                  :size="15"
                  :stroke-width="1.75"
                  class="text-ink-secondary"
                  aria-hidden="true"
                />
                <h2 class="text-sm font-semibold">演播文本</h2>
                <span
                  class="font-mono-num rounded-full border border-ink-line bg-ink-subtle px-2 py-0.5 text-[10px] text-ink-tertiary"
                >
                  共 {{ soloCharCount }} 字
                </span>
              </div>
              <button
                type="button"
                class="flex items-center gap-1.5 rounded-[8px] px-2 py-1 text-[11px] text-ink-secondary transition-colors hover:bg-ink-chip hover:text-ink-text disabled:opacity-40"
                :disabled="soloCharCount === 0"
                @click="clearSoloText"
              >
                <Eraser :size="13" :stroke-width="1.75" aria-hidden="true" />
                清空
              </button>
            </div>

            <div class="flex flex-wrap items-center gap-1.5">
              <span class="mr-1 text-[11px] text-ink-tertiary">
                气口 / 拟声
              </span>
              <button
                v-for="token in INSERT_TOKENS"
                :key="token"
                type="button"
                class="rounded-full border border-ink-line bg-ink-surface px-2.5 py-1 text-[11px] text-ink-secondary transition-colors hover:border-[var(--studio-accent)] hover:bg-[var(--studio-accent-soft)] hover:text-[var(--studio-accent)]"
                :title="`在光标处插入 ${token}`"
                @click="insertToken(token)"
              >
                {{ token }}
              </button>
            </div>

            <textarea
              ref="soloTextarea"
              v-model="solo.text"
              class="ink-input min-h-[300px] resize-y leading-relaxed"
              placeholder="在这里输入旁白或台词。可用 [笑]、[叹气] 等标签标记气口与拟声。"
              spellcheck="false"
              aria-label="演播文本"
            ></textarea>

            <div class="flex flex-col gap-2">
              <label class="flex items-center gap-1.5 text-[11px] text-ink-secondary">
                <Sparkles
                  :size="13"
                  :stroke-width="1.75"
                  aria-hidden="true"
                />
                情绪指令
              </label>
              <input
                v-model="solo.instruction"
                type="text"
                class="ink-input"
                placeholder="例如：温柔亲切，语速稍慢，句尾轻收"
                aria-label="情绪指令"
              />
              <div class="flex flex-wrap gap-1.5">
                <button
                  v-for="preset in EMOTION_PRESETS"
                  :key="preset"
                  type="button"
                  class="rounded-full border px-2.5 py-1 text-[11px] transition-colors"
                  :class="
                    solo.instruction.trim() === preset
                      ? 'border-[var(--studio-accent)] bg-[var(--studio-accent-soft)] text-[var(--studio-accent)]'
                      : 'border-ink-line bg-ink-surface text-ink-secondary hover:border-ink-text-tertiary hover:text-ink-text'
                  "
                  :aria-pressed="solo.instruction.trim() === preset"
                  @click="applyEmotion(preset)"
                >
                  {{ preset }}
                </button>
              </div>
            </div>
          </section>

          <ResizeHandle
            axis="x"
            :dragging="paramsPane.dragging.value"
            class="hidden xl:flex"
            aria-label="调整演播参数面板宽度，双击恢复默认"
            @pointerdown="paramsPane.onPointerDown"
            @keydown="paramsPane.onKeyDown"
            @dblclick="paramsPane.resetSize"
          />

          <aside
            class="ink-card flex w-full flex-col gap-4 p-4 xl:w-[var(--playground-pane-w)] xl:shrink-0"
            :style="{ '--playground-pane-w': `${paramsPane.size.value}px` }"
          >
            <div class="flex flex-col gap-1.5">
              <div class="flex items-center justify-between gap-2">
                <span class="text-[11px] text-ink-secondary">音色</span>
                <span
                  v-if="soloVoice?.default_cfg !== null && soloVoice?.default_cfg !== undefined"
                  class="font-mono-num text-[10px] text-ink-tertiary"
                >
                  默认 CFG {{ soloVoice.default_cfg }}
                </span>
              </div>
              <VoicePicker
                :model-value="solo.voiceId"
                :voices="voices"
                :disabled="voicesLoading || voices.length === 0"
                placeholder="选择演播音色"
                @update:model-value="selectSoloVoice"
              />
            </div>

            <StudioSlider
              v-model="solo.cfgScale"
              label="情感强度 cfgScale"
              :min="1"
              :max="4.5"
              :step="0.1"
            />

            <div class="flex flex-col gap-1.5">
              <span class="text-[11px] text-ink-secondary">Seed（可选）</span>
              <div class="flex items-center gap-1.5">
                <input
                  v-model="solo.seed"
                  type="text"
                  inputmode="numeric"
                  class="ink-input font-mono-num"
                  placeholder="留空则随机"
                  aria-label="Seed"
                />
                <button
                  type="button"
                  class="ink-btn shrink-0 px-2 py-1.5"
                  title="随机生成 Seed"
                  aria-label="随机生成 Seed"
                  @click="randomizeSeed"
                >
                  <Shuffle
                    :size="14"
                    :stroke-width="1.75"
                    aria-hidden="true"
                  />
                </button>
                <button
                  type="button"
                  class="ink-btn shrink-0 px-2 py-1.5"
                  title="清空 Seed"
                  aria-label="清空 Seed"
                  :disabled="!solo.seed"
                  @click="clearSeed"
                >
                  <Eraser
                    :size="14"
                    :stroke-width="1.75"
                    aria-hidden="true"
                  />
                </button>
              </div>
            </div>

            <div class="flex flex-col gap-1.5">
              <span class="text-[11px] text-ink-secondary">导出格式</span>
              <div class="grid grid-cols-3 gap-1.5">
                <button
                  v-for="option in FORMAT_OPTIONS"
                  :key="option.value"
                  type="button"
                  class="flex flex-col items-center gap-0.5 rounded-[9px] border px-1.5 py-2 text-[11px] transition-colors"
                  :class="
                    solo.format === option.value
                      ? 'border-[var(--studio-accent)] bg-[var(--studio-accent-soft)] text-[var(--studio-accent)]'
                      : 'border-ink-line bg-ink-surface text-ink-secondary hover:text-ink-text'
                  "
                  :title="option.hint"
                  :aria-pressed="solo.format === option.value"
                  @click="solo.format = option.value"
                >
                  <span class="font-medium">{{ option.label }}</span>
                  <span class="text-[9px] opacity-80">{{ option.hint }}</span>
                </button>
              </div>
            </div>

            <button
              type="button"
              class="ink-btn ink-btn-solid mt-auto w-full py-2 text-xs"
              :disabled="soloBusy || !solo.voiceId || !solo.text.trim()"
              @click="synthesizeSolo"
            >
              <LoaderCircle
                v-if="soloBusy"
                :size="15"
                :stroke-width="1.75"
                class="animate-spin"
                aria-hidden="true"
              />
              <WandSparkles
                v-else
                :size="15"
                :stroke-width="1.75"
                aria-hidden="true"
              />
              {{ soloBusy ? "正在合成…" : "合成演播" }}
            </button>
          </aside>
        </div>

        <!-- 单人播放器 -->
        <section v-if="currentSolo" class="ink-card p-4">
          <div class="flex flex-wrap items-center gap-2">
            <div class="flex min-w-0 items-center gap-2">
              <span
                class="flex h-7 w-7 shrink-0 items-center justify-center rounded-lg bg-[var(--studio-accent-soft)] text-[var(--studio-accent)]"
              >
                <Mic :size="14" :stroke-width="1.75" aria-hidden="true" />
              </span>
              <div class="min-w-0">
                <p class="truncate text-xs font-medium">
                  {{ currentSolo.voiceName }}
                </p>
                <p class="truncate text-[10px] text-ink-tertiary">
                  {{ formatLabel(currentSolo.format) }} · CFG
                  {{ currentSolo.cfgScale }} · Seed {{ currentSolo.seed }}
                </p>
              </div>
            </div>
            <span
              class="font-mono-num ml-auto text-[11px] text-ink-tertiary"
            >
              {{ formatDuration(currentSolo.durationMs) }}
            </span>
          </div>

          <div class="mt-3 flex items-center gap-3">
            <button
              type="button"
              class="flex h-9 w-9 shrink-0 items-center justify-center rounded-full border border-[var(--studio-accent)] bg-[var(--studio-accent-soft)] text-[var(--studio-accent)] transition-colors hover:bg-[var(--studio-accent)] hover:text-white"
              :aria-label="soloPlaying ? '暂停播放' : '播放演播音频'"
              :title="soloPlaying ? '暂停播放' : '播放演播音频'"
              @click="toggleSoloPlay"
            >
              <Pause
                v-if="soloPlaying"
                :size="15"
                :stroke-width="1.75"
                aria-hidden="true"
              />
              <Play
                v-else
                :size="15"
                :stroke-width="1.75"
                aria-hidden="true"
              />
            </button>
            <div class="min-w-0 flex-1">
              <WaveformCanvas
                :peaks="currentSolo.peaks"
                :progress="soloProgress"
                :height="46"
                @seek="seekSolo"
              />
            </div>
            <span
              class="font-mono-num shrink-0 text-[11px] text-ink-secondary"
            >
              {{
                formatDuration(
                  soloProgress * (soloDurationSec * 1000 || currentSolo.durationMs),
                )
              }}
            </span>
          </div>

          <div class="mt-3 flex flex-wrap items-center gap-2">
            <span class="text-[11px] text-ink-tertiary">倍速</span>
            <div class="flex items-center gap-0.5 rounded-[8px] border border-ink-line p-0.5">
              <button
                v-for="option in SPEEDS"
                :key="option.rate"
                type="button"
                class="rounded-[6px] px-2 py-1 text-[11px] transition-colors"
                :class="
                  soloRate === option.rate
                    ? 'bg-[var(--studio-accent-soft)] text-[var(--studio-accent)]'
                    : 'text-ink-secondary hover:text-ink-text'
                "
                :aria-pressed="soloRate === option.rate"
                @click="setSoloRate(option.rate)"
              >
                {{ option.label }}
              </button>
            </div>
            <button
              type="button"
              class="ink-btn ml-auto px-2.5 py-1.5 text-xs"
              @click="downloadCurrentSolo"
            >
              <Download
                :size="14"
                :stroke-width="1.75"
                aria-hidden="true"
              />
              下载音频
            </button>
          </div>
        </section>

        <!-- 会话历史 -->
        <section class="ink-card p-4">
          <div class="flex items-center gap-2">
            <History
              :size="15"
              :stroke-width="1.75"
              class="text-ink-secondary"
              aria-hidden="true"
            />
            <h2 class="text-sm font-semibold">会话历史</h2>
            <span
              class="font-mono-num ml-auto text-[10px] text-ink-tertiary"
            >
              最近 {{ soloHistory.length }} / {{ HISTORY_LIMIT }} 条
            </span>
          </div>

          <p
            v-if="soloHistory.length === 0"
            class="mt-3 rounded-[10px] border border-dashed border-ink-line px-3 py-6 text-center text-[11px] text-ink-tertiary"
          >
            合成后的演播会保留在这里，可随时回听与下载。
          </p>

          <div v-else class="mt-3 flex flex-col gap-2">
            <div
              v-for="item in soloHistory"
              :key="item.id"
              class="flex items-center gap-2.5 rounded-[10px] border px-2.5 py-2 transition-colors"
              :class="
                item.id === soloCurrentId
                  ? 'border-[var(--studio-accent)] bg-[var(--studio-accent-soft)]'
                  : 'border-ink-line bg-ink-surface'
              "
            >
              <button
                type="button"
                class="flex h-7 w-7 shrink-0 items-center justify-center rounded-full border border-ink-line bg-ink-surface text-ink-secondary transition-colors hover:border-[var(--studio-accent)] hover:text-[var(--studio-accent)]"
                :aria-label="
                  item.id === soloCurrentId && soloPlaying
                    ? '暂停回听'
                    : '回听这条演播'
                "
                :title="
                  item.id === soloCurrentId && soloPlaying
                    ? '暂停回听'
                    : '回听这条演播'
                "
                @click="replayHistory(item)"
              >
                <Pause
                  v-if="item.id === soloCurrentId && soloPlaying"
                  :size="13"
                  :stroke-width="1.75"
                  aria-hidden="true"
                />
                <Play
                  v-else
                  :size="13"
                  :stroke-width="1.75"
                  aria-hidden="true"
                />
              </button>

              <div class="min-w-0 flex-1">
                <div class="flex items-center gap-1.5">
                  <span class="truncate text-xs font-medium">
                    {{ item.voiceName }}
                  </span>
                  <span
                    class="shrink-0 rounded border border-ink-line bg-ink-subtle px-1 py-0.5 text-[9px] text-ink-tertiary"
                  >
                    {{ formatLabel(item.format) }}
                  </span>
                  <span
                    v-if="item.instruction"
                    class="shrink-0 truncate text-[10px] text-ink-tertiary"
                  >
                    {{ item.instruction }}
                  </span>
                </div>
                <p
                  class="mt-0.5 truncate text-[11px] text-ink-secondary"
                  :title="item.text"
                >
                  {{ item.text }}
                </p>
              </div>

              <div class="flex shrink-0 flex-col items-end gap-0.5">
                <span class="font-mono-num text-[10px] text-ink-secondary">
                  {{ formatDuration(item.durationMs) }}
                </span>
                <span class="font-mono-num text-[9px] text-ink-tertiary">
                  {{ formatTime(item.createdAt) }}
                </span>
              </div>

              <button
                type="button"
                class="flex h-7 w-7 shrink-0 items-center justify-center rounded-lg text-ink-tertiary transition-colors hover:bg-ink-chip hover:text-ink-text"
                title="下载这条演播"
                aria-label="下载这条演播"
                @click="downloadSoloItem(item)"
              >
                <Download
                  :size="13"
                  :stroke-width="1.75"
                  aria-hidden="true"
                />
              </button>
            </div>
          </div>
        </section>
      </div>

      <!-- 多角色对话剧场 -->
      <div v-else class="flex flex-col gap-4">
        <section class="ink-card p-4">
          <div class="flex flex-wrap items-center gap-2">
            <div class="flex min-w-0 items-center gap-2">
              <span
                class="flex h-8 w-8 shrink-0 items-center justify-center rounded-lg bg-[var(--studio-accent-soft)] text-[var(--studio-accent)]"
              >
                <MessagesSquare
                  :size="16"
                  :stroke-width="1.75"
                  aria-hidden="true"
                />
              </span>
              <div class="min-w-0">
                <h2 class="text-sm font-semibold">台词行编排</h2>
                <p class="mt-0.5 text-[11px] text-ink-secondary">
                  最多 {{ MAX_DIALOGUE_LINES }} 行；合成后播放会按时间轴高亮当前台词。
                </p>
              </div>
            </div>
            <span
              class="font-mono-num rounded-full border border-ink-line bg-ink-subtle px-2 py-0.5 text-[10px] text-ink-tertiary"
            >
              {{ dialogueLineCount }} / {{ MAX_DIALOGUE_LINES }}
            </span>
            <div class="ml-auto flex flex-wrap items-center gap-1.5">
              <button
                type="button"
                class="ink-btn px-2.5 py-1.5 text-xs"
                @click="resetDialogueLines"
              >
                <Sparkles
                  :size="14"
                  :stroke-width="1.75"
                  aria-hidden="true"
                />
                示例对话
              </button>
              <button
                type="button"
                class="ink-btn px-2.5 py-1.5 text-xs"
                :disabled="dialogueLineCount >= MAX_DIALOGUE_LINES"
                @click="addDialogueLine"
              >
                <Plus :size="14" :stroke-width="1.75" aria-hidden="true" />
                新增台词行
              </button>
            </div>
          </div>

          <div class="mt-3 flex flex-wrap items-center gap-2 border-t border-ink-line pt-3">
            <span class="text-[11px] text-ink-secondary">导出格式</span>
            <div class="flex items-center gap-1">
              <button
                v-for="option in FORMAT_OPTIONS"
                :key="option.value"
                type="button"
                class="rounded-full border px-3 py-1 text-[11px] transition-colors"
                :class="
                  dialogueFormat === option.value
                    ? 'border-[var(--studio-accent)] bg-[var(--studio-accent-soft)] text-[var(--studio-accent)]'
                    : 'border-ink-line bg-ink-surface text-ink-secondary hover:text-ink-text'
                "
                :title="option.hint"
                :aria-pressed="dialogueFormat === option.value"
                @click="dialogueFormat = option.value"
              >
                {{ option.label }}
              </button>
            </div>
            <button
              type="button"
              class="ink-btn ink-btn-solid ml-auto px-3 py-1.5 text-xs"
              :disabled="dialogueBusy || dialogueLineCount === 0"
              @click="synthesizeDialogue"
            >
              <LoaderCircle
                v-if="dialogueBusy"
                :size="14"
                :stroke-width="1.75"
                class="animate-spin"
                aria-hidden="true"
              />
              <WandSparkles
                v-else
                :size="14"
                :stroke-width="1.75"
                aria-hidden="true"
              />
              {{ dialogueBusy ? "正在拼接…" : "拼接合成整段对话" }}
            </button>
          </div>
        </section>

        <!-- 整段对话播放器 -->
        <section v-if="dialogueResult" class="ink-card p-4">
          <div class="flex flex-wrap items-center gap-2">
            <div class="flex items-center gap-2">
              <span
                class="flex h-7 w-7 items-center justify-center rounded-lg bg-[var(--studio-accent-soft)] text-[var(--studio-accent)]"
              >
                <Users :size="14" :stroke-width="1.75" aria-hidden="true" />
              </span>
              <div>
                <p class="text-xs font-medium">整段对话</p>
                <p class="font-mono-num text-[10px] text-ink-tertiary">
                  {{ formatLabel(dialogueResult.format) }} · {{ dialogueDurationLabel }}
                </p>
              </div>
            </div>
            <span
              class="ml-auto rounded-full border border-ink-line bg-ink-subtle px-2 py-0.5 text-[10px] text-ink-secondary"
            >
              点击台词行可跳转播放
            </span>
            <button
              type="button"
              class="ink-btn px-2.5 py-1.5 text-xs"
              @click="downloadDialogue"
            >
              <Download
                :size="14"
                :stroke-width="1.75"
                aria-hidden="true"
              />
              下载音频
            </button>
          </div>

          <div class="mt-3 flex items-center gap-3">
            <button
              type="button"
              class="flex h-9 w-9 shrink-0 items-center justify-center rounded-full border border-[var(--studio-accent)] bg-[var(--studio-accent-soft)] text-[var(--studio-accent)] transition-colors hover:bg-[var(--studio-accent)] hover:text-white"
              :aria-label="dialoguePlaying ? '暂停整段对话' : '播放整段对话'"
              :title="dialoguePlaying ? '暂停整段对话' : '播放整段对话'"
              @click="toggleDialoguePlay"
            >
              <Pause
                v-if="dialoguePlaying"
                :size="15"
                :stroke-width="1.75"
                aria-hidden="true"
              />
              <Play
                v-else
                :size="15"
                :stroke-width="1.75"
                aria-hidden="true"
              />
            </button>
            <div class="min-w-0 flex-1">
              <WaveformCanvas
                :peaks="dialogueResult.peaks"
                :progress="dialogueProgress"
                :height="50"
                @seek="seekDialogue"
              />
            </div>
            <span
              class="font-mono-num shrink-0 text-[11px] text-ink-secondary"
            >
              {{
                formatDuration(
                  dialogueProgress *
                    (dialogueDurationSec * 1000 ||
                      dialogueResult.durationMs),
                )
              }}
            </span>
          </div>
        </section>

        <!-- 台词行 -->
        <div class="flex flex-col gap-2.5">
          <div
            v-for="(line, index) in dialogueLines"
            :key="line.id"
            class="rounded-[12px] border p-3 transition-colors"
            :class="[
              dialogueResult && activeDialogueIndex === index
                ? 'border-[var(--studio-accent)] bg-[var(--studio-accent-soft)]'
                : 'border-ink-line bg-ink-surface',
              dialogueResult ? 'cursor-pointer' : '',
            ]"
            :title="dialogueResult ? '点击跳转到这句台词' : undefined"
            @click="jumpToDialogueLine(index)"
          >
            <div class="flex flex-wrap items-center gap-2">
              <span
                class="font-mono-num w-5 shrink-0 text-[10px] text-ink-tertiary"
              >
                {{ String(index + 1).padStart(2, "0") }}
              </span>
              <SpeakerBadge :speaker="line.speaker.trim() || '未命名'" />
              <input
                v-model="line.speaker"
                type="text"
                class="ink-input w-28 shrink-0 py-1 text-xs"
                placeholder="角色名"
                aria-label="角色名"
                @click.stop
              />
              <div class="w-44 shrink-0" @click.stop>
                <VoicePicker
                  v-model="line.voiceId"
                  :voices="voices"
                  :disabled="voicesLoading || voices.length === 0"
                  compact
                  placeholder="选择音色"
                />
              </div>
              <div class="ml-auto flex items-center gap-0.5" @click.stop>
                <button
                  type="button"
                  class="flex h-7 w-7 items-center justify-center rounded-lg text-ink-tertiary transition-colors hover:bg-ink-chip hover:text-ink-text disabled:opacity-30"
                  :disabled="index === 0"
                  title="上移这一行"
                  aria-label="上移这一行"
                  @click="moveDialogueLine(index, -1)"
                >
                  <ArrowUp
                    :size="14"
                    :stroke-width="1.75"
                    aria-hidden="true"
                  />
                </button>
                <button
                  type="button"
                  class="flex h-7 w-7 items-center justify-center rounded-lg text-ink-tertiary transition-colors hover:bg-ink-chip hover:text-ink-text disabled:opacity-30"
                  :disabled="index === dialogueLineCount - 1"
                  title="下移这一行"
                  aria-label="下移这一行"
                  @click="moveDialogueLine(index, 1)"
                >
                  <ArrowDown
                    :size="14"
                    :stroke-width="1.75"
                    aria-hidden="true"
                  />
                </button>
                <button
                  type="button"
                  class="flex h-7 w-7 items-center justify-center rounded-lg text-ink-tertiary transition-colors hover:bg-ink-chip hover:text-ink-err disabled:opacity-30"
                  :disabled="dialogueLineCount <= 1"
                  title="删除这一行"
                  aria-label="删除这一行"
                  @click="removeDialogueLine(index)"
                >
                  <Trash2
                    :size="14"
                    :stroke-width="1.75"
                    aria-hidden="true"
                  />
                </button>
              </div>
            </div>

            <textarea
              v-model="line.text"
              class="ink-input mt-2 min-h-[62px] resize-y text-xs leading-relaxed"
              placeholder="输入这句台词…"
              spellcheck="false"
              aria-label="台词文本"
              @click.stop
            ></textarea>

            <div
              class="mt-2 flex flex-wrap items-center gap-2"
              @click.stop
            >
              <input
                v-model="line.instruction"
                type="text"
                class="ink-input min-w-[180px] flex-1 py-1 text-xs"
                placeholder="情绪 / 语气指令，例如：温柔亲切，压低声音"
                aria-label="情绪与语气指令"
              />
              <label
                class="flex shrink-0 items-center gap-1.5 text-[11px] text-ink-secondary"
              >
                句后停顿
                <input
                  v-model.number="line.pauseAfterMs"
                  type="number"
                  min="0"
                  :max="MAX_PAUSE_MS"
                  step="50"
                  class="ink-input font-mono-num w-20 py-1 text-right text-xs"
                  aria-label="句后停顿时长（毫秒）"
                  @change="normalizePause(line)"
                />
                <span class="text-ink-tertiary">ms</span>
              </label>
            </div>
          </div>

          <p
            v-if="dialogueLines.length === 0"
            class="rounded-[10px] border border-dashed border-ink-line px-3 py-6 text-center text-[11px] text-ink-tertiary"
          >
            还没有台词行，点击「新增台词行」或「示例对话」开始编排。
          </p>
        </div>

        <p
          class="rounded-[10px] border border-ink-line bg-ink-surface-subtle px-3 py-2 text-[11px] text-ink-tertiary"
        >
          拼接会逐行合成并按「句后停顿」插入静音；播放时高亮当前台词行，暂停后也可以直接点击任意台词行跳转。
        </p>
      </div>
    </div>
  </section>
</template>
