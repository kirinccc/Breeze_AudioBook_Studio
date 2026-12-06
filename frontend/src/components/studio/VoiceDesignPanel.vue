<script setup lang="ts">
import {
  Check,
  LoaderCircle,
  Pause,
  Play,
  Save,
  Shuffle,
  Sparkles,
} from "lucide-vue-next";
import { computed, onBeforeUnmount, onDeactivated, reactive, ref } from "vue";

import {
  api,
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

interface ChipGroup {
  key: string;
  title: string;
  hint: string;
  chips: string[];
}

interface Candidate {
  key: string;
  seed: number;
  previewId: string;
  url: string;
  peaks: number[];
  durationSec: number;
  progress: number;
  playing: boolean;
  saving: boolean;
}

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

const CHIP_GROUPS: ChipGroup[] = [
  {
    key: "age",
    title: "年龄",
    hint: "决定声线的成熟度",
    chips: ["童声", "少年", "青年", "中年", "老年"],
  },
  {
    key: "gender",
    title: "性别",
    hint: "决定基础音区",
    chips: ["男声", "女声", "中性声"],
  },
  {
    key: "texture",
    title: "音色质感",
    hint: "决定声音的材质",
    chips: ["清澈柔和", "沉稳低沉", "磁性沙哑", "明亮通透", "温润厚实"],
  },
  {
    key: "tone",
    title: "语调气质",
    hint: "决定表达与口音",
    chips: ["播音质感", "叙事沉稳", "轻快自然", "标准普通话"],
  },
];

const CANDIDATE_COUNTS = [1, 2, 3];

const form = reactive({
  name: "",
  voice_description: "",
  gender: "F",
  age: "youth",
  language: "zh",
  category: "character",
  tags: "",
  sample_text: "你好，这是一段音色试听。愿这段声音，陪你听完整个故事。",
  seed: 42,
  cfgScale: 3.5,
  is_narrator: false,
});

const candidateCount = ref(1);
const generating = ref(false);
const candidates = ref<Candidate[]>([]);
const descriptionParts = computed(() =>
  form.voice_description
    .split(/[，,、]/)
    .map((part) => part.trim())
    .filter(Boolean),
);

let disposed = false;

function ownerOf(key: string): string {
  return `voice-design-candidate:${key}`;
}

function hasChip(chip: string): boolean {
  return descriptionParts.value.includes(chip);
}

function toggleChip(chip: string): void {
  const parts = [...descriptionParts.value];
  const index = parts.indexOf(chip);
  if (index >= 0) {
    parts.splice(index, 1);
  } else {
    parts.push(chip);
  }
  form.voice_description = parts.join("，");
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

function clampCfg(value: number): number {
  const numeric = Number(value);
  if (!Number.isFinite(numeric)) {
    return 3.5;
  }
  return Math.min(4.5, Math.max(1, Math.round(numeric * 10) / 10));
}

function randomizeSeed(): void {
  form.seed = Math.floor(Math.random() * 1_000_000);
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

function failureText(error: unknown): string {
  if (error instanceof Error) {
    return error.message;
  }
  return String(error);
}

function candidateCallbacks(key: string): audioHub.AudioPlayCallbacks {
  const current = (): Candidate | undefined =>
    candidates.value.find((item) => item.key === key);
  return {
    onPlay: () => {
      const item = current();
      if (item) {
        item.playing = true;
      }
    },
    onPause: () => {
      const item = current();
      if (item) {
        item.playing = false;
      }
    },
    onEnded: () => {
      const item = current();
      if (item) {
        item.playing = false;
        item.progress = 0;
      }
    },
    onTimeUpdate: (currentSec: number, duration: number) => {
      const item = current();
      if (!item) {
        return;
      }
      item.durationSec = duration > 0 ? duration : item.durationSec;
      item.progress =
        duration > 0 ? Math.min(1, currentSec / duration) : 0;
    },
    onError: (reason: string) => {
      const item = current();
      if (item) {
        item.playing = false;
      }
      pushToast(`候选试听播放失败：${reason}`, "err");
    },
  };
}

function toggleCandidate(item: Candidate): void {
  const owner = ownerOf(item.key);
  if (item.playing) {
    audioHub.pauseOwner(owner);
    return;
  }
  void audioHub.playExclusive(
    owner,
    item.url,
    1,
    candidateCallbacks(item.key),
  );
}

function seekCandidate(item: Candidate, ratio: number): void {
  item.progress = ratio;
  audioHub.seekOwner(ownerOf(item.key), ratio * (item.durationSec || 0));
}

function revokeCandidates(): void {
  for (const item of candidates.value) {
    audioHub.pauseOwner(ownerOf(item.key));
    if (item.url) {
      URL.revokeObjectURL(item.url);
    }
  }
  candidates.value = [];
}

async function generateCandidates(): Promise<void> {
  if (generating.value) {
    return;
  }
  const description = form.voice_description.trim();
  const sampleText = form.sample_text.trim();
  if (!description) {
    pushToast("请填写音色描述词", "warn");
    return;
  }
  if (!sampleText) {
    pushToast("请填写试听台词", "warn");
    return;
  }
  const baseSeed = Number(form.seed);
  if (!Number.isFinite(baseSeed) || baseSeed < 0) {
    pushToast("请填写有效的 Seed", "warn");
    return;
  }
  generating.value = true;
  revokeCandidates();
  try {
    const total = candidateCount.value;
    for (let index = 0; index < total; index += 1) {
      const seedValue = Math.trunc(baseSeed) + index;
      const result = await api.studio.bakeVoice({
        name: form.name.trim() || "未命名音色",
        description,
        sample_text: sampleText,
        gender: form.gender,
        age: form.age,
        tags: splitTags(form.tags),
        seed: seedValue,
        cfg_scale: clampCfg(form.cfgScale),
        is_narrator: form.is_narrator,
        save: false,
      });
      if (disposed) {
        return;
      }
      if (!result.audio_base64) {
        pushToast(`Seed ${seedValue} 未返回音频`, "warn");
        continue;
      }
      const key = result.preview_id || `seed-${seedValue}-${index}`;
      const item: Candidate = {
        key,
        seed: seedValue,
        previewId: result.preview_id,
        url: base64ToBlobUrl(result.audio_base64, "audio/wav"),
        peaks: [],
        durationSec: 0,
        progress: 0,
        playing: false,
        saving: false,
      };
      candidates.value.push(item);
      item.peaks = await audioHub.extractWaveformPeaks(
        `voice-design:${key}`,
        item.url,
        48,
      );
    }
    if (candidates.value.length) {
      pushToast(`已生成 ${candidates.value.length} 条候选音色`, "ok");
    }
  } catch (error) {
    pushToast(`生成候选音色失败：${failureText(error)}`, "err");
  } finally {
    generating.value = false;
  }
}

async function saveCandidate(item: Candidate): Promise<void> {
  const name = form.name.trim();
  if (!name) {
    pushToast("请填写音色名称", "warn");
    return;
  }
  if (!item.previewId) {
    pushToast("当前候选缺少预览 ID，请重新生成", "warn");
    return;
  }
  if (item.saving) {
    return;
  }
  item.saving = true;
  try {
    const result = await api.desktop.savePreviewVoice({
      previewId: item.previewId,
      name,
      description: form.voice_description.trim(),
      gender: form.gender,
      age: form.age,
      language: form.language,
      category: form.category,
      tags: splitTags(form.tags),
      isNarrator: form.is_narrator,
      defaultCfg: clampCfg(form.cfgScale),
    });
    pushToast(`音色「${result.name || name}」已保存至音色库`, "ok");
    emit("saved", result.voice);
  } catch (error) {
    pushToast(`保存音色失败：${failureText(error)}`, "err");
  } finally {
    item.saving = false;
  }
}

onDeactivated(() => {
  for (const item of candidates.value) {
    audioHub.pauseOwner(ownerOf(item.key));
    item.playing = false;
  }
});

onBeforeUnmount(() => {
  disposed = true;
  revokeCandidates();
});
</script>

<template>
  <section class="flex flex-col gap-3">
    <div class="ink-card p-4">
      <div class="flex items-center gap-2">
        <span
          class="flex h-8 w-8 items-center justify-center rounded-lg bg-[var(--studio-accent-soft)] text-[var(--studio-accent)]"
        >
          <Sparkles :size="16" :stroke-width="1.75" aria-hidden="true" />
        </span>
        <div class="min-w-0">
          <h2 class="text-sm font-semibold">多候选音色设计</h2>
          <p class="mt-0.5 text-[11px] text-ink-secondary">
            用描述词塑造声线，一次生成 1–3 条候选，满意后再固化保存。
          </p>
        </div>
      </div>

      <div class="mt-4 grid grid-cols-1 gap-3 sm:grid-cols-2">
        <label class="block">
          <span class="mb-1 block text-[11px] text-ink-secondary">
            音色名称
          </span>
          <input
            v-model="form.name"
            type="text"
            class="ink-input"
            placeholder="例如：清冷御姐"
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

        <label class="block sm:col-span-2">
          <span class="mb-1 block text-[11px] text-ink-secondary">
            音色描述词
          </span>
          <textarea
            v-model="form.voice_description"
            rows="3"
            class="ink-input resize-y"
            placeholder="例如：低沉沙哑的成熟男声，语速偏慢，气息稳重，标准普通话。"
          ></textarea>
        </label>

        <div class="flex flex-col gap-3 sm:col-span-2">
          <div
            v-for="group in CHIP_GROUPS"
            :key="group.key"
            class="rounded-[10px] border border-ink-line bg-ink-surface-subtle px-3 py-2.5"
          >
            <div class="flex flex-wrap items-baseline gap-2">
              <span class="text-[11px] font-medium text-ink-text">
                {{ group.title }}
              </span>
              <span class="text-[10px] text-ink-tertiary">
                {{ group.hint }}
              </span>
            </div>
            <div class="mt-1.5 flex flex-wrap gap-1.5">
              <button
                v-for="chip in group.chips"
                :key="chip"
                type="button"
                class="rounded-full border px-2.5 py-0.5 text-[11px] transition-colors"
                :class="
                  hasChip(chip)
                    ? 'border-[var(--studio-accent)] bg-[var(--studio-accent-soft)] text-[var(--studio-accent)]'
                    : 'border-ink-line text-ink-secondary hover:text-ink-text'
                "
                :aria-pressed="hasChip(chip)"
                @click="toggleChip(chip)"
              >
                <span class="inline-flex items-center gap-1">
                  <Check
                    v-if="hasChip(chip)"
                    :size="11"
                    :stroke-width="1.75"
                    aria-hidden="true"
                  />
                  {{ chip }}
                </span>
              </button>
            </div>
          </div>
        </div>

        <label class="block">
          <span class="mb-1 block text-[11px] text-ink-secondary">
            人设标签（逗号分隔）
          </span>
          <input
            v-model="form.tags"
            type="text"
            class="ink-input"
            placeholder="例如：沉稳, 低沉, 说书"
          />
        </label>

        <div class="block">
          <span class="mb-1 block text-[11px] text-ink-secondary">
            基础 Seed
          </span>
          <div class="flex items-center gap-2">
            <input
              v-model.number="form.seed"
              type="number"
              min="0"
              class="ink-input font-mono-num"
            />
            <button
              type="button"
              class="ink-btn shrink-0 px-2.5 py-1.5 text-xs"
              @click="randomizeSeed"
            >
              <Shuffle :size="14" :stroke-width="1.75" aria-hidden="true" />
              随机
            </button>
          </div>
        </div>

        <div class="sm:col-span-2">
          <StudioSlider
            v-model="form.cfgScale"
            :min="1"
            :max="4.5"
            :step="0.1"
            label="cfg_scale"
            :marks="[
              { value: 1, label: '1.0' },
              { value: 3.5, label: '3.5' },
              { value: 4.5, label: '4.5' },
            ]"
          />
        </div>

        <div class="sm:col-span-2">
          <span class="mb-1 block text-[11px] text-ink-secondary">
            候选数量
          </span>
          <div
            class="inline-flex items-center gap-1 rounded-full border border-ink-line bg-ink-surface-subtle p-1"
            role="group"
            aria-label="候选数量"
          >
            <button
              v-for="count in CANDIDATE_COUNTS"
              :key="count"
              type="button"
              class="rounded-full px-3 py-1 text-[11px] transition-colors"
              :class="
                candidateCount === count
                  ? 'bg-ink-surface font-medium text-ink-text shadow-studio-sm'
                  : 'text-ink-secondary hover:text-ink-text'
              "
              :aria-pressed="candidateCount === count"
              @click="candidateCount = count"
            >
              {{ count }} 个 Seed
            </button>
          </div>
        </div>

        <label class="block sm:col-span-2">
          <span class="mb-1 block text-[11px] text-ink-secondary">
            试听台词
          </span>
          <textarea
            v-model="form.sample_text"
            rows="3"
            class="ink-input resize-y"
            placeholder="输入用于候选试听与烘焙的台词。"
          ></textarea>
        </label>

        <div class="flex items-center gap-2 sm:col-span-2">
          <InkSwitch
            v-model="form.is_narrator"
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
          class="ink-btn ink-btn-solid px-3 py-1.5 text-xs"
          :disabled="generating"
          @click="generateCandidates"
        >
          <LoaderCircle
            v-if="generating"
            class="animate-spin"
            :size="14"
            :stroke-width="1.75"
            aria-hidden="true"
          />
          <Sparkles v-else :size="14" :stroke-width="1.75" aria-hidden="true" />
          {{ generating ? "正在生成候选…" : "生成多候选音色" }}
        </button>
        <span class="text-[10px] text-ink-tertiary">
          生成按 Seed 串行执行，仅预览不落库，固化保存后需重启引擎生效。
        </span>
      </div>
    </div>

    <div
      v-if="candidates.length"
      class="grid grid-cols-1 gap-3 md:grid-cols-2 xl:grid-cols-3"
    >
      <article
        v-for="candidate in candidates"
        :key="candidate.key"
        class="ink-card flex flex-col gap-2.5 p-3"
      >
        <div class="flex items-center gap-2">
          <span
            class="font-mono-num rounded-full border border-ink-line bg-ink-chip px-2 py-0.5 text-[10px] text-ink-secondary"
          >
            Seed {{ candidate.seed }}
          </span>
          <span class="ml-auto text-[10px] text-ink-tertiary">
            {{ candidate.durationSec > 0
              ? `${candidate.durationSec.toFixed(1)} s`
              : "候选音频" }}
          </span>
          <button
            type="button"
            class="flex h-8 w-8 items-center justify-center rounded-full border border-ink-line bg-ink-surface text-ink-text transition-colors hover:bg-ink-chip"
            :title="candidate.playing ? '暂停候选' : '试听候选'"
            :aria-label="candidate.playing ? '暂停候选' : '试听候选'"
            @click="toggleCandidate(candidate)"
          >
            <Pause
              v-if="candidate.playing"
              :size="14"
              :stroke-width="1.75"
              aria-hidden="true"
            />
            <Play v-else :size="14" :stroke-width="1.75" aria-hidden="true" />
          </button>
        </div>

        <WaveformCanvas
          v-if="candidate.peaks.length"
          :peaks="candidate.peaks"
          :progress="candidate.progress"
          :height="40"
          @seek="seekCandidate(candidate, $event)"
        />
        <div
          v-else
          class="flex h-[40px] items-center justify-center text-[10px] text-ink-tertiary"
        >
          正在解析波形…
        </div>

        <button
          type="button"
          class="ink-btn px-2.5 py-1.5 text-xs"
          :disabled="candidate.saving || generating"
          @click="saveCandidate(candidate)"
        >
          <LoaderCircle
            v-if="candidate.saving"
            class="animate-spin"
            :size="13"
            :stroke-width="1.75"
            aria-hidden="true"
          />
          <Save v-else :size="13" :stroke-width="1.75" aria-hidden="true" />
          {{ candidate.saving ? "保存中…" : "固化保存至音色库" }}
        </button>
      </article>
    </div>

    <p
      v-else
      class="rounded-[10px] border border-dashed border-ink-line px-3 py-6 text-center text-[11px] text-ink-tertiary"
    >
      填写描述词后生成候选，每个 Seed 会生成一条可试听的声线。
    </p>
  </section>
</template>
