<script setup lang="ts">
import {
  AudioLines,
  Check,
  CircleAlert,
  FileMusic,
  LoaderCircle,
  Mic,
  Pause,
  Play,
  Save,
  Sparkles,
  Square,
  TriangleAlert,
  Upload,
  WandSparkles,
} from "lucide-vue-next";
import {
  computed,
  onActivated,
  onBeforeUnmount,
  onDeactivated,
  reactive,
  ref,
} from "vue";

import {
  ApiError,
  api,
  bridge,
  type CloneInspectResponse,
  type VoiceProfile,
} from "../../api/client";
import InkSwitch from "../InkSwitch.vue";
import StudioSelect from "./StudioSelect.vue";
import StudioSlider from "./StudioSlider.vue";
import WaveformCanvas from "./WaveformCanvas.vue";
import { pushToast } from "../../stores/appStore";
import * as audioHub from "../../utils/audioHub";

interface SelectOption {
  value: string;
  label: string;
}

type Source =
  | { kind: "file"; file: File }
  | { kind: "path"; path: string };

const emit = defineEmits<{
  saved: [voice: VoiceProfile];
}>();

const GENDER_OPTIONS: SelectOption[] = [
  { value: "M", label: "男声 M" },
  { value: "F", label: "女声 F" },
  { value: "U", label: "中性 U" },
];

const AGE_OPTIONS: SelectOption[] = [
  { value: "child", label: "童声 child" },
  { value: "youth", label: "青年 youth" },
  { value: "adult", label: "成年 adult" },
  { value: "middle", label: "中年 middle" },
  { value: "elder", label: "老年 elder" },
];

const LANGUAGE_OPTIONS: SelectOption[] = [
  { value: "zh", label: "中文 zh" },
  { value: "zh-en", label: "双语 zh-en" },
  { value: "en", label: "英文 en" },
];

const CATEGORY_OPTIONS: SelectOption[] = [
  { value: "narrator", label: "旁白 narrator" },
  { value: "character", label: "角色 character" },
  { value: "podcast", label: "播客 podcast" },
  { value: "system", label: "系统 system" },
];

const MEDIA_EXTENSIONS =
  /\.(wav|mp3|m4a|aac|flac|ogg|opus|webm|mp4|mov|mkv|avi|wma|amr)$/i;

const PREVIEW_OWNER = "voice-clone-preview";
const VERIFY_OWNER = "voice-clone-verify";

const fileInput = ref<HTMLInputElement | null>(null);
const source = ref<Source | null>(null);
const sourceLabel = ref("");
const dragActive = ref(false);
const inspecting = ref(false);
const report = ref<CloneInspectResponse | null>(null);
const previewUrl = ref("");
const previewPeaks = ref<number[]>([]);
const previewProgress = ref(0);
const previewDuration = ref(0);
const previewPlaying = ref(false);
const startSec = ref(0);
const endSec = ref(0);

const recording = ref(false);
const recordSeconds = ref(0);
const transcribing = ref(false);
const cloning = ref(false);
const savedVoice = ref<{ voiceId: string; name: string } | null>(null);

const verifying = ref(false);
const verifyText = ref("你好，这是一段克隆音色的试读验证。");
const verifyUrl = ref("");
const verifyPeaks = ref<number[]>([]);
const verifyPlaying = ref(false);
const verifyProgress = ref(0);
const verifyDurationMs = ref(0);

const form = reactive({
  name: "",
  refText: "",
  gender: "U",
  age: "adult",
  language: "zh",
  category: "character",
  tags: "",
  is_narrator: false,
});

let recorder: MediaRecorder | null = null;
let recordStream: MediaStream | null = null;
let recordChunks: Blob[] = [];
let recordTimer: number | null = null;
let disposed = false;
let isViewActive = true;

const durationMax = computed(() => {
  const value = report.value?.originalDurationSec ?? 0;
  return Math.max(0.1, Math.round(value * 10) / 10);
});

const verdictTitle = computed(() => {
  if (!report.value) {
    return "";
  }
  if (report.value.verdict === "good") {
    return "体检通过，可以放心克隆";
  }
  if (report.value.verdict === "warn") {
    return "存在风险，建议裁剪或重录";
  }
  return "质量不合格，不建议直接克隆";
});

const cropHint = computed(() => {
  const trimmed = report.value?.trimmedDurationSec ?? 0;
  if (!report.value) {
    return "最佳参考长度 6–12 秒，尽量保持干净人声。";
  }
  if (trimmed < 6) {
    return "当前片段偏短，建议保留 6–12 秒以获得更稳定的声纹。";
  }
  if (trimmed > 12) {
    return "当前片段偏长，建议裁剪到 6–12 秒以减少噪声。";
  }
  return "当前长度处于 6–12 秒的最佳区间。";
});

function failureText(error: unknown): string {
  if (error instanceof Error) {
    return error.message;
  }
  return String(error);
}

function splitTags(text: string): string[] {
  const tags: string[] = [];
  for (const part of String(text ?? "").split(/[,，]/)) {
    const tag = part.trim();
    if (tag && !tags.includes(tag)) {
      tags.push(tag);
    }
  }
  return tags;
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

function formatSeconds(value: number): string {
  return Number.isFinite(value) ? value.toFixed(1) : "-";
}

function formatDb(value: number): string {
  return Number.isFinite(value) ? `${value.toFixed(1)} dB` : "-";
}

function formatPercent(value: number): string {
  return Number.isFinite(value) ? `${(value * 100).toFixed(1)}%` : "-";
}

function formatClock(seconds: number): string {
  const total = Math.max(0, Math.floor(seconds));
  const minutes = Math.floor(total / 60);
  const rest = total % 60;
  return `${String(minutes).padStart(2, "0")}:${String(rest).padStart(2, "0")}`;
}

function isMediaFile(file: File): boolean {
  if (file.type.startsWith("audio/") || file.type.startsWith("video/")) {
    return true;
  }
  return MEDIA_EXTENSIONS.test(file.name);
}

function verdictBorder(verdict: string): string {
  if (verdict === "good") {
    return "border-ink-ok";
  }
  if (verdict === "warn") {
    return "border-ink-warn";
  }
  return "border-ink-err";
}

function verdictText(verdict: string): string {
  if (verdict === "good") {
    return "text-ink-ok";
  }
  if (verdict === "warn") {
    return "text-ink-warn";
  }
  return "text-ink-err";
}

function revokePreview(): void {
  audioHub.pauseOwner(PREVIEW_OWNER);
  previewPlaying.value = false;
  previewProgress.value = 0;
  previewDuration.value = 0;
  if (previewUrl.value) {
    URL.revokeObjectURL(previewUrl.value);
    previewUrl.value = "";
  }
  previewPeaks.value = [];
}

function revokeVerify(): void {
  audioHub.pauseOwner(VERIFY_OWNER);
  verifyPlaying.value = false;
  verifyProgress.value = 0;
  if (verifyUrl.value) {
    URL.revokeObjectURL(verifyUrl.value);
    verifyUrl.value = "";
  }
  verifyPeaks.value = [];
  verifyDurationMs.value = 0;
}

async function loadPreview(inspectId: string): Promise<void> {
  const url = await api.desktop.fetchInspectWavBlobUrl(inspectId);
  if (disposed) {
    URL.revokeObjectURL(url);
    return;
  }
  revokePreview();
  previewUrl.value = url;
  previewPeaks.value = await audioHub.extractWaveformPeaks(
    `clone-inspect:${inspectId}`,
    url,
    56,
  );
}

async function runInspect(
  payload:
    | FormData
    | { filePath: string; startSec?: number; endSec?: number },
): Promise<void> {
  if (inspecting.value) {
    return;
  }
  inspecting.value = true;
  try {
    const result = await api.desktop.inspectCloneAudio(payload);
    if (disposed) {
      return;
    }
    report.value = result;
    startSec.value = 0;
    endSec.value = Math.max(0.1, Math.round(result.trimmedDurationSec * 10) / 10);
    await loadPreview(result.inspectId);
    pushToast("音频体检完成", "ok");
  } catch (error) {
    pushToast(`音频体检失败：${failureText(error)}`, "err");
  } finally {
    inspecting.value = false;
  }
}

function applyFile(file: File, label: string): void {
  if (!isMediaFile(file)) {
    pushToast("请选择音频或视频文件", "warn");
    return;
  }
  source.value = { kind: "file", file };
  sourceLabel.value = label || file.name;
  revokeVerify();
  savedVoice.value = null;
  const formData = new FormData();
  formData.append("file", file, file.name);
  void runInspect(formData);
}

function onFileChange(event: Event): void {
  const input = event.target as HTMLInputElement;
  const file = input.files?.[0] ?? null;
  input.value = "";
  if (file) {
    applyFile(file, file.name);
  }
}

function onDragOver(): void {
  dragActive.value = true;
}

function onDragLeave(): void {
  dragActive.value = false;
}

function onDrop(event: DragEvent): void {
  dragActive.value = false;
  const file = event.dataTransfer?.files?.[0] ?? null;
  if (file) {
    applyFile(file, file.name);
  }
}

async function chooseLocalFile(): Promise<void> {
  if (bridge.isAvailable()) {
    const path = await bridge.pickFile("选择音视频文件", [
      "wav",
      "mp3",
      "m4a",
      "flac",
      "ogg",
      "opus",
      "mp4",
      "mov",
      "mkv",
      "webm",
    ]);
    if (path) {
      source.value = { kind: "path", path };
      sourceLabel.value = path;
      revokeVerify();
      savedVoice.value = null;
      void runInspect({ filePath: path });
    }
    return;
  }
  fileInput.value?.click();
}

function applyCrop(): void {
  if (!source.value) {
    pushToast("请先选择音频输入", "warn");
    return;
  }
  if (endSec.value <= startSec.value) {
    pushToast("裁剪终点必须大于起点", "warn");
    return;
  }
  const start = Math.round(startSec.value * 10) / 10;
  const end = Math.round(endSec.value * 10) / 10;
  if (source.value.kind === "file") {
    const formData = new FormData();
    formData.append("file", source.value.file, source.value.file.name);
    formData.append("startSec", String(start));
    formData.append("endSec", String(end));
    void runInspect(formData);
    return;
  }
  void runInspect({
    filePath: source.value.path,
    startSec: start,
    endSec: end,
  });
}

function clearRecordTimer(): void {
  if (recordTimer !== null) {
    window.clearInterval(recordTimer);
    recordTimer = null;
  }
}

function stopStream(): void {
  if (recordStream) {
    for (const track of recordStream.getTracks()) {
      track.stop();
    }
  }
  recordStream = null;
}

function finishRecording(): void {
  const type = recorder?.mimeType || "audio/webm";
  const chunks = recordChunks;
  recordChunks = [];
  recorder = null;
  if (disposed) {
    return;
  }
  if (!chunks.length) {
    pushToast("没有录到音频，请重试", "warn");
    return;
  }
  const blob = new Blob(chunks, { type });
  const extension = type.includes("ogg")
    ? "ogg"
    : type.includes("mp4")
      ? "m4a"
      : "webm";
  const file = new File([blob], `microphone-${Date.now()}.${extension}`, {
    type,
  });
  applyFile(file, "麦克风录音");
}

function stopRecording(): void {
  clearRecordTimer();
  const active = recorder;
  if (active && active.state !== "inactive") {
    try {
      active.stop();
    } catch {
      // Stopping an already-halted recorder is harmless.
    }
  }
  recording.value = false;
  stopStream();
}

async function toggleRecord(): Promise<void> {
  if (recording.value) {
    stopRecording();
    return;
  }
  if (
    typeof navigator === "undefined" ||
    !navigator.mediaDevices?.getUserMedia ||
    typeof MediaRecorder === "undefined"
  ) {
    pushToast("当前环境不支持麦克风录音，请上传音频文件", "warn");
    return;
  }
  try {
    const stream = await navigator.mediaDevices.getUserMedia({ audio: true });
    if (disposed) {
      for (const track of stream.getTracks()) {
        track.stop();
      }
      return;
    }
    recordStream = stream;
    recordChunks = [];
    const mime = MediaRecorder.isTypeSupported("audio/webm")
      ? "audio/webm"
      : "";
    const options: MediaRecorderOptions = mime ? { mimeType: mime } : {};
    const active = new MediaRecorder(stream, options);
    recorder = active;
    active.ondataavailable = (event: BlobEvent) => {
      if (event.data && event.data.size > 0) {
        recordChunks.push(event.data);
      }
    };
    active.onstop = () => {
      finishRecording();
    };
    active.start();
    recording.value = true;
    recordSeconds.value = 0;
    recordTimer = window.setInterval(() => {
      recordSeconds.value += 1;
      if (recordSeconds.value >= 60) {
        stopRecording();
      }
    }, 1000);
  } catch (error) {
    stopStream();
    pushToast(`无法访问麦克风：${failureText(error)}`, "err");
  }
}

function previewCallbacks(): audioHub.AudioPlayCallbacks {
  return {
    onPlay: () => {
      previewPlaying.value = true;
    },
    onPause: () => {
      previewPlaying.value = false;
    },
    onEnded: () => {
      previewPlaying.value = false;
      previewProgress.value = 0;
    },
    onTimeUpdate: (current: number, duration: number) => {
      previewDuration.value = duration > 0 ? duration : previewDuration.value;
      previewProgress.value =
        duration > 0 ? Math.min(1, current / duration) : 0;
    },
    onError: (reason: string) => {
      previewPlaying.value = false;
      pushToast(`体检音频播放失败：${reason}`, "err");
    },
  };
}

function togglePreview(): void {
  if (!previewUrl.value) {
    return;
  }
  if (previewPlaying.value) {
    audioHub.pauseOwner(PREVIEW_OWNER);
    return;
  }
  void audioHub.playExclusive(
    PREVIEW_OWNER,
    previewUrl.value,
    1,
    previewCallbacks(),
  );
}

function seekPreview(ratio: number): void {
  previewProgress.value = ratio;
  audioHub.seekOwner(PREVIEW_OWNER, ratio * previewDuration.value);
}

async function transcribe(): Promise<void> {
  if (!report.value || transcribing.value) {
    return;
  }
  transcribing.value = true;
  try {
    const result = await api.desktop.transcribeCloneInspect(
      report.value.inspectId,
    );
    form.refText = result.text.trim();
    pushToast(
      form.refText
        ? `已用 ${result.model} 自动转写参考文本`
        : "转写结果为空，请手动填写参考文本",
      form.refText ? "ok" : "warn",
    );
  } catch (error) {
    if (error instanceof ApiError && error.status === 501) {
      pushToast("自动转写需要安装 faster-whisper，可手动填写参考文本", "warn");
    } else {
      pushToast(`自动转写失败：${failureText(error)}`, "err");
    }
  } finally {
    transcribing.value = false;
  }
}

async function submitClone(): Promise<void> {
  if (cloning.value) {
    return;
  }
  if (!report.value) {
    pushToast("请先上传并完成音频体检", "warn");
    return;
  }
  const name = form.name.trim();
  if (!name) {
    pushToast("请填写音色名称", "warn");
    return;
  }
  const refText = form.refText.trim();
  if (!refText) {
    pushToast("请填写参考文本", "warn");
    return;
  }
  cloning.value = true;
  try {
    const result = await api.desktop.cloneVoice({
      inspectId: report.value.inspectId,
      name,
      refText,
      gender: form.gender,
      age: form.age,
      language: form.language,
      category: form.category,
      tags: splitTags(form.tags),
      isNarrator: form.is_narrator,
    });
    savedVoice.value = {
      voiceId: result.voice_id,
      name: result.name || name,
    };
    revokeVerify();
    pushToast(`声纹「${savedVoice.value.name}」已保存，请重启引擎后使用`, "ok");
    if (result.voice) {
      emit("saved", result.voice);
    }
  } catch (error) {
    pushToast(`克隆声纹失败：${failureText(error)}`, "err");
  } finally {
    cloning.value = false;
  }
}

function verifyCallbacks(): audioHub.AudioPlayCallbacks {
  return {
    onPlay: () => {
      verifyPlaying.value = true;
    },
    onPause: () => {
      verifyPlaying.value = false;
    },
    onEnded: () => {
      verifyPlaying.value = false;
      verifyProgress.value = 0;
    },
    onTimeUpdate: (current: number, duration: number) => {
      verifyProgress.value =
        duration > 0 ? Math.min(1, current / duration) : 0;
    },
    onError: (reason: string) => {
      verifyPlaying.value = false;
      pushToast(`验证试读播放失败：${reason}`, "err");
    },
  };
}

function toggleVerify(): void {
  if (!verifyUrl.value) {
    return;
  }
  if (verifyPlaying.value) {
    audioHub.pauseOwner(VERIFY_OWNER);
    return;
  }
  void audioHub.playExclusive(
    VERIFY_OWNER,
    verifyUrl.value,
    1,
    verifyCallbacks(),
  );
}

function seekVerify(ratio: number): void {
  verifyProgress.value = ratio;
  audioHub.seekOwner(VERIFY_OWNER, ratio * (verifyDurationMs.value / 1000));
}

async function runVerify(): Promise<void> {
  if (!savedVoice.value || verifying.value) {
    return;
  }
  const text = verifyText.value.trim();
  if (!text) {
    pushToast("请输入试读短句", "warn");
    return;
  }
  verifying.value = true;
  try {
    const result = await api.desktop.playgroundSynthesize({
      voiceId: savedVoice.value.voiceId,
      text,
      format: "wav",
    });
    if (disposed) {
      return;
    }
    const url = base64ToBlobUrl(result.audioBase64, result.mimeType);
    revokeVerify();
    verifyUrl.value = url;
    verifyDurationMs.value = result.durationMs;
    verifyPeaks.value = await audioHub.extractWaveformPeaks(
      `clone-verify:${savedVoice.value.voiceId}:${result.seed}:${Date.now()}`,
      url,
      48,
    );
    if (disposed || !isViewActive) {
      return;
    }
    void audioHub.playExclusive(
      VERIFY_OWNER,
      url,
      1,
      verifyCallbacks(),
    );
  } catch (error) {
    pushToast(`试读合成失败：${failureText(error)}`, "err");
  } finally {
    verifying.value = false;
  }
}

onActivated(() => {
  isViewActive = true;
});

onDeactivated(() => {
  isViewActive = false;
  if (recording.value) {
    stopRecording();
  }
  audioHub.pauseOwner(PREVIEW_OWNER);
  audioHub.pauseOwner(VERIFY_OWNER);
});

onBeforeUnmount(() => {
  disposed = true;
  clearRecordTimer();
  const active = recorder;
  recorder = null;
  if (active && active.state !== "inactive") {
    active.ondataavailable = null;
    active.onstop = null;
    try {
      active.stop();
    } catch {
      // The recorder may already be inactive.
    }
  }
  recording.value = false;
  stopStream();
  revokePreview();
  revokeVerify();
});
</script>

<template>
  <section class="flex flex-col gap-3">
    <div class="ink-card p-4">
      <div class="flex items-center gap-2">
        <span
          class="flex h-8 w-8 items-center justify-center rounded-lg bg-[var(--studio-accent-soft)] text-[var(--studio-accent)]"
        >
          <AudioLines :size="16" :stroke-width="1.75" aria-hidden="true" />
        </span>
        <div class="min-w-0">
          <h2 class="text-sm font-semibold">智能声纹克隆向导</h2>
          <p class="mt-0.5 text-[11px] text-ink-secondary">
            上传或直录音频，自动转码体检、裁剪、转写，再一键克隆保存。
          </p>
        </div>
      </div>

      <div
        class="mt-4 rounded-[12px] border border-dashed px-4 py-5 text-center transition-colors"
        :class="
          dragActive
            ? 'border-[var(--studio-accent)] bg-[var(--studio-accent-soft)]'
            : 'border-ink-line bg-ink-surface-subtle'
        "
        @dragover.prevent="onDragOver"
        @dragenter.prevent="onDragOver"
        @dragleave.prevent="onDragLeave"
        @drop.prevent="onDrop"
      >
        <FileMusic
          :size="22"
          :stroke-width="1.75"
          class="mx-auto text-ink-tertiary"
          aria-hidden="true"
        />
        <p class="mt-2 text-xs text-ink-secondary">
          拖拽音视频文件到这里，或从本地选择
        </p>
        <p class="mt-1 text-[10px] text-ink-tertiary">
          支持 wav / mp3 / m4a / flac / ogg / mp4 / mov 等，服务端统一转码为 24kHz WAV。
        </p>
        <div class="mt-3 flex flex-wrap items-center justify-center gap-2">
          <button
            type="button"
            class="ink-btn px-2.5 py-1.5 text-xs"
            :disabled="inspecting || recording"
            @click="chooseLocalFile"
          >
            <Upload :size="14" :stroke-width="1.75" aria-hidden="true" />
            选择文件
          </button>
          <button
            type="button"
            class="ink-btn px-2.5 py-1.5 text-xs"
            :class="{ 'border-ink-err text-ink-err': recording }"
            :disabled="inspecting"
            @click="toggleRecord"
          >
            <Square
              v-if="recording"
              :size="14"
              :stroke-width="1.75"
              aria-hidden="true"
            />
            <Mic v-else :size="14" :stroke-width="1.75" aria-hidden="true" />
            {{
              recording
                ? `停止录音 ${formatClock(recordSeconds)}`
                : "麦克风直录"
            }}
          </button>
        </div>
        <input
          ref="fileInput"
          type="file"
          accept="audio/*,video/*"
          class="hidden"
          @change="onFileChange"
        />
        <p
          v-if="sourceLabel"
          class="mt-2 truncate text-[10px] text-ink-tertiary"
          :title="sourceLabel"
        >
          当前输入：{{ sourceLabel }}
        </p>
      </div>

      <p
        v-if="inspecting"
        class="mt-3 flex items-center gap-2 text-[11px] text-ink-secondary"
      >
        <LoaderCircle
          class="animate-spin"
          :size="14"
          :stroke-width="1.75"
          aria-hidden="true"
        />
        正在转码并体检音频…
      </p>
    </div>

    <div v-if="report" class="ink-card p-4">
      <div
        class="flex flex-wrap items-center gap-2 rounded-[10px] border px-3 py-2.5"
        :class="verdictBorder(report.verdict)"
      >
        <CircleAlert
          v-if="report.verdict === 'bad'"
          :size="16"
          :stroke-width="1.75"
          :class="verdictText(report.verdict)"
          aria-hidden="true"
        />
        <TriangleAlert
          v-else-if="report.verdict === 'warn'"
          :size="16"
          :stroke-width="1.75"
          :class="verdictText(report.verdict)"
          aria-hidden="true"
        />
        <Check
          v-else
          :size="16"
          :stroke-width="1.75"
          :class="verdictText(report.verdict)"
          aria-hidden="true"
        />
        <span
          class="text-xs font-medium"
          :class="verdictText(report.verdict)"
        >
          {{ verdictTitle }}
        </span>
        <span
          class="font-mono-num ml-auto rounded-full border border-ink-line bg-ink-chip px-2 py-0.5 text-[10px] text-ink-secondary"
        >
          {{ report.verdict.toUpperCase() }}
        </span>
      </div>

      <div class="mt-3 grid grid-cols-2 gap-2 sm:grid-cols-3">
        <div class="rounded-[10px] border border-ink-line bg-ink-surface-subtle px-2.5 py-2">
          <p class="text-[10px] text-ink-tertiary">原始时长</p>
          <p class="font-mono-num mt-0.5 text-xs text-ink-text">
            {{ formatSeconds(report.originalDurationSec) }} s
          </p>
        </div>
        <div class="rounded-[10px] border border-ink-line bg-ink-surface-subtle px-2.5 py-2">
          <p class="text-[10px] text-ink-tertiary">体检时长</p>
          <p class="font-mono-num mt-0.5 text-xs text-ink-text">
            {{ formatSeconds(report.trimmedDurationSec) }} s
          </p>
        </div>
        <div class="rounded-[10px] border border-ink-line bg-ink-surface-subtle px-2.5 py-2">
          <p class="text-[10px] text-ink-tertiary">采样率 / 声道</p>
          <p class="font-mono-num mt-0.5 text-xs text-ink-text">
            {{ report.sampleRate }} Hz · {{ report.channels }} ch
          </p>
        </div>
        <div class="rounded-[10px] border border-ink-line bg-ink-surface-subtle px-2.5 py-2">
          <p class="text-[10px] text-ink-tertiary">RMS</p>
          <p class="font-mono-num mt-0.5 text-xs text-ink-text">
            {{ formatDb(report.rmsDb) }}
          </p>
        </div>
        <div class="rounded-[10px] border border-ink-line bg-ink-surface-subtle px-2.5 py-2">
          <p class="text-[10px] text-ink-tertiary">峰值</p>
          <p class="font-mono-num mt-0.5 text-xs text-ink-text">
            {{ formatDb(report.peakDb) }}
          </p>
        </div>
        <div class="rounded-[10px] border border-ink-line bg-ink-surface-subtle px-2.5 py-2">
          <p class="text-[10px] text-ink-tertiary">削波 / 静音</p>
          <p class="font-mono-num mt-0.5 text-xs text-ink-text">
            {{ formatPercent(report.clippingRatio) }} ·
            {{ formatPercent(report.silenceRatio) }}
          </p>
        </div>
      </div>

      <ul
        v-if="report.issues.length"
        class="mt-3 flex flex-col gap-1 rounded-[10px] border border-ink-line bg-ink-surface-subtle px-3 py-2"
      >
        <li
          v-for="(issue, index) in report.issues"
          :key="`${index}-${issue}`"
          class="flex items-start gap-1.5 text-[11px] text-ink-secondary"
        >
          <TriangleAlert
            :size="12"
            :stroke-width="1.75"
            class="mt-0.5 shrink-0 text-ink-warn"
            aria-hidden="true"
          />
          <span>{{ issue }}</span>
        </li>
      </ul>

      <div class="mt-3 rounded-[10px] border border-ink-line bg-ink-surface-subtle px-3 py-3">
        <div class="flex flex-wrap items-center gap-2">
          <span class="text-[11px] font-medium text-ink-text">波形与裁剪</span>
          <span class="text-[10px] text-ink-tertiary">{{ cropHint }}</span>
          <div class="ml-auto flex items-center gap-1">
            <button
              type="button"
              class="flex h-7 w-7 items-center justify-center rounded-full border border-ink-line bg-ink-surface text-ink-text transition-colors hover:bg-ink-chip disabled:opacity-40"
              :disabled="!previewUrl"
              :title="previewPlaying ? '暂停预览' : '播放预览'"
              :aria-label="previewPlaying ? '暂停预览' : '播放预览'"
              @click="togglePreview"
            >
              <Pause
                v-if="previewPlaying"
                :size="12"
                :stroke-width="1.75"
                aria-hidden="true"
              />
              <Play v-else :size="12" :stroke-width="1.75" aria-hidden="true" />
            </button>
          </div>
        </div>

        <div class="mt-2">
          <WaveformCanvas
            v-if="previewPeaks.length"
            :peaks="previewPeaks"
            :progress="previewProgress"
            :height="44"
            @seek="seekPreview"
          />
          <div
            v-else
            class="flex h-[44px] items-center justify-center text-[10px] text-ink-tertiary"
          >
            {{
              inspecting ? "正在生成波形…" : "上传音频后显示波形"
            }}
          </div>
        </div>

        <div class="mt-2 grid grid-cols-1 gap-3 sm:grid-cols-2">
          <StudioSlider
            v-model="startSec"
            :min="0"
            :max="durationMax"
            :step="0.1"
            label="裁剪起点"
            unit="s"
          />
          <StudioSlider
            v-model="endSec"
            :min="0"
            :max="durationMax"
            :step="0.1"
            label="裁剪终点"
            unit="s"
          />
        </div>

        <div class="mt-2 flex flex-wrap items-center gap-2">
          <button
            type="button"
            class="ink-btn px-2.5 py-1.5 text-xs"
            :disabled="!source || inspecting || endSec <= startSec"
            @click="applyCrop"
          >
            <LoaderCircle
              v-if="inspecting"
              class="animate-spin"
              :size="13"
              :stroke-width="1.75"
              aria-hidden="true"
            />
            <WandSparkles v-else :size="13" :stroke-width="1.75" aria-hidden="true" />
            应用裁剪并重新体检
          </button>
          <span class="font-mono-num text-[10px] text-ink-tertiary">
            {{ formatSeconds(startSec) }} s – {{ formatSeconds(endSec) }} s
          </span>
        </div>
      </div>
    </div>

    <div v-if="report" class="ink-card p-4">
      <div class="flex flex-wrap items-center gap-2">
        <h3 class="text-xs font-semibold">声纹信息</h3>
        <button
          type="button"
          class="ink-btn ml-auto px-2.5 py-1 text-[11px]"
          :disabled="transcribing"
          @click="transcribe"
        >
          <LoaderCircle
            v-if="transcribing"
            class="animate-spin"
            :size="13"
            :stroke-width="1.75"
            aria-hidden="true"
          />
          <Sparkles v-else :size="13" :stroke-width="1.75" aria-hidden="true" />
          {{ transcribing ? "转写中…" : "自动转写参考文本" }}
        </button>
      </div>

      <div class="mt-3 grid grid-cols-1 gap-3 sm:grid-cols-2">
        <label class="block">
          <span class="mb-1 block text-[11px] text-ink-secondary">
            音色名称
          </span>
          <input
            v-model="form.name"
            type="text"
            class="ink-input"
            placeholder="例如：我的旁白声"
          />
        </label>

        <div class="grid grid-cols-2 gap-3">
          <div>
            <span class="mb-1 block text-[11px] text-ink-secondary">性别</span>
            <StudioSelect
              v-model="form.gender"
              :options="GENDER_OPTIONS"
              aria-label="选择性别"
            />
          </div>
          <div>
            <span class="mb-1 block text-[11px] text-ink-secondary">年龄</span>
            <StudioSelect
              v-model="form.age"
              :options="AGE_OPTIONS"
              aria-label="选择年龄"
            />
          </div>
        </div>

        <div class="grid grid-cols-2 gap-3">
          <div>
            <span class="mb-1 block text-[11px] text-ink-secondary">语种</span>
            <StudioSelect
              v-model="form.language"
              :options="LANGUAGE_OPTIONS"
              aria-label="选择语种"
            />
          </div>
          <div>
            <span class="mb-1 block text-[11px] text-ink-secondary">分类</span>
            <StudioSelect
              v-model="form.category"
              :options="CATEGORY_OPTIONS"
              aria-label="选择分类"
            />
          </div>
        </div>

        <label class="block">
          <span class="mb-1 block text-[11px] text-ink-secondary">
            标签（逗号分隔）
          </span>
          <input
            v-model="form.tags"
            type="text"
            class="ink-input"
            placeholder="例如：旁白, 温柔"
          />
        </label>

        <label class="block sm:col-span-2">
          <span class="mb-1 block text-[11px] text-ink-secondary">
            参考文本
          </span>
          <textarea
            v-model="form.refText"
            rows="3"
            class="ink-input resize-y"
            placeholder="填写与音频内容逐字一致的文本，或点击自动转写。"
          ></textarea>
        </label>

        <div class="flex items-center gap-2 sm:col-span-2">
          <InkSwitch
            v-model="form.is_narrator"
            aria-label="设为旁白音色"
          />
          <span class="text-xs text-ink-secondary">旁白音色</span>
        </div>
      </div>

      <div class="mt-4 flex flex-wrap items-center gap-2">
        <button
          type="button"
          class="ink-btn ink-btn-solid px-3 py-1.5 text-xs"
          :disabled="cloning"
          @click="submitClone"
        >
          <LoaderCircle
            v-if="cloning"
            class="animate-spin"
            :size="14"
            :stroke-width="1.75"
            aria-hidden="true"
          />
          <Save v-else :size="14" :stroke-width="1.75" aria-hidden="true" />
          {{ cloning ? "克隆中…" : "克隆并保存声纹" }}
        </button>
        <span class="text-[10px] text-ink-tertiary">
          保存后需重启引擎，让新声纹进入音色库。
        </span>
      </div>
    </div>

    <div v-if="savedVoice" class="ink-card p-4">
      <div class="flex flex-wrap items-center gap-2">
        <span
          class="flex h-7 w-7 items-center justify-center rounded-lg bg-[var(--studio-accent-soft)] text-[var(--studio-accent)]"
        >
          <Sparkles :size="14" :stroke-width="1.75" aria-hidden="true" />
        </span>
        <div class="min-w-0">
          <h3 class="text-xs font-semibold">立即试读验证</h3>
          <p class="truncate text-[10px] text-ink-tertiary">
            {{ savedVoice.name }} · {{ savedVoice.voiceId }}
          </p>
        </div>
      </div>

      <div class="mt-3 flex flex-col gap-2">
        <div class="flex flex-wrap items-center gap-2">
          <input
            v-model="verifyText"
            type="text"
            class="ink-input min-w-[220px] flex-1 text-xs"
            placeholder="输入一句短台词，验证克隆效果"
          />
          <button
            type="button"
            class="ink-btn ink-btn-solid shrink-0 px-2.5 py-1.5 text-xs"
            :disabled="verifying"
            @click="runVerify"
          >
            <LoaderCircle
              v-if="verifying"
              class="animate-spin"
              :size="13"
              :stroke-width="1.75"
              aria-hidden="true"
            />
            <Play v-else :size="13" :stroke-width="1.75" aria-hidden="true" />
            {{ verifying ? "合成中…" : "试读验证" }}
          </button>
        </div>

        <div v-if="verifyUrl" class="rounded-[10px] border border-ink-line bg-ink-surface-subtle px-3 py-2">
          <div class="flex items-center gap-2">
            <button
              type="button"
              class="flex h-7 w-7 items-center justify-center rounded-full border border-ink-line bg-ink-surface text-ink-text transition-colors hover:bg-ink-chip"
              :title="verifyPlaying ? '暂停验证音频' : '播放验证音频'"
              :aria-label="verifyPlaying ? '暂停验证音频' : '播放验证音频'"
              @click="toggleVerify"
            >
              <Pause
                v-if="verifyPlaying"
                :size="12"
                :stroke-width="1.75"
                aria-hidden="true"
              />
              <Play v-else :size="12" :stroke-width="1.75" aria-hidden="true" />
            </button>
            <span class="font-mono-num text-[10px] text-ink-tertiary">
              {{ verifyDurationMs }} ms
            </span>
          </div>
          <div class="mt-1.5">
            <WaveformCanvas
              v-if="verifyPeaks.length"
              :peaks="verifyPeaks"
              :progress="verifyProgress"
              :height="32"
              @seek="seekVerify"
            />
          </div>
        </div>
      </div>
    </div>
  </section>
</template>
