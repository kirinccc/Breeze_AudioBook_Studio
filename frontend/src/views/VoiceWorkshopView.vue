<script setup lang="ts">
import { computed, onBeforeUnmount, onMounted, reactive, ref } from "vue";

import {
  api,
  bridge,
  type CloneVoiceRequest,
  type CloneVoiceResult,
  type DefaultVoicePreset,
  type DesktopTask,
  type VoiceBakeRequest,
  type VoiceProfile,
} from "../api/client";
import InkSwitch from "../components/InkSwitch.vue";
import {
  appStore,
  pushToast,
  refreshEngineStatus,
  refreshTasks,
} from "../stores/appStore";

type WorkshopTab = "defaults" | "custom" | "design" | "clone";

interface PresetGroup {
  key: string;
  title: string;
  hint: string;
}

const TABS: ReadonlyArray<{ key: WorkshopTab; label: string }> = [
  { key: "defaults", label: "标准音色" },
  { key: "custom", label: "自定义音色" },
  { key: "design", label: "音色设计" },
  { key: "clone", label: "声纹克隆" },
];

const PRESET_GROUPS: ReadonlyArray<PresetGroup> = [
  { key: "narrator", title: "旁白", hint: "叙事主线，先定旁白" },
  { key: "male", title: "男声", hint: "男性角色声线" },
  { key: "female", title: "女声", hint: "女性角色声线" },
  { key: "system", title: "系统音", hint: "中性 / 特殊声线" },
];

const GENDER_LABELS: Record<string, string> = {
  M: "男",
  F: "女",
  U: "中性",
};

const AGE_LABELS: Record<string, string> = {
  youth: "少年",
  adult: "成年",
  elder: "老年",
};

const TERMINAL_STATUSES = new Set(["completed", "failed", "cancelled"]);
const AUDITION_TEXT = "你好，这是一段音色试听。愿这段声音，陪你听完整个故事。";

const activeTab = ref<WorkshopTab>("defaults");
const defaultVoices = ref<DefaultVoicePreset[]>([]);
const voices = ref<VoiceProfile[]>([]);
const presetsLoading = ref(true);
const voicesLoading = ref(false);
const selectedPresetIds = ref<Set<string>>(new Set());
const auditioningId = ref("");
const submittingBake = ref(false);
const bakeTask = ref<DesktopTask | null>(null);
const deletingId = ref("");
const designBusy = ref<"" | "preview" | "save">("");
const cloneBusy = ref(false);
const cloneFile = ref<File | null>(null);
const wavFileInput = ref<HTMLInputElement | null>(null);

const design = reactive({
  name: "",
  voice_description: "",
  gender: "U",
  age: "adult",
  tags: "",
  sample_text: "",
  seed: 42,
  is_narrator: false,
});

const clone = reactive({
  wavPath: "",
  name: "",
  refText: "",
  gender: "U",
  age: "adult",
  tags: "",
  is_narrator: false,
});

let bakeTimer: number | null = null;
let player: HTMLAudioElement | null = null;
let playerUrl = "";

const presetsByGroup = computed(() =>
  PRESET_GROUPS.map((group) => ({
    ...group,
    voices: defaultVoices.value.filter(
      (preset) => presetGroup(preset) === group.key,
    ),
  })),
);

const readyCount = computed(
  () => defaultVoices.value.filter((preset) => preset.ready).length,
);

const missingCount = computed(
  () => defaultVoices.value.filter((preset) => !preset.ready).length,
);

const selectedCount = computed(() => selectedPresetIds.value.size);

const presetIdSet = computed(() => {
  const ids = new Set<string>();
  for (const preset of defaultVoices.value) {
    ids.add(preset.voiceId);
    if (preset.existingVoiceId) {
      ids.add(preset.existingVoiceId);
    }
  }
  return ids;
});

const customVoices = computed(() =>
  voices.value.filter((voice) => !presetIdSet.value.has(voice.voice_id)),
);

const runningBakeTask = computed<DesktopTask | null>(() => {
  if (bakeTask.value && !isTerminal(bakeTask.value.status)) {
    return bakeTask.value;
  }
  return (
    appStore.tasks.find(
      (task) =>
        task.kind === "bake_voices" &&
        !isTerminal(task.status) &&
        task.task_id !== bakeTask.value?.task_id,
    ) ?? null
  );
});

const bakePercent = computed(() => {
  const task = runningBakeTask.value;
  if (!task) {
    return 0;
  }
  const progress = Number(task.progress);
  if (Number.isFinite(progress) && progress > 0) {
    return Math.min(100, Math.max(0, Math.round(progress * 100)));
  }
  if (task.total > 0) {
    return Math.min(
      100,
      Math.max(0, Math.round((task.current / task.total) * 100)),
    );
  }
  return 0;
});

function isTerminal(status: string): boolean {
  return TERMINAL_STATUSES.has(String(status ?? ""));
}

function presetGroup(preset: DefaultVoicePreset): string {
  if (preset.isNarrator) {
    return "narrator";
  }
  if (preset.gender === "M") {
    return "male";
  }
  if (preset.gender === "F") {
    return "female";
  }
  return "system";
}

function genderLabel(gender: string): string {
  return GENDER_LABELS[String(gender ?? "").toUpperCase()] ?? "中性";
}

function ageLabel(age: string): string {
  const key = String(age ?? "").toLowerCase();
  return AGE_LABELS[key] || key || "—";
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

function failureText(error: unknown): string {
  if (error instanceof Error) {
    return error.message;
  }
  return String(error);
}

async function loadDefaultVoices(silent = false): Promise<void> {
  presetsLoading.value = true;
  try {
    const response = await api.desktop.defaultVoices();
    defaultVoices.value = response.voices ?? [];
    const missing = new Set(
      defaultVoices.value
        .filter((preset) => !preset.ready)
        .map((preset) => preset.voiceId),
    );
    selectedPresetIds.value = new Set(
      [...selectedPresetIds.value].filter((voiceId) => missing.has(voiceId)),
    );
  } catch (error) {
    if (!silent) {
      pushToast(`读取标准音色失败：${failureText(error)}`, "err");
    }
  } finally {
    presetsLoading.value = false;
  }
}

async function loadVoices(silent = false): Promise<void> {
  voicesLoading.value = true;
  try {
    const response = await api.v1.listVoices({ page_size: 200 });
    voices.value = response.voices ?? [];
  } catch (error) {
    if (!silent) {
      pushToast(`读取音色库失败：${failureText(error)}`, "err");
    }
  } finally {
    voicesLoading.value = false;
  }
}

function stopPlayer(): void {
  if (player) {
    player.pause();
    player.removeAttribute("src");
    player.load();
  }
  if (playerUrl) {
    URL.revokeObjectURL(playerUrl);
    playerUrl = "";
  }
}

function playAudioUrl(url: string): void {
  if (!player) {
    player = new Audio();
  }
  player.pause();
  if (playerUrl && playerUrl !== url) {
    URL.revokeObjectURL(playerUrl);
  }
  playerUrl = url;
  player.src = url;
  void player.play().catch(() => pushToast("音频播放失败", "err"));
}

function playBase64Wav(audioBase64: string): void {
  const binary = atob(audioBase64);
  const bytes = new Uint8Array(binary.length);
  for (let index = 0; index < binary.length; index += 1) {
    bytes[index] = binary.charCodeAt(index);
  }
  playAudioUrl(
    URL.createObjectURL(new Blob([bytes], { type: "audio/wav" })),
  );
}

async function auditionPreset(preset: DefaultVoicePreset): Promise<void> {
  if (!preset.ready || auditioningId.value) {
    return;
  }
  const targetId = preset.existingVoiceId || preset.voiceId;
  auditioningId.value = preset.voiceId;
  try {
    const url = await api.v1.synthesizeStream(targetId, {
      text: preset.sampleText || AUDITION_TEXT,
    });
    playAudioUrl(url);
  } catch (error) {
    pushToast(`试听失败：${failureText(error)}`, "err");
  } finally {
    auditioningId.value = "";
  }
}

async function auditionCustom(voice: VoiceProfile): Promise<void> {
  if (auditioningId.value) {
    return;
  }
  auditioningId.value = voice.voice_id;
  try {
    const url = await api.v1.synthesizeStream(voice.voice_id, {
      text: AUDITION_TEXT,
    });
    playAudioUrl(url);
  } catch (error) {
    pushToast(`试听失败：${failureText(error)}`, "err");
  } finally {
    auditioningId.value = "";
  }
}

function togglePreset(preset: DefaultVoicePreset): void {
  if (preset.ready) {
    return;
  }
  const next = new Set(selectedPresetIds.value);
  if (next.has(preset.voiceId)) {
    next.delete(preset.voiceId);
  } else {
    next.add(preset.voiceId);
  }
  selectedPresetIds.value = next;
}

function selectMissing(): void {
  const missing = defaultVoices.value
    .filter((preset) => !preset.ready)
    .map((preset) => preset.voiceId);
  selectedPresetIds.value = new Set(missing);
  if (!missing.length) {
    pushToast("24 个标准音色都已就绪", "info");
  }
}

function stopBakeWatch(): void {
  if (bakeTimer !== null) {
    window.clearInterval(bakeTimer);
    bakeTimer = null;
  }
}

function watchBakeTask(taskId: string): void {
  stopBakeWatch();
  bakeTimer = window.setInterval(() => {
    void pollBakeTask(taskId);
  }, 1500);
}

async function pollBakeTask(taskId: string): Promise<void> {
  let task: DesktopTask;
  try {
    task = await api.desktop.getTask(taskId);
  } catch {
    return;
  }
  bakeTask.value = task;
  if (!isTerminal(task.status)) {
    return;
  }
  stopBakeWatch();
  await refreshTasks();
  await Promise.all([loadDefaultVoices(true), loadVoices(true)]);
  await refreshEngineStatus();
  if (task.status === "completed") {
    const result = task.result as {
      baked?: number;
      skipped?: number;
    } | null;
    pushToast(
      `标准音色烘焙完成：新烘焙 ${result?.baked ?? 0} 个，重启引擎后生效`,
      "ok",
    );
  } else if (task.status === "failed") {
    pushToast(
      `标准音色烘焙失败：${task.error || "未知错误"}`,
      "err",
    );
  } else {
    pushToast("标准音色烘焙任务已取消", "warn");
  }
}

async function bakeSelected(): Promise<void> {
  const voiceIds = Array.from(selectedPresetIds.value);
  if (!voiceIds.length || submittingBake.value || runningBakeTask.value) {
    return;
  }
  submittingBake.value = true;
  try {
    const task = await api.desktop.bakeDefaultVoices({ voiceIds });
    bakeTask.value = task;
    selectedPresetIds.value = new Set();
    pushToast(`已提交 ${voiceIds.length} 个标准音色烘焙任务`, "ok");
    await refreshTasks();
    watchBakeTask(task.task_id);
  } catch (error) {
    pushToast(`提交烘焙失败：${failureText(error)}`, "err");
  } finally {
    submittingBake.value = false;
  }
}

function designPayload(): VoiceBakeRequest | null {
  const name = design.name.trim();
  const description = design.voice_description.trim();
  const sampleText = design.sample_text.trim();
  if (!name) {
    pushToast("请填写音色名称", "warn");
    return null;
  }
  if (!description) {
    pushToast("请填写音色描述词", "warn");
    return null;
  }
  if (!sampleText) {
    pushToast("请填写示例文本", "warn");
    return null;
  }
  const seed = Number(design.seed);
  return {
    name,
    description,
    sample_text: sampleText,
    gender: design.gender,
    age: design.age,
    tags: splitTags(design.tags),
    seed: Number.isFinite(seed) ? Math.trunc(seed) : 42,
    is_narrator: design.is_narrator,
  };
}

async function previewDesign(): Promise<void> {
  if (designBusy.value) {
    return;
  }
  const payload = designPayload();
  if (!payload) {
    return;
  }
  designBusy.value = "preview";
  try {
    const result = await api.studio.bakeVoice({ ...payload, save: false });
    if (result.audio_base64) {
      playBase64Wav(result.audio_base64);
    } else {
      pushToast("试听已生成，但未返回音频", "warn");
    }
  } catch (error) {
    pushToast(`生成试听失败：${failureText(error)}`, "err");
  } finally {
    designBusy.value = "";
  }
}

async function saveDesign(): Promise<void> {
  if (designBusy.value) {
    return;
  }
  const payload = designPayload();
  if (!payload) {
    return;
  }
  designBusy.value = "save";
  try {
    const result = await api.studio.bakeVoice({ ...payload, save: true });
    await Promise.all([loadVoices(true), loadDefaultVoices(true)]);
    await refreshEngineStatus();
    pushToast(
      `已保存音色「${result.name || payload.name}」，重启引擎后生效`,
      "ok",
    );
  } catch (error) {
    pushToast(`保存音色失败：${failureText(error)}`, "err");
  } finally {
    designBusy.value = "";
  }
}

async function chooseWav(): Promise<void> {
  if (bridge.isAvailable()) {
    const path = await bridge.pickFile("选择参考 WAV", ["wav"]);
    if (path) {
      clone.wavPath = path;
      cloneFile.value = null;
    }
    return;
  }
  wavFileInput.value?.click();
}

function onWavFileChange(event: Event): void {
  const input = event.target as HTMLInputElement;
  const file = input.files?.[0] ?? null;
  cloneFile.value = file;
  if (file) {
    clone.wavPath = file.name;
  }
}

function onWavPathInput(): void {
  cloneFile.value = null;
}

function clonePayload(): CloneVoiceRequest | null {
  const name = clone.name.trim();
  const refText = clone.refText.trim();
  if (!name) {
    pushToast("请填写音色名称", "warn");
    return null;
  }
  if (!refText) {
    pushToast("请填写参考文本", "warn");
    return null;
  }
  return {
    name,
    refText,
    gender: clone.gender,
    age: clone.age,
    tags: splitTags(clone.tags),
    isNarrator: clone.is_narrator,
  };
}

async function submitClone(): Promise<void> {
  if (cloneBusy.value) {
    return;
  }
  const common = clonePayload();
  if (!common) {
    return;
  }
  const file = cloneFile.value;
  const wavPath = clone.wavPath.trim();
  if (!file && !wavPath) {
    pushToast("请选择或填写 WAV 文件路径", "warn");
    return;
  }
  cloneBusy.value = true;
  try {
    let result: CloneVoiceResult;
    if (file) {
      const form = new FormData();
      form.append("file", file);
      form.append("name", common.name);
      form.append("refText", common.refText);
      if (common.gender) {
        form.append("gender", common.gender);
      }
      if (common.age) {
        form.append("age", common.age);
      }
      if (common.tags?.length) {
        form.append("tags", common.tags.join(","));
      }
      form.append("isNarrator", common.isNarrator ? "true" : "false");
      result = await api.desktop.cloneVoice(form);
    } else {
      result = await api.desktop.cloneVoice({ ...common, wavPath });
    }
    await Promise.all([loadVoices(true), loadDefaultVoices(true)]);
    await refreshEngineStatus();
    pushToast(
      `声纹「${result.name || common.name}」已保存，请重启引擎后使用`,
      "ok",
    );
  } catch (error) {
    pushToast(`克隆声纹失败：${failureText(error)}`, "err");
  } finally {
    cloneBusy.value = false;
  }
}

async function deleteCustomVoice(voice: VoiceProfile): Promise<void> {
  if (deletingId.value) {
    return;
  }
  if (
    !window.confirm(
      `确定删除自定义音色「${voice.name || voice.voice_id}」吗？`,
    )
  ) {
    return;
  }
  deletingId.value = voice.voice_id;
  try {
    await api.desktop.deleteVoice(voice.voice_id);
    await Promise.all([loadVoices(true), loadDefaultVoices(true)]);
    await refreshEngineStatus();
    pushToast(
      `已删除音色「${voice.name || voice.voice_id}」，重启引擎后生效`,
      "ok",
    );
  } catch (error) {
    pushToast(`删除音色失败：${failureText(error)}`, "err");
  } finally {
    deletingId.value = "";
  }
}

onMounted(() => {
  void (async () => {
    await Promise.all([
      loadDefaultVoices(),
      loadVoices(),
      refreshTasks(),
    ]);
    const active = appStore.tasks.find(
      (task) => task.kind === "bake_voices" && !isTerminal(task.status),
    );
    if (active) {
      bakeTask.value = active;
      watchBakeTask(active.task_id);
    }
  })();
});

onBeforeUnmount(() => {
  stopBakeWatch();
  stopPlayer();
});
</script>

<template>
  <section class="flex h-full min-h-0 flex-col bg-ink-bg text-ink-text">
    <header class="border-b border-ink-line bg-ink-surface px-4 py-3">
      <div class="flex flex-wrap items-center gap-3">
        <div class="min-w-0">
          <h2 class="font-serif-book text-base">音色工坊</h2>
          <p class="font-mono-num mt-0.5 text-[11px] text-ink-secondary">
            标准 {{ defaultVoices.length }} · 就绪 {{ readyCount }} · 自定义
            {{ customVoices.length }}
          </p>
        </div>

        <nav
          class="ml-auto flex flex-wrap items-center gap-1"
          aria-label="音色工坊分区"
        >
          <button
            v-for="tab in TABS"
            :key="tab.key"
            type="button"
            class="rounded-full border px-2.5 py-1 text-[11px] transition-colors"
            :class="
              activeTab === tab.key
                ? 'border-ink-text bg-ink-chip text-ink-text'
                : 'border-ink-line text-ink-secondary hover:text-ink-text'
            "
            :aria-pressed="activeTab === tab.key"
            @click="activeTab = tab.key"
          >
            {{ tab.label }}
          </button>
        </nav>
      </div>
    </header>

    <div class="min-h-0 flex-1 overflow-y-auto px-4 py-4">
      <!-- 24 标准中文音色矩阵 -->
      <section v-if="activeTab === 'defaults'" class="ink-card p-4">
        <div class="flex flex-wrap items-center gap-2">
          <div>
            <h3 class="font-serif-book text-sm">24 标准中文音色矩阵</h3>
            <p class="font-mono-num mt-0.5 text-[11px] text-ink-secondary">
              未烘焙 {{ missingCount }} · 已选 {{ selectedCount }}
            </p>
          </div>
          <div class="ml-auto flex flex-wrap items-center gap-1.5">
            <button
              type="button"
              class="ink-btn px-2.5 py-1 text-xs"
              :disabled="presetsLoading || !missingCount"
              @click="selectMissing"
            >
              勾选全部未烘焙
            </button>
            <button
              type="button"
              class="ink-btn ink-btn-solid px-2.5 py-1 text-xs"
              :disabled="
                !selectedCount ||
                submittingBake ||
                Boolean(runningBakeTask)
              "
              @click="bakeSelected"
            >
              一键批量烘焙 ({{ selectedCount }})
            </button>
            <button
              type="button"
              class="ink-btn px-2.5 py-1 text-xs"
              :disabled="presetsLoading"
              @click="loadDefaultVoices()"
            >
              刷新
            </button>
          </div>
        </div>

        <div
          v-if="runningBakeTask"
          class="mt-3 rounded border border-ink-line bg-ink-subtle px-3 py-2"
        >
          <div class="flex flex-wrap items-center justify-between gap-2">
            <span class="text-[11px] text-ink-secondary">
              {{ runningBakeTask.message || "正在烘焙标准音色…" }}
            </span>
            <span class="font-mono-num text-[11px] text-ink-secondary">
              {{ runningBakeTask.current }} / {{ runningBakeTask.total }} ·
              {{ bakePercent }}%
            </span>
          </div>
          <div
            class="mt-1.5 h-[2px] overflow-hidden bg-ink-line"
            role="progressbar"
            :aria-valuenow="bakePercent"
            aria-valuemin="0"
            aria-valuemax="100"
          >
            <div
              class="h-full bg-ink-text transition-[width] duration-300"
              :style="{ width: `${bakePercent}%` }"
            ></div>
          </div>
        </div>

        <p
          v-if="presetsLoading"
          class="font-serif-book py-12 text-center text-sm text-ink-secondary"
        >
          正在读取标准音色…
        </p>

        <div v-else class="mt-4 flex flex-col gap-4">
          <template v-for="group in presetsByGroup" :key="group.key">
            <section v-if="group.voices.length">
              <div class="mb-1.5 flex flex-wrap items-baseline gap-2">
                <h4 class="font-serif-book text-xs">
                  {{ group.title }}
                </h4>
                <span class="font-mono-num text-[10px] text-ink-secondary">
                  {{ group.voices.length }}
                </span>
                <span class="text-[10px] text-ink-tertiary">
                  {{ group.hint }}
                </span>
              </div>

              <div
                class="grid grid-cols-1 gap-2 sm:grid-cols-2 xl:grid-cols-3"
              >
                <article
                  v-for="preset in group.voices"
                  :key="preset.voiceId"
                  class="ink-card flex flex-col gap-2 p-3"
                  :title="preset.description"
                >
                  <div class="flex items-start gap-2">
                    <input
                      type="checkbox"
                      class="mt-0.5 h-3.5 w-3.5 shrink-0 accent-ink-text"
                      :checked="selectedPresetIds.has(preset.voiceId)"
                      :disabled="preset.ready"
                      :aria-label="`选择 ${preset.name}`"
                      @change="togglePreset(preset)"
                    />
                    <div class="min-w-0 flex-1">
                      <h5
                        class="font-serif-book truncate text-sm"
                        :title="preset.name"
                      >
                        {{ preset.name }}
                      </h5>
                      <p
                        class="font-mono-num truncate text-[10px] text-ink-tertiary"
                        :title="preset.voiceId"
                      >
                        {{ preset.voiceId }}
                      </p>
                    </div>
                    <span
                      class="flex shrink-0 items-center gap-1.5 text-[10px] leading-none"
                    >
                      <span
                        class="inline-block h-1.5 w-1.5 rounded-full"
                        :class="
                          preset.ready ? 'bg-ink-ok' : 'bg-ink-line'
                        "
                        aria-hidden="true"
                      ></span>
                      <span
                        :class="
                          preset.ready
                            ? 'text-ink-secondary'
                            : 'text-ink-tertiary'
                        "
                      >
                        {{ preset.ready ? "已就绪" : "未烘焙" }}
                      </span>
                    </span>
                  </div>

                  <div class="flex flex-wrap gap-1">
                    <span
                      class="rounded-full border border-ink-line bg-ink-chip px-1.5 py-0.5 text-[10px] leading-none text-ink-secondary"
                    >
                      {{ ageLabel(preset.age) }}
                    </span>
                    <span
                      v-for="tag in preset.tags"
                      :key="tag"
                      class="rounded-full border border-ink-line px-1.5 py-0.5 text-[10px] leading-none text-ink-secondary"
                    >
                      {{ tag }}
                    </span>
                  </div>

                  <div class="mt-auto flex items-center justify-between gap-2 pt-1">
                    <span class="font-mono-num text-[10px] text-ink-tertiary">
                      seed {{ preset.seed }}
                    </span>
                    <button
                      type="button"
                      class="ink-btn px-2 py-0.5 text-[11px]"
                      :disabled="!preset.ready || Boolean(auditioningId)"
                      @click="auditionPreset(preset)"
                    >
                      {{
                        auditioningId === preset.voiceId
                          ? "试听中…"
                          : "试听"
                      }}
                    </button>
                  </div>
                </article>
              </div>
            </section>
          </template>
        </div>
      </section>

      <!-- 自定义音色列表 -->
      <section v-else-if="activeTab === 'custom'" class="ink-card p-4">
        <div class="flex flex-wrap items-center gap-2">
          <div>
            <h3 class="font-serif-book text-sm">自定义音色列表</h3>
            <p class="mt-0.5 text-[11px] text-ink-secondary">
              非标准音色的个人声纹，可试听或删除。
            </p>
          </div>
          <div class="ml-auto flex flex-wrap items-center gap-1.5">
            <span class="font-mono-num text-[11px] text-ink-secondary">
              {{ customVoices.length }} 个
            </span>
            <button
              type="button"
              class="ink-btn px-2.5 py-1 text-xs"
              :disabled="voicesLoading"
              @click="loadVoices()"
            >
              刷新
            </button>
          </div>
        </div>

        <p
          v-if="voicesLoading"
          class="font-serif-book py-12 text-center text-sm text-ink-secondary"
        >
          正在读取音色库…
        </p>
        <p
          v-else-if="!customVoices.length"
          class="font-serif-book py-12 text-center text-sm text-ink-secondary"
        >
          音色库中暂无自定义音色，可在「音色设计」或「声纹克隆」中创建。
        </p>
        <div
          v-else
          class="mt-4 grid grid-cols-1 gap-2 sm:grid-cols-2 xl:grid-cols-3"
        >
          <article
            v-for="voice in customVoices"
            :key="voice.voice_id"
            class="ink-card flex flex-col gap-2 p-3"
          >
            <div class="flex items-start justify-between gap-2">
              <div class="min-w-0">
                <h4 class="font-serif-book truncate text-sm">
                  {{ voice.name || voice.voice_id }}
                </h4>
                <p
                  class="font-mono-num truncate text-[10px] text-ink-tertiary"
                  :title="voice.voice_id"
                >
                  {{ voice.voice_id }}
                </p>
              </div>
              <span
                class="shrink-0 rounded-full border border-ink-line bg-ink-chip px-1.5 py-0.5 text-[10px] leading-none text-ink-secondary"
              >
                {{ voice.voice_type === "personal" ? "个人" : "音色" }}
              </span>
            </div>

            <p
              v-if="voice.description"
              class="font-serif-book text-xs leading-relaxed text-ink-secondary"
            >
              {{ voice.description }}
            </p>

            <div class="flex flex-wrap gap-1">
              <span
                class="rounded-full border border-ink-line bg-ink-chip px-1.5 py-0.5 text-[10px] leading-none text-ink-secondary"
              >
                {{ genderLabel(voice.gender) }}
              </span>
              <span
                class="rounded-full border border-ink-line bg-ink-chip px-1.5 py-0.5 text-[10px] leading-none text-ink-secondary"
              >
                {{ ageLabel(voice.age) }}
              </span>
              <span
                v-if="voice.is_narrator"
                class="rounded-full border border-ink-line px-1.5 py-0.5 text-[10px] leading-none text-ink-secondary"
              >
                旁白
              </span>
              <span
                v-for="tag in voice.tags"
                :key="tag"
                class="rounded-full border border-ink-line px-1.5 py-0.5 text-[10px] leading-none text-ink-secondary"
              >
                {{ tag }}
              </span>
            </div>

            <div class="mt-auto flex items-center gap-1.5 pt-1">
              <button
                type="button"
                class="ink-btn px-2 py-0.5 text-[11px]"
                :disabled="Boolean(auditioningId)"
                @click="auditionCustom(voice)"
              >
                {{
                  auditioningId === voice.voice_id ? "试听中…" : "试听"
                }}
              </button>
              <button
                type="button"
                class="ink-btn ml-auto px-2 py-0.5 text-[11px]"
                :disabled="Boolean(deletingId)"
                @click="deleteCustomVoice(voice)"
              >
                {{ deletingId === voice.voice_id ? "删除中…" : "删除" }}
              </button>
            </div>
          </article>
        </div>
      </section>

      <!-- 自定义音色设计 -->
      <section v-else-if="activeTab === 'design'" class="ink-card p-4">
        <div>
          <h3 class="font-serif-book text-sm">自定义音色设计</h3>
          <p class="mt-0.5 text-[11px] text-ink-secondary">
            用描述词塑造声线，先试听，满意后再保存至音色库。
          </p>
        </div>

        <div class="mt-4 grid grid-cols-1 gap-3 sm:grid-cols-2">
          <label class="block">
            <span class="mb-1 block text-[11px] text-ink-secondary">
              音色名称
            </span>
            <input
              v-model="design.name"
              type="text"
              class="ink-input"
              placeholder="例如：清冷御姐"
            />
          </label>

          <div class="grid grid-cols-2 gap-3">
            <label class="block">
              <span class="mb-1 block text-[11px] text-ink-secondary">
                性别
              </span>
              <select v-model="design.gender" class="ink-input">
                <option value="M">M · 男</option>
                <option value="F">F · 女</option>
                <option value="U">U · 中性</option>
              </select>
            </label>
            <label class="block">
              <span class="mb-1 block text-[11px] text-ink-secondary">
                年龄
              </span>
              <select v-model="design.age" class="ink-input">
                <option value="youth">youth · 少年</option>
                <option value="adult">adult · 成年</option>
                <option value="elder">elder · 老年</option>
              </select>
            </label>
          </div>

          <label class="block sm:col-span-2">
            <span class="mb-1 block text-[11px] text-ink-secondary">
              音色描述词
            </span>
            <textarea
              v-model="design.voice_description"
              rows="3"
              class="ink-input resize-y"
              placeholder="例如：低沉沙哑的成熟男声，语速偏慢，气息稳重，标准普通话。"
            ></textarea>
          </label>

          <label class="block">
            <span class="mb-1 block text-[11px] text-ink-secondary">
              人设标签（逗号分隔）
            </span>
            <input
              v-model="design.tags"
              type="text"
              class="ink-input"
              placeholder="例如：沉稳, 低沉, 说书"
            />
          </label>

          <label class="block">
            <span class="mb-1 block text-[11px] text-ink-secondary">
              seed
            </span>
            <input
              v-model.number="design.seed"
              type="number"
              class="ink-input font-mono-num"
            />
          </label>

          <label class="block sm:col-span-2">
            <span class="mb-1 block text-[11px] text-ink-secondary">
              示例文本
            </span>
            <textarea
              v-model="design.sample_text"
              rows="3"
              class="ink-input font-serif-book resize-y"
              placeholder="输入用于试听与烘焙的样音台词。"
            ></textarea>
          </label>

          <div class="flex items-center gap-2 sm:col-span-2">
            <InkSwitch
              v-model="design.is_narrator"
              aria-label="设为旁白音色"
            />
            <span class="text-xs text-ink-secondary">旁白音色</span>
            <span class="text-[10px] text-ink-tertiary">
              开启后会出现在旁白候选中
            </span>
          </div>
        </div>

        <div class="mt-4 flex flex-wrap items-center gap-2">
          <button
            type="button"
            class="ink-btn px-3 py-1.5 text-xs"
            :disabled="designBusy !== ''"
            @click="previewDesign"
          >
            {{ designBusy === "preview" ? "生成中…" : "试听生成" }}
          </button>
          <button
            type="button"
            class="ink-btn ink-btn-solid px-3 py-1.5 text-xs"
            :disabled="designBusy !== ''"
            @click="saveDesign"
          >
            {{ designBusy === "save" ? "保存中…" : "保存至音色库" }}
          </button>
          <span class="text-[10px] text-ink-tertiary">
            保存后需重启引擎才能在所有任务中生效。
          </span>
        </div>
      </section>

      <!-- 个人干声克隆 -->
      <section v-else class="ink-card p-4">
        <div>
          <h3 class="font-serif-book text-sm">个人干声克隆</h3>
          <p class="mt-0.5 text-[11px] text-ink-secondary">
            用一段干净人声与对应文本创建声纹，保存后需重启引擎。
          </p>
        </div>

        <div class="mt-4 grid grid-cols-1 gap-3 sm:grid-cols-2">
          <div class="sm:col-span-2">
            <span class="mb-1 block text-[11px] text-ink-secondary">
              WAV 文件路径
            </span>
            <div class="flex flex-wrap items-center gap-1.5">
              <input
                v-model="clone.wavPath"
                type="text"
                class="ink-input min-w-[220px] flex-1"
                placeholder="例如：D:\voices\sample.wav"
                @input="onWavPathInput"
              />
              <button
                type="button"
                class="ink-btn shrink-0 px-2.5 py-1.5 text-xs"
                @click="chooseWav"
              >
                选择 WAV
              </button>
              <input
                ref="wavFileInput"
                type="file"
                accept=".wav"
                class="hidden"
                @change="onWavFileChange"
              />
            </div>
            <p class="mt-1 text-[10px] leading-relaxed text-ink-tertiary">
              {{
                cloneFile
                  ? `已选择浏览器文件：${cloneFile.name}`
                  : "桌面端可直接读取本地路径；浏览器模式请通过「选择 WAV」上传。"
              }}
            </p>
          </div>

          <label class="block">
            <span class="mb-1 block text-[11px] text-ink-secondary">
              音色名称
            </span>
            <input
              v-model="clone.name"
              type="text"
              class="ink-input"
              placeholder="例如：我的旁白声"
            />
          </label>

          <div class="grid grid-cols-2 gap-3">
            <label class="block">
              <span class="mb-1 block text-[11px] text-ink-secondary">
                性别
              </span>
              <select v-model="clone.gender" class="ink-input">
                <option value="M">M · 男</option>
                <option value="F">F · 女</option>
                <option value="U">U · 中性</option>
              </select>
            </label>
            <label class="block">
              <span class="mb-1 block text-[11px] text-ink-secondary">
                年龄
              </span>
              <select v-model="clone.age" class="ink-input">
                <option value="youth">youth · 少年</option>
                <option value="adult">adult · 成年</option>
                <option value="elder">elder · 老年</option>
              </select>
            </label>
          </div>

          <label class="block sm:col-span-2">
            <span class="mb-1 block text-[11px] text-ink-secondary">
              参考文本
            </span>
            <textarea
              v-model="clone.refText"
              rows="3"
              class="ink-input font-serif-book resize-y"
              placeholder="填写与 WAV 内容逐字一致的文本。"
            ></textarea>
          </label>

          <label class="block">
            <span class="mb-1 block text-[11px] text-ink-secondary">
              标签（逗号分隔）
            </span>
            <input
              v-model="clone.tags"
              type="text"
              class="ink-input"
              placeholder="例如：旁白, 温柔"
            />
          </label>

          <div class="flex items-center gap-2">
            <InkSwitch
              v-model="clone.is_narrator"
              aria-label="设为旁白音色"
            />
            <span class="text-xs text-ink-secondary">旁白音色</span>
          </div>
        </div>

        <div class="mt-4 flex flex-wrap items-center gap-2">
          <button
            type="button"
            class="ink-btn ink-btn-solid px-3 py-1.5 text-xs"
            :disabled="cloneBusy"
            @click="submitClone"
          >
            {{ cloneBusy ? "克隆中…" : "克隆并保存声纹" }}
          </button>
          <span class="text-[10px] text-ink-tertiary">
            克隆完成后请重启引擎，让新声纹进入音色库。
          </span>
        </div>
      </section>
    </div>
  </section>
</template>
