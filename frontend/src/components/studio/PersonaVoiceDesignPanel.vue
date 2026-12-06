<script setup lang="ts">
import { ChevronDown, ChevronUp, LoaderCircle, Pause, Play, RefreshCw, Save, Sparkles } from "lucide-vue-next";
import { onBeforeUnmount, onDeactivated, ref, watch } from "vue";
import { api, type PersonaDesignBrief, type PersonaVoiceCandidate, type VoiceProfile } from "../../api/client";
import * as audioHub from "../../utils/audioHub";
const props = defineProps<{
  bookHash: string;
  characterName: string;
  contentDigest?: string;
}>();
const emit = defineEmits<{ saved: [voice: VoiceProfile] }>();

const OWNER = "persona-voice-design";
const GENDERS = [{ value: "M", label: "男声" }, { value: "F", label: "女声" }, { value: "U", label: "中性" }];
const AGES = [{ value: "child", label: "童声" }, { value: "youth", label: "青年" }, { value: "adult", label: "成年" }, { value: "middle", label: "中年" }, { value: "elder", label: "老年" }];

const expanded = ref(false), analyzing = ref(false), generating = ref(false);
const savingId = ref(""), loadingId = ref(""), playingId = ref(""), savedId = ref("");
const errorMessage = ref("");
const brief = ref<PersonaDesignBrief | null>(null);
const name = ref(""), description = ref(""), sampleText = ref(""), gender = ref("U"), age = ref("adult");
const candidates = ref<PersonaVoiceCandidate[]>([]);
const previewUrls = new Map<string, string>();

let disposed = false;
let session = 0;
let briefToken = 0;
let designToken = 0;

const failureText = (error: unknown): string => error instanceof Error ? error.message : String(error);

function releasePreviews(): void {
  session += 1;
  audioHub.pauseOwner(OWNER);
  for (const url of previewUrls.values()) URL.revokeObjectURL(url);
  previewUrls.clear();
  loadingId.value = playingId.value = "";
}

function reset(): void {
  session += 1;
  briefToken += 1;
  designToken += 1;
  releasePreviews();
  expanded.value = analyzing.value = generating.value = false;
  savingId.value = savedId.value = errorMessage.value = "";
  brief.value = null;
  candidates.value = [];
  name.value = description.value = sampleText.value = "";
  gender.value = "U";
  age.value = "adult";
}

function applyBrief(value: PersonaDesignBrief): void {
  brief.value = value;
  name.value = value.suggestedName || `${props.characterName}·人设音色`;
  description.value = value.voiceDescription || "";
  sampleText.value = value.sampleText || "";
  gender.value = value.gender || "U";
  age.value = value.age || "adult";
}

async function analyze(): Promise<void> {
  if (analyzing.value || !props.bookHash || !props.characterName) return;
  const token = ++briefToken;
  analyzing.value = true;
  errorMessage.value = "";
  try {
    const result = await api.desktop.analyzeCastPersona(props.bookHash, props.characterName, props.contentDigest);
    if (!disposed && token === briefToken) applyBrief(result);
  } catch (error) {
    if (token === briefToken) errorMessage.value = `人设分析失败：${failureText(error)}`;
  } finally {
    if (token === briefToken) analyzing.value = false;
  }
}

async function toggle(): Promise<void> {
  expanded.value = !expanded.value;
  if (!expanded.value) {
    audioHub.pauseOwner(OWNER);
    playingId.value = "";
  } else if (!brief.value) {
    await analyze();
  }
}

async function generate(): Promise<void> {
  if (generating.value) return;
  if (!description.value.trim()) { errorMessage.value = "请先填写音色描述"; return; }
  if (!sampleText.value.trim()) { errorMessage.value = "请先填写中性试听句"; return; }
  const token = ++designToken;
  releasePreviews();
  const current = session;
  generating.value = true;
  errorMessage.value = "";
  savedId.value = "";
  try {
    const response = await api.desktop.designCastByPersona(props.bookHash, props.characterName, {
      contentDigest: props.contentDigest,
      voiceDescription: description.value.trim(),
      sampleText: sampleText.value.trim(),
      gender: gender.value,
      age: age.value,
      count: 3,
    });
    if (disposed || token !== designToken || current !== session) return;
    candidates.value = Array.isArray(response.candidates) ? response.candidates : [];
    if (!candidates.value.length) errorMessage.value = "没有生成可用的候选音色";
  } catch (error) {
    if (token === designToken) errorMessage.value = `生成候选失败：${failureText(error)}`;
  } finally {
    if (token === designToken) generating.value = false;
  }
}

async function togglePlay(candidate: PersonaVoiceCandidate): Promise<void> {
  const id = candidate.previewId;
  if (playingId.value === id) {
    audioHub.pauseOwner(OWNER);
    playingId.value = "";
    return;
  }
  const token = session;
  loadingId.value = id;
  errorMessage.value = "";
  try {
    const cached = previewUrls.get(id);
    const url = cached ?? (await api.desktop.fetchPreviewAudioBlobUrl(id));
    if (!cached) {
      if (disposed || token !== session) { URL.revokeObjectURL(url); return; }
      previewUrls.set(id, url);
    }
    if (disposed || token !== session) return;
    await audioHub.playExclusive(OWNER, url, 1, {
      onPlay: () => { loadingId.value = ""; playingId.value = id; },
      onPause: () => { if (playingId.value === id) playingId.value = ""; },
      onEnded: () => { if (playingId.value === id) playingId.value = ""; },
      onError: (reason: string) => { playingId.value = ""; errorMessage.value = `试听失败：${reason}`; },
    });
  } catch (error) {
    if (token === session) errorMessage.value = `试听失败：${failureText(error)}`;
  } finally {
    if (loadingId.value === id) loadingId.value = "";
  }
}

async function save(candidate: PersonaVoiceCandidate): Promise<void> {
  if (savingId.value) return;
  const voiceName = name.value.trim();
  if (!voiceName) { errorMessage.value = "请先填写音色名称"; return; }
  savingId.value = candidate.previewId;
  errorMessage.value = "";
  try {
    const result = await api.desktop.savePreviewVoice({
      previewId: candidate.previewId,
      name: voiceName,
      description: description.value.trim(),
      gender: gender.value,
      age: age.value,
      language: "zh",
      category: "character",
    });
    if (!disposed) {
      savedId.value = candidate.previewId;
      emit("saved", result.voice);
    }
  } catch (error) {
    errorMessage.value = `固化失败：${failureText(error)}`;
  } finally {
    if (savingId.value === candidate.previewId) savingId.value = "";
  }
}

watch(() => [props.bookHash, props.characterName, props.contentDigest], () => reset());

onDeactivated(() => {
  audioHub.pauseOwner(OWNER);
  playingId.value = "";
});

onBeforeUnmount(() => {
  disposed = true;
  session += 1;
  briefToken += 1;
  designToken += 1;
  audioHub.pauseOwner(OWNER);
  for (const url of previewUrls.values()) URL.revokeObjectURL(url);
  previewUrls.clear();
});
</script>

<template>
  <div>
    <button type="button" class="flex w-full items-center justify-between gap-2 text-left" :aria-expanded="expanded" @click="toggle">
      <span class="flex min-w-0 items-center gap-1.5">
        <Sparkles class="text-studio-accent" :size="14" :stroke-width="1.75" aria-hidden="true" />
        <span class="text-xs font-semibold">按小说人设量身捏音色</span>
        <span class="text-[10px] text-ink-tertiary">分析人设 → 3 个候选 → 固化选中</span>
      </span>
      <ChevronUp v-if="expanded" class="shrink-0 text-ink-tertiary" :size="14" :stroke-width="1.75" aria-hidden="true" />
      <ChevronDown v-else class="shrink-0 text-ink-tertiary" :size="14" :stroke-width="1.75" aria-hidden="true" />
    </button>

    <div v-if="expanded" class="mt-3 rounded-xl border border-ink-line bg-ink-surface-subtle p-3">
      <div class="flex flex-wrap items-center justify-between gap-2">
        <div class="flex items-center gap-1.5">
          <span class="rounded border border-studio-accent bg-studio-accent-soft px-1.5 text-[10px] leading-4 text-studio-accent">{{ brief ? (brief.usedLlm ? "AI 分析" : "规则生成") : "待分析" }}</span>
          <span class="text-[11px] text-ink-secondary">角色人设卡与代表台词分析</span>
        </div>
        <button type="button" class="ink-btn gap-1 rounded-lg px-2 py-1 text-[11px]" :disabled="analyzing" @click="analyze">
          <LoaderCircle v-if="analyzing" class="animate-spin" :size="12" :stroke-width="1.75" aria-hidden="true" />
          <RefreshCw v-else :size="12" :stroke-width="1.75" aria-hidden="true" />
          重新分析人设
        </button>
      </div>

      <p v-if="analyzing" class="mt-2 flex items-center gap-1.5 text-[11px] text-ink-secondary">
        <LoaderCircle class="animate-spin" :size="12" :stroke-width="1.75" aria-hidden="true" />
        正在读取角色卡片与代表台词…
      </p>
      <p v-if="errorMessage" class="mt-2 whitespace-pre-wrap break-all text-[11px] text-ink-err">{{ errorMessage }}</p>

      <div class="mt-2 grid grid-cols-1 gap-2 sm:grid-cols-2">
        <label class="block sm:col-span-2">
          <span class="mb-1 block text-[11px] text-ink-secondary">音色名称</span>
          <input v-model="name" type="text" class="ink-input h-8 text-xs" placeholder="例如：林晚·人设音色" />
        </label>
        <label class="block">
          <span class="mb-1 block text-[11px] text-ink-secondary">性别</span>
          <select v-model="gender" class="ink-input h-8 text-xs" aria-label="性别">
            <option v-for="item in GENDERS" :key="item.value" :value="item.value">{{ item.label }} {{ item.value }}</option>
          </select>
        </label>
        <label class="block">
          <span class="mb-1 block text-[11px] text-ink-secondary">年龄</span>
          <select v-model="age" class="ink-input h-8 text-xs" aria-label="年龄">
            <option v-for="item in AGES" :key="item.value" :value="item.value">{{ item.label }} {{ item.value }}</option>
          </select>
        </label>
        <label class="block sm:col-span-2">
          <span class="mb-1 block text-[11px] text-ink-secondary">音色描述（可微调）</span>
          <textarea v-model="description" rows="3" class="ink-input resize-y text-xs" placeholder="音色质感、气质与演播风格"></textarea>
        </label>
        <label class="block sm:col-span-2">
          <span class="mb-1 block text-[11px] text-ink-secondary">中性试听句（可微调）</span>
          <textarea v-model="sampleText" rows="2" class="ink-input resize-y text-xs" placeholder="28–36 字中性陈述句"></textarea>
        </label>
      </div>

      <button type="button" class="ink-btn ink-btn-solid mt-2.5 w-full gap-1.5 rounded-lg px-2.5 py-1.5 text-[11px]" :disabled="generating || analyzing" @click="generate">
        <LoaderCircle v-if="generating" class="animate-spin" :size="13" :stroke-width="1.75" aria-hidden="true" />
        <Sparkles v-else :size="13" :stroke-width="1.75" aria-hidden="true" />
        {{ generating ? "正在生成 3 个候选试听…" : "生成 3 个候选试听" }}
      </button>

      <div v-if="candidates.length" class="mt-2 grid grid-cols-1 gap-2">
        <article v-for="(candidate, index) in candidates" :key="candidate.previewId" class="rounded-xl border border-ink-line bg-ink-surface p-2.5">
          <div class="flex items-center justify-between gap-2">
            <div class="min-w-0">
              <p class="text-[11px] font-medium">候选 {{ index + 1 }} <span class="font-mono text-[10px] text-ink-tertiary">Seed {{ candidate.seed }}</span></p>
              <p class="mt-0.5 text-[10px] text-ink-secondary">{{ (Number(candidate.durationMs) / 1000).toFixed(1) }}s · 语速 {{ Number(candidate.cps || 0).toFixed(2) }} CPS</p>
            </div>
            <button type="button" class="ink-btn shrink-0 gap-1 rounded-full px-2 py-1 text-[11px]" :aria-label="playingId === candidate.previewId ? '暂停试听该候选' : '试听该候选'" @click="togglePlay(candidate)">
              <LoaderCircle v-if="loadingId === candidate.previewId" class="animate-spin" :size="12" :stroke-width="1.75" aria-hidden="true" />
              <Pause v-else-if="playingId === candidate.previewId" :size="12" :stroke-width="1.75" aria-hidden="true" />
              <Play v-else :size="12" :stroke-width="1.75" aria-hidden="true" />
              {{ playingId === candidate.previewId ? "暂停" : "试听" }}
            </button>
          </div>
          <button type="button" class="ink-btn ink-btn-solid mt-2 w-full gap-1.5 rounded-lg px-2 py-1 text-[11px]" :disabled="Boolean(savingId)" @click="save(candidate)">
            <LoaderCircle v-if="savingId === candidate.previewId" class="animate-spin" :size="12" :stroke-width="1.75" aria-hidden="true" />
            <Save v-else :size="12" :stroke-width="1.75" aria-hidden="true" />
            {{ savedId === candidate.previewId ? "已固化到本地并选中" : "固化到本地并选中" }}
          </button>
        </article>
      </div>
    </div>
  </div>
</template>
