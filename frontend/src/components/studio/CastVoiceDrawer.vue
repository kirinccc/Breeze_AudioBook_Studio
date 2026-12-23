<script setup lang="ts">
import {
  ArrowRight,
  AudioLines,
  Check,
  ChevronDown,
  ChevronUp,
  LoaderCircle,
  Lock,
  LockOpen,
  Mic,
  Pause,
  Play,
  Search,
  Shuffle,
  Sparkles,
  Volume2,
  X,
} from "lucide-vue-next";
import { computed, onBeforeUnmount, onDeactivated, ref, watch } from "vue";

import {
  api,
  type CastRecommendationsResponse,
  type DesktopTask,
  type RegistryVoiceItem,
  type VoiceProfile,
} from "../../api/client";
import { useOverlayLayer } from "../../composables/useOverlayStack";
import { useResizablePane } from "../../composables/useResizablePane";
import { refreshVoices, resolveVoiceDisplayName, pushToast } from "../../stores/appStore";
import * as audioHub from "../../utils/audioHub";
import { packLabel } from "../../utils/voiceLabels";
import PersonaVoiceDesignPanel from "./PersonaVoiceDesignPanel.vue";
import ResizeHandle from "./ResizeHandle.vue";

const drawerPane = useResizablePane({
  storageKey: "cast.voiceDrawer",
  defaultSize: 600,
  minSize: 440,
  maxSize: () => Math.min(980, window.innerWidth - 32),
  axis: "x",
  edge: "left",
});

type CastCharacter = CastRecommendationsResponse["character"];
type CastRecommendation = CastRecommendationsResponse["recommendations"][number];
type CastSampleLine = CastRecommendationsResponse["sampleLines"][number];
type AuditionMode = "live" | "sample";
type GenderFilter = "all" | "M" | "F";
type AgeFilter = "all" | "child" | "youth" | "adult" | "middle" | "elder";
type ApplyScope = "chapter" | "book" | "segment";
type SourceFilter = "all" | "local" | "online";
type TaskStatus = "" | "queued" | "running" | "completed" | "failed" | "cancelled";
type CastVoiceOption = VoiceProfile & {
  installed?: boolean;
  packName?: string;
  isOnline?: boolean;
};

const props = defineProps<{
  open: boolean;
  bookHash: string;
  characterName: string;
  contentDigest?: string;
  segmentId?: string;
  voices: VoiceProfile[];
}>();

const emit = defineEmits<{
  close: [];
  applied: [
    payload: {
      bookHash: string;
      contentDigest?: string;
      characterName: string;
      voiceId: string;
      scope: "chapter" | "book" | "segment";
      affectedSegments: string[];
      affectedDigests: string[];
    },
  ];
  "cast-updated": [];
}>();

const POLL_INTERVAL_MS = 500;
const RECOMMENDATION_LIMIT = 6;
const BATCH_LIMIT = 3;

const GENDER_OPTIONS: { value: GenderFilter; label: string }[] = [
  { value: "all", label: "全部" },
  { value: "M", label: "男声" },
  { value: "F", label: "女声" },
];

const AGE_OPTIONS: { value: AgeFilter; label: string }[] = [
  { value: "all", label: "全部" },
  { value: "child", label: "童声" },
  { value: "youth", label: "青年" },
  { value: "adult", label: "成年" },
  { value: "middle", label: "中年" },
  { value: "elder", label: "老年" },
];

const SOURCE_OPTIONS: { value: SourceFilter; label: string }[] = [
  { value: "all", label: "全部" },
  { value: "local", label: "仅本地" },
  { value: "online", label: "在线广场" },
];

const character = ref<CastCharacter | null>(null);
const recommendations = ref<CastRecommendation[]>([]);
const sampleLines = ref<CastSampleLine[]>([]);
const registryVoices = ref<RegistryVoiceItem[]>([]);

const loadingRecommendations = ref(false);
const registryLoading = ref(false);
const loadError = ref("");
const errorMessage = ref("");
const personaNotice = ref("");

const targetVoiceId = ref("");
const auditionText = ref("");
const sampleIndex = ref(0);
const auditionMode = ref<AuditionMode>("live");

const libraryOpen = ref(false);
const sourceFilter = ref<SourceFilter>("all");
const genderFilter = ref<GenderFilter>("all");
const ageFilter = ref<AgeFilter>("all");
const genreFilter = ref("all");
const tagFilter = ref("all");
const keyword = ref("");

const auditionVoiceId = ref("");
const auditionLoading = ref(false);
const auditionPlaying = ref(false);
const batchLoading = ref(false);

const applying = ref(false);
const applyScope = ref<ApplyScope | "">("");
const applyError = ref("");
const taskStatus = ref<TaskStatus>("");
const taskMessage = ref("");
const taskCurrent = ref(0);
const taskTotal = ref(0);
const lockOnApply = ref(true);
const lockToggling = ref(false);

const auditionUrls = new Set<string>();
const batchUrls = new Map<string, string>();
const liveUrls = new Map<string, string>();
const sampleUrls = new Map<string, string>();
const pendingLive = new Map<string, Promise<string>>();
const pendingSamples = new Map<string, Promise<string>>();
let batchCacheKey = "";

let disposed = false;
let loadToken = 0;
let playToken = 0;
let pollTimer: number | null = null;
let pollResolve: (() => void) | null = null;
let audioSession = 0;

const currentEmotion = computed(() => {
  const line = sampleLines.value[sampleIndex.value];
  return String(line?.emotion ?? "").trim();
});

const currentVoiceId = computed(() =>
  String(character.value?.voice_id ?? "").trim(),
);

const currentVoiceName = computed(() => {
  const info = character.value;
  if (!info) {
    return loadingRecommendations.value ? "读取中…" : "未知";
  }
  return resolveVoiceDisplayName(info.voice_id, info.voiceName) || "未绑定";
});

const currentVoiceDisplayName = computed(() =>
  currentVoiceId.value ? voiceName(currentVoiceId.value) : "未指定",
);

const targetVoiceName = computed(() => voiceName(targetVoiceId.value));

const characterGenderLabel = computed(() => {
  const info = character.value;
  if (!info) {
    return loadingRecommendations.value ? "读取中" : "未知";
  }
  return genderLabel(info.gender);
});

const characterAgeLabel = computed(() => {
  const info = character.value;
  if (!info) {
    return loadingRecommendations.value ? "读取中" : "未知";
  }
  return ageLabel(info.ageGroup);
});

const characterTags = computed(() => {
  const info = character.value;
  if (!info) {
    return [];
  }
  const tags = [...(info.personaTags ?? []), ...(info.timbreTags ?? [])];
  return uniqueText(tags);
});

const onlineLibraryVoices = computed<CastVoiceOption[]>(() => {
  const localIds = new Set(props.voices.map((voice) => voice.voice_id));
  const seen = new Set<string>();
  const options: CastVoiceOption[] = [];
  for (const item of registryVoices.value) {
    const voiceId = String(item.voice_id ?? "").trim();
    if (!voiceId || localIds.has(voiceId) || seen.has(voiceId)) {
      continue;
    }
    if (item.status && item.status !== "not_installed") {
      continue;
    }
    seen.add(voiceId);
    options.push(registryVoiceOption(item));
  }
  for (const item of recommendations.value) {
    if (
      item.installed !== false ||
      !item.voice_id ||
      localIds.has(item.voice_id) ||
      seen.has(item.voice_id)
    ) {
      continue;
    }
    seen.add(item.voice_id);
    options.push(recommendationVoiceOption(item));
  }
  return options;
});

const libraryVoices = computed<CastVoiceOption[]>(() => [
  ...props.voices.filter((voice) => !voice.archived),
  ...onlineLibraryVoices.value,
]);

const genreOptions = computed(() => {
  const values = new Set<string>();
  for (const voice of libraryVoices.value) {
    for (const genre of voice.genres ?? []) {
      const text = String(genre ?? "").trim();
      if (text) {
        values.add(text);
      }
    }
  }
  return [...values].sort((left, right) => left.localeCompare(right, "zh-Hans-CN"));
});

const tagOptions = computed(() => {
  const values = new Set<string>();
  for (const voice of libraryVoices.value) {
    for (const tag of [...(voice.timbre_tags ?? []), ...(voice.persona_tags ?? [])]) {
      const text = String(tag ?? "").trim();
      if (text) {
        values.add(text);
      }
    }
  }
  return [...values].sort((left, right) => left.localeCompare(right, "zh-Hans-CN"));
});

const filteredVoices = computed<CastVoiceOption[]>(() => {
  const search = keyword.value.trim().toLocaleLowerCase();
  return libraryVoices.value.filter((voice) => {
    if (sourceFilter.value === "local" && voice.isOnline) {
      return false;
    }
    if (sourceFilter.value === "online" && !voice.isOnline) {
      return false;
    }
    if (genderFilter.value !== "all" && genderBucket(voice.gender) !== genderFilter.value) {
      return false;
    }
    if (ageFilter.value !== "all" && ageBucket(voice.age) !== ageFilter.value) {
      return false;
    }
    if (genreFilter.value !== "all" && !(voice.genres ?? []).includes(genreFilter.value)) {
      return false;
    }
    if (tagFilter.value !== "all") {
      const tags = [...(voice.timbre_tags ?? []), ...(voice.persona_tags ?? [])];
      if (!tags.includes(tagFilter.value)) {
        return false;
      }
    }
    if (!search) {
      return true;
    }
    const haystack = [
      voice.name,
      voice.description,
      voice.category,
      voice.pack_name,
      packLabel(voice.pack_name),
      ...(voice.tags ?? []),
      ...(voice.timbre_tags ?? []),
      ...(voice.persona_tags ?? []),
      ...(voice.genres ?? []),
    ]
      .join(" ")
      .toLocaleLowerCase();
    return haystack.includes(search);
  });
});

const progressPercent = computed(() => {
  if (taskTotal.value <= 0) {
    return applying.value ? 8 : 0;
  }
  return Math.max(4, Math.min(100, Math.round((taskCurrent.value / taskTotal.value) * 100)));
});

const taskStatusLabel = computed(() => {
  if (taskStatus.value === "queued") {
    return "任务排队中…";
  }
  if (taskStatus.value === "failed") {
    return "重算失败";
  }
  if (taskStatus.value === "cancelled") {
    return "任务已取消";
  }
  if (taskStatus.value === "completed") {
    return "重算完成";
  }
  const message = humanizeTaskMessage(taskMessage.value);
  if (message) {
    return message;
  }
  if (taskTotal.value > 0) {
    return "正在逐句重算";
  }
  return "正在创建重算任务…";
});

const canSubmit = computed(
  () => Boolean(props.bookHash && props.characterName && targetVoiceId.value) && !applying.value,
);

const isSameAsCurrentVoice = computed(
  () =>
    Boolean(
      currentVoiceId.value &&
        targetVoiceId.value &&
        currentVoiceId.value === targetVoiceId.value,
    ),
);

const scopeHint = computed(() => {
  if (isSameAsCurrentVoice.value) {
    return "目标音色与当前音色相同：请先在上方点选目标新音色，或确认用原音色重新抽卡。";
  }
  return props.contentDigest
    ? "本章范围只重算当前章该角色；全书重算覆盖所有已生成章节。"
    : "未指定章节：将对全书已生成章节重算。";
});

function uniqueText(values: (string | undefined | null)[]): string[] {
  const result: string[] = [];
  for (const value of values) {
    const text = String(value ?? "").trim();
    if (text && !result.includes(text)) {
      result.push(text);
    }
  }
  return result;
}

function failureText(error: unknown): string {
  return error instanceof Error ? error.message : String(error);
}

function humanizeTaskMessage(message: string): string {
  const text = String(message ?? "").trim();
  if (!text) {
    return "";
  }
  const installing = text.match(/^Installing voice\s+(.+)$/i);
  if (installing) {
    return `正在安装在线音色 ${installing[1]}…`;
  }
  if (/^Downloading registry voices/i.test(text)) {
    return "正在下载在线音色…";
  }
  if (/^Restarting engine/i.test(text)) {
    return "正在重启引擎加载新声纹…";
  }
  return text;
}

function registryVoiceOption(item: RegistryVoiceItem): CastVoiceOption {
  return {
    voice_id: item.voice_id,
    name: item.name || item.voice_id,
    description: item.description || "",
    voice_type: item.category || "registry",
    preview_url: item.sample_url ?? null,
    gender: item.gender ?? "",
    age: item.age ?? "",
    tags: item.tags ?? [],
    is_narrator: Boolean(item.is_narrator),
    category: item.category,
    language: item.language,
    sample_text: item.sample_text,
    timbre_tags: item.timbre_tags,
    persona_tags: item.persona_tags,
    genres: item.genres,
    base_cps: item.base_cps,
    pack_name: item.pack_name,
    registry_version: item.registry_version ?? item.version,
    registry_source: item.registry_source,
    origin_type: item.origin_type,
    installed: false,
    packName: item.pack_name,
    isOnline: true,
  };
}

function recommendationVoiceOption(item: CastRecommendation): CastVoiceOption {
  return {
    voice_id: item.voice_id,
    name: item.name || item.voice_id,
    description: uniqueText(item.reasons ?? []).join(" · "),
    voice_type: "registry",
    preview_url: null,
    gender: item.gender ?? "",
    age: item.age ?? "",
    tags: [],
    is_narrator: false,
    timbre_tags: item.timbreTags,
    persona_tags: item.personaTags,
    genres: item.genres,
    pack_name: item.packName,
    registry_source: "registry",
    installed: false,
    packName: item.packName,
    isOnline: true,
  };
}

function isOnlineVoice(voiceId: string): boolean {
  if (!voiceId) {
    return false;
  }
  if (props.voices.some((voice) => voice.voice_id === voiceId)) {
    return false;
  }
  const recommendation = recommendations.value.find(
    (item) => item.voice_id === voiceId,
  );
  if (recommendation) {
    return recommendation.installed === false;
  }
  return onlineLibraryVoices.value.some((voice) => voice.voice_id === voiceId);
}

function genderBucket(gender: string | undefined): GenderFilter {
  const text = String(gender ?? "").trim().toLocaleLowerCase();
  if (!text) {
    return "all";
  }
  if (text.includes("女") || text.startsWith("f")) {
    return "F";
  }
  if (text.includes("男") || text.startsWith("m")) {
    return "M";
  }
  return "all";
}

function genderLabel(gender: string | undefined): string {
  const bucket = genderBucket(gender);
  if (bucket === "M") {
    return "男声";
  }
  if (bucket === "F") {
    return "女声";
  }
  const text = String(gender ?? "").trim();
  return text || "未标注";
}

function ageBucket(age: string | undefined): AgeFilter {
  const text = String(age ?? "").trim().toLocaleLowerCase();
  if (!text) {
    return "all";
  }
  if (/[童孩]|child|kid/.test(text)) {
    return "child";
  }
  if (/[少青]|teen|youth|young/.test(text)) {
    return "youth";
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

function ageLabel(age: string | undefined): string {
  switch (ageBucket(age)) {
    case "child":
      return "童声";
    case "youth":
      return "青年";
    case "adult":
      return "成年";
    case "middle":
      return "中年";
    case "elder":
      return "老年";
    default:
      return String(age ?? "").trim() || "未标注";
  }
}

function voiceFor(voiceId: string): VoiceProfile | undefined {
  return props.voices.find((voice) => voice.voice_id === voiceId);
}

function voiceName(voiceId: string, fallbackName?: string | null): string {
  if (!voiceId) {
    return "未选择";
  }
  const profile = voiceFor(voiceId);
  if (profile?.name) {
    return resolveVoiceDisplayName(voiceId, profile.name);
  }
  const recommendation = recommendations.value.find((item) => item.voice_id === voiceId);
  if (recommendation?.name) {
    return resolveVoiceDisplayName(voiceId, recommendation.name);
  }
  const registryVoice = registryVoices.value.find((item) => item.voice_id === voiceId);
  if (registryVoice?.name) {
    return resolveVoiceDisplayName(voiceId, registryVoice.name);
  }
  const info = character.value;
  const boundName = info && info.voice_id === voiceId ? info.voiceName : "";
  return resolveVoiceDisplayName(voiceId, fallbackName || boundName);
}

function voiceChips(voice: VoiceProfile): string[] {
  const chips: string[] = [];
  if (genderBucket(voice.gender) !== "all") {
    chips.push(genderLabel(voice.gender));
  }
  if (voice.age) {
    chips.push(ageLabel(voice.age));
  }
  const genre = (voice.genres ?? []).find((item) => String(item ?? "").trim());
  if (genre) {
    chips.push(String(genre).trim());
  }
  for (const tag of [...(voice.timbre_tags ?? []), ...(voice.tags ?? [])]) {
    if (chips.length >= 4) {
      break;
    }
    const text = String(tag ?? "").trim();
    if (text && !chips.includes(text)) {
      chips.push(text);
    }
  }
  return chips;
}

function recommendationReasons(recommendation: CastRecommendation): string[] {
  const reasons = uniqueText(recommendation.reasons ?? []).slice(0, 3);
  if (reasons.length) {
    return reasons;
  }
  const profile = voiceFor(recommendation.voice_id);
  if (!profile) {
    return [];
  }
  return uniqueText([...(profile.timbre_tags ?? []), ...(profile.tags ?? [])]).slice(0, 3);
}

function base64ToBlobUrl(audioBase64: string, mimeType: string): string {
  const binary = atob(audioBase64);
  const bytes = new Uint8Array(binary.length);
  for (let index = 0; index < binary.length; index += 1) {
    bytes[index] = binary.charCodeAt(index);
  }
  return URL.createObjectURL(new Blob([bytes], { type: mimeType || "audio/wav" }));
}

function revokeUrl(url: string): void {
  if (auditionUrls.delete(url)) {
    URL.revokeObjectURL(url);
  }
}

function stopPlayback(): void {
  playToken += 1;
  audioHub.pauseOwner("cast-drawer-audition");
  auditionLoading.value = false;
  auditionPlaying.value = false;
  auditionVoiceId.value = "";
}

function releaseAllAuditionUrls(): void {
  audioSession += 1;
  stopPlayback();
  for (const url of auditionUrls) {
    URL.revokeObjectURL(url);
  }
  auditionUrls.clear();
  batchUrls.clear();
  liveUrls.clear();
  sampleUrls.clear();
  pendingLive.clear();
  pendingSamples.clear();
  batchCacheKey = "";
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
  const session = audioSession;
  const task = api.desktop
    .fetchVoiceSampleBlobUrl(voiceId)
    .then((url) => {
      if (disposed || session !== audioSession) {
        URL.revokeObjectURL(url);
        throw new Error("试听已取消");
      }
      auditionUrls.add(url);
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

function ensureLiveUrl(voiceId: string): Promise<string> {
  const text = auditionText.value;
  const instruction = currentEmotion.value;
  const key = `${voiceId}|${text}|${instruction}`;
  const cached = liveUrls.get(key);
  if (cached) {
    return Promise.resolve(cached);
  }
  const pending = pendingLive.get(key);
  if (pending) {
    return pending;
  }
  const session = audioSession;
  const task = api.desktop
    .playgroundSynthesize({
      voiceId,
      text,
      instruction,
      format: "opus",
      applyTempo: true,
    })
    .then((response) => {
      if (disposed || session !== audioSession) {
        throw new Error("试听已取消");
      }
      if (!response.audioBase64) {
        throw new Error("合成结果为空");
      }
      const url = base64ToBlobUrl(response.audioBase64, response.mimeType);
      auditionUrls.add(url);
      liveUrls.set(key, url);
      return url;
    })
    .finally(() => {
      if (pendingLive.get(key) === task) {
        pendingLive.delete(key);
      }
    });
  pendingLive.set(key, task);
  return task;
}

function currentAuditionKey(): string {
  return `${auditionText.value}|${currentEmotion.value}`;
}

function cachedBatchUrl(voiceId: string): string | null {
  if (!batchCacheKey || batchCacheKey !== currentAuditionKey()) {
    return null;
  }
  return batchUrls.get(voiceId) ?? null;
}

async function playBlob(voiceId: string, url: string, token: number): Promise<void> {
  await audioHub.playExclusive("cast-drawer-audition", url, 1, {
    onPlay: () => {
      if (token === playToken) {
        auditionLoading.value = false;
        auditionPlaying.value = true;
        auditionVoiceId.value = voiceId;
      }
    },
    onPause: () => {
      if (token === playToken) {
        auditionPlaying.value = false;
      }
    },
    onEnded: () => {
      if (token === playToken) {
        auditionPlaying.value = false;
        auditionVoiceId.value = "";
      }
    },
    onError: (reason: string) => {
      if (token === playToken) {
        auditionLoading.value = false;
        auditionPlaying.value = false;
        auditionVoiceId.value = "";
        errorMessage.value = `试听失败：${reason}`;
      }
    },
  });
  if (token === playToken) {
    auditionLoading.value = false;
  }
}

async function auditionVoice(voiceId: string): Promise<void> {
  if (!voiceId) {
    errorMessage.value = "请先选择目标音色";
    return;
  }
  if (auditionVoiceId.value === voiceId && auditionPlaying.value) {
    audioHub.pauseOwner("cast-drawer-audition");
    auditionPlaying.value = false;
    return;
  }
  if (auditionVoiceId.value === voiceId && auditionLoading.value) {
    return;
  }
  const online = isOnlineVoice(voiceId);
  if (!online && auditionMode.value === "live" && !auditionText.value.trim()) {
    errorMessage.value = "请先输入试听台词";
    return;
  }

  const token = ++playToken;
  auditionVoiceId.value = voiceId;
  auditionLoading.value = true;
  auditionPlaying.value = false;
  errorMessage.value = "";
  audioHub.pauseOwner("cast-drawer-audition");

  try {
    let url: string;
    if (online) {
      url = api.desktop.registryVoiceSampleUrl(voiceId);
    } else if (auditionMode.value === "sample") {
      url = await ensureSampleUrl(voiceId);
    } else {
      url = cachedBatchUrl(voiceId) ?? (await ensureLiveUrl(voiceId));
    }
    if (disposed || token !== playToken) {
      return;
    }
    await playBlob(voiceId, url, token);
  } catch (error) {
    if (token !== playToken) {
      return;
    }
    auditionLoading.value = false;
    auditionPlaying.value = false;
    auditionVoiceId.value = "";
    errorMessage.value = `试听失败：${failureText(error)}`;
  }
}

async function auditionTopRecommendations(): Promise<void> {
  if (batchLoading.value) {
    return;
  }
  const voiceIds = recommendations.value
    .slice(0, BATCH_LIMIT)
    .map((item) => item.voice_id)
    .filter(Boolean);
  if (!voiceIds.length) {
    errorMessage.value = "暂无可试听的推荐音色";
    return;
  }
  if (!auditionText.value.trim()) {
    errorMessage.value = "请先输入试听台词";
    return;
  }

  const token = ++playToken;
  audioHub.pauseOwner("cast-drawer-audition");
  auditionVoiceId.value = "";
  auditionPlaying.value = false;
  auditionLoading.value = false;
  errorMessage.value = "";
  batchLoading.value = true;

  try {
    for (const url of batchUrls.values()) {
      revokeUrl(url);
    }
    batchUrls.clear();
    const localIds: string[] = [];
    for (const voiceId of voiceIds) {
      if (isOnlineVoice(voiceId)) {
        batchUrls.set(voiceId, api.desktop.registryVoiceSampleUrl(voiceId));
      } else {
        localIds.push(voiceId);
      }
    }
    let localError: unknown = null;
    if (localIds.length) {
      try {
        const response = await api.desktop.auditionBatch({
          voiceIds: localIds,
          text: auditionText.value,
          instruction: currentEmotion.value,
          applyTempo: true,
        });
        if (disposed || token !== playToken) {
          return;
        }
        for (const item of response.items ?? []) {
          if (!item.voiceId || !item.audioBase64) {
            continue;
          }
          const url = base64ToBlobUrl(item.audioBase64, item.mimeType);
          auditionUrls.add(url);
          batchUrls.set(item.voiceId, url);
        }
      } catch (error) {
        localError = error;
      }
    }
    if (disposed || token !== playToken) {
      return;
    }
    batchCacheKey = currentAuditionKey();
    const firstVoiceId = voiceIds.find((voiceId) => batchUrls.has(voiceId)) ?? "";
    const firstUrl = firstVoiceId ? batchUrls.get(firstVoiceId) : undefined;
    if (firstVoiceId && firstUrl) {
      auditionVoiceId.value = firstVoiceId;
      auditionLoading.value = true;
      await playBlob(firstVoiceId, firstUrl, token);
    } else if (localError) {
      throw localError;
    }
  } catch (error) {
    if (token === playToken) {
      errorMessage.value = `一键试听失败：${failureText(error)}`;
    }
  } finally {
    batchLoading.value = false;
  }
}

function stopPolling(): void {
  if (pollTimer !== null) {
    window.clearTimeout(pollTimer);
    pollTimer = null;
  }
  if (pollResolve) {
    const resolve = pollResolve;
    pollResolve = null;
    resolve();
  }
}

function waitTick(): Promise<void> {
  return new Promise<void>((resolve) => {
    pollResolve = resolve;
    pollTimer = window.setTimeout(() => {
      pollTimer = null;
      pollResolve = null;
      resolve();
    }, POLL_INTERVAL_MS);
  });
}

function extractStringArray(value: unknown): string[] {
  if (!Array.isArray(value)) {
    return [];
  }
  return uniqueText(value.map((item) => String(item ?? "")));
}

async function pollTask(taskId: string): Promise<DesktopTask | null> {
  while (!disposed) {
    let task: DesktopTask;
    try {
      task = await api.desktop.getTask(taskId);
    } catch (error) {
      if (!disposed) {
        applyError.value = `任务进度获取失败：${failureText(error)}`;
      }
      return null;
    }
    if (disposed) {
      return null;
    }
    taskStatus.value = task.status as TaskStatus;
    taskMessage.value = String(task.message ?? "");
    taskCurrent.value = Number(task.current) || 0;
    taskTotal.value = Number(task.total) || 0;

    if (
      task.status === "completed" ||
      task.status === "failed" ||
      task.status === "cancelled"
    ) {
      return task;
    }
    await waitTick();
  }
  return null;
}

async function waitForTask(
  taskId: string,
  scope: "chapter" | "book",
  voiceId: string,
): Promise<void> {
  const task = await pollTask(taskId);
  if (!task) {
    return;
  }
  if (task.status === "completed") {
    const result = (task.result ?? {}) as Record<string, unknown>;
    await refreshVoices(true);
    if (disposed) {
      return;
    }
    emit("applied", {
      bookHash: props.bookHash,
      contentDigest: props.contentDigest,
      characterName: props.characterName,
      voiceId,
      scope,
      affectedSegments: extractStringArray(result.affectedSegments),
      affectedDigests: extractStringArray(result.affectedDigests),
    });
    return;
  }
  applyError.value =
    task.error || (task.status === "cancelled" ? "重算任务已取消" : "重算任务失败");
}

async function toggleCastLock(): Promise<void> {
  const info = character.value;
  if (!info || lockToggling.value) {
    return;
  }
  const nextLocked = !Boolean(info.lockedByUser);
  const voiceId = nextLocked
    ? targetVoiceId.value || currentVoiceId.value || ""
    : currentVoiceId.value || targetVoiceId.value || "";
  if (nextLocked && !voiceId) {
    pushToast("请先选择一个音色后再锁定", "warn");
    return;
  }
  lockToggling.value = true;
  try {
    const res = await api.desktop.setCastLock(
      props.bookHash,
      props.characterName,
      {
        locked: nextLocked,
        voiceId: voiceId || undefined,
        voiceName: voiceName(voiceId) || undefined,
        contentDigest: props.contentDigest || undefined,
      },
    );
    if (disposed) {
      return;
    }
    info.lockedByUser = res.character.lockedByUser;
    info.isEphemeral = res.character.isEphemeral;
    info.voice_id = res.character.voice_id || info.voice_id;
    info.voiceName = res.character.voiceName || info.voiceName;
    const lockedLabel = info.voiceName || voiceName(voiceId);
    pushToast(
      nextLocked
        ? `已锁定「${props.characterName}」音色：${lockedLabel}`
        : `已解锁「${props.characterName}」的音色绑定`,
      "ok",
    );
    emit("cast-updated");
  } catch (error) {
    if (!disposed) {
      pushToast(`切换音色锁定失败：${failureText(error)}`, "err");
    }
  } finally {
    lockToggling.value = false;
  }
}

async function applyCast(scope: "chapter" | "book"): Promise<void> {
  if (!canSubmit.value) {
    return;
  }
  if (scope === "chapter" && !props.contentDigest) {
    return;
  }
  if (
    scope === "book" &&
    isSameAsCurrentVoice.value &&
    !window.confirm(
      `目标音色「${targetVoiceName.value}」与当前音色相同，确定要用原音色重算全书所有已生成章节吗？`,
    )
  ) {
    return;
  }
  applying.value = true;
  applyScope.value = scope;
  applyError.value = "";
  taskStatus.value = "queued";
  taskMessage.value = "";
  taskCurrent.value = 0;
  taskTotal.value = 0;
  const voiceId = targetVoiceId.value;

  try {
    const task = await api.desktop.regenCast(props.bookHash, props.characterName, {
      voiceId,
      scope,
      lockCast: lockOnApply.value,
      ...(scope === "chapter"
        ? {
            contentDigest: props.contentDigest,
          }
        : {}),
    });
    if (disposed) {
      return;
    }
    if (lockOnApply.value && character.value) {
      const appliedVoiceName = voiceName(voiceId);
      character.value.lockedByUser = true;
      character.value.isEphemeral = false;
      character.value.voice_id = voiceId;
      character.value.voiceName = appliedVoiceName;
      emit("cast-updated");
    }
    taskStatus.value = (task.status as TaskStatus) || "queued";
    taskMessage.value = String(task.message ?? "");
    taskCurrent.value = Number(task.current) || 0;
    taskTotal.value = Number(task.total) || 0;
    await waitForTask(task.task_id, scope, voiceId);
  } catch (error) {
    applyError.value = `提交重算失败：${failureText(error)}`;
  } finally {
    stopPolling();
    applying.value = false;
    applyScope.value = "";
  }
}

async function applySegment(): Promise<void> {
  if (!canSubmit.value || !props.contentDigest || !props.segmentId) {
    return;
  }
  applying.value = true;
  applyScope.value = "segment";
  applyError.value = "";
  taskStatus.value = "queued";
  taskMessage.value = "";
  taskCurrent.value = 0;
  taskTotal.value = 1;
  const voiceId = targetVoiceId.value;

  try {
    if (isOnlineVoice(voiceId)) {
      const installTask = await api.desktop.installRegistryVoices({
        voiceIds: [voiceId],
        autoRestart: true,
      });
      if (disposed) {
        return;
      }
      taskStatus.value = (installTask.status as TaskStatus) || "queued";
      taskMessage.value = String(installTask.message ?? "");
      taskCurrent.value = Number(installTask.current) || 0;
      taskTotal.value = Number(installTask.total) || 1;
      const finished = await pollTask(installTask.task_id);
      if (!finished) {
        return;
      }
      if (finished.status !== "completed") {
        applyError.value =
          finished.error ||
          (finished.status === "cancelled"
            ? "在线音色安装已取消"
            : "在线音色安装失败");
        return;
      }
      taskStatus.value = "running";
      taskMessage.value = "正在重算当前句…";
      taskCurrent.value = 0;
      taskTotal.value = 1;
    }
    await api.studio.regenerateSegment(
      props.bookHash,
      props.contentDigest,
      props.segmentId,
      { voiceId },
    );
    if (disposed) {
      return;
    }
    await refreshVoices(true);
    if (disposed) {
      return;
    }
    taskCurrent.value = 1;
    taskStatus.value = "completed";
    emit("applied", {
      bookHash: props.bookHash,
      contentDigest: props.contentDigest,
      characterName: props.characterName,
      voiceId,
      scope: "segment",
      affectedSegments: [props.segmentId],
      affectedDigests: [props.contentDigest],
    });
  } catch (error) {
    taskStatus.value = "failed";
    applyError.value = `重算当前句失败：${failureText(error)}`;
  } finally {
    stopPolling();
    applying.value = false;
    applyScope.value = "";
  }
}

function selectTarget(voiceId: string): void {
  if (!voiceId) {
    return;
  }
  targetVoiceId.value = voiceId;
}

async function handlePersonaSaved(voice: VoiceProfile): Promise<void> {
  await refreshVoices(true);
  if (disposed) {
    return;
  }
  targetVoiceId.value = voice.voice_id;
  personaNotice.value = `已固化「${voice.name || voice.voice_id}」到本地音色库并选中，可点击下方按钮立即应用重算。`;
}

function setAuditionMode(mode: AuditionMode): void {
  if (auditionMode.value === mode) {
    return;
  }
  stopPlayback();
  auditionMode.value = mode;
}

function cycleSampleLine(): void {
  if (!sampleLines.value.length) {
    return;
  }
  sampleIndex.value = (sampleIndex.value + 1) % sampleLines.value.length;
  auditionText.value = sampleLines.value[sampleIndex.value]?.text ?? auditionText.value;
  stopPlayback();
  batchCacheKey = "";
  batchUrls.clear();
}

function closeDrawer(): void {
  stopPlayback();
  releaseAllAuditionUrls();
  emit("close");
}

async function loadRegistryCache(): Promise<void> {
  registryLoading.value = true;
  registryVoices.value = [];
  try {
    const response = await api.desktop.getRegistryVoices({ refresh: false });
    if (disposed) {
      return;
    }
    registryVoices.value = Array.isArray(response.voices) ? response.voices : [];
  } catch {
    if (!disposed) {
      registryVoices.value = [];
    }
  } finally {
    if (!disposed) {
      registryLoading.value = false;
    }
  }
}

async function loadRecommendations(): Promise<void> {
  const token = ++loadToken;
  if (!props.bookHash || !props.characterName) {
    character.value = null;
    recommendations.value = [];
    sampleLines.value = [];
    registryVoices.value = [];
    loadError.value = "缺少书籍或角色信息，无法加载推荐音色。";
    return;
  }
  loadingRecommendations.value = true;
  loadError.value = "";
  try {
    const [response] = await Promise.all([
      api.desktop.castRecommendations(
        props.bookHash,
        props.characterName,
        {
          contentDigest: props.contentDigest,
          limit: RECOMMENDATION_LIMIT,
          includeRegistry: true,
        },
      ),
      loadRegistryCache(),
    ]);
    if (disposed || token !== loadToken) {
      return;
    }
    character.value = response.character ?? null;
    recommendations.value = Array.isArray(response.recommendations)
      ? response.recommendations
      : [];
    sampleLines.value = Array.isArray(response.sampleLines) ? response.sampleLines : [];
    sampleIndex.value = 0;
    const firstText = String(sampleLines.value[0]?.text ?? "").trim();
    auditionText.value =
      firstText || `我是${props.characterName}，这一句先让我试给你听。`;
    targetVoiceId.value =
      response.character?.voice_id ||
      recommendations.value[0]?.voice_id ||
      props.voices[0]?.voice_id ||
      "";
    genderFilter.value =
      response.character && genderBucket(response.character.gender) !== "all"
        ? genderBucket(response.character.gender)
        : "all";
    ageFilter.value = "all";
    genreFilter.value = "all";
    tagFilter.value = "all";
    sourceFilter.value = "all";
    keyword.value = "";
    libraryOpen.value = false;
  } catch (error) {
    if (disposed || token !== loadToken) {
      return;
    }
    character.value = null;
    recommendations.value = [];
    sampleLines.value = [];
    targetVoiceId.value = props.voices[0]?.voice_id ?? "";
    auditionText.value = `我是${props.characterName}，这一句先让我试给你听。`;
    loadError.value = `推荐音色加载失败：${failureText(error)}`;
  } finally {
    if (token === loadToken) {
      loadingRecommendations.value = false;
    }
  }
}

watch(
  () => [props.open, props.bookHash, props.characterName, props.contentDigest] as const,
  ([open]) => {
    if (!open) {
      personaNotice.value = "";
      releaseAllAuditionUrls();
      return;
    }
    releaseAllAuditionUrls();
    personaNotice.value = "";
    lockOnApply.value = true;
    batchLoading.value = false;
    applyError.value = "";
    errorMessage.value = "";
    if (!applying.value) {
      taskStatus.value = "";
      taskMessage.value = "";
      taskCurrent.value = 0;
      taskTotal.value = 0;
    }
    void loadRecommendations();
  },
  { immediate: true },
);

useOverlayLayer(() => props.open, { kind: "modal", close: closeDrawer });

onDeactivated(() => {
  playToken += 1;
  audioHub.pauseOwner("cast-drawer-audition");
  auditionLoading.value = false;
  auditionPlaying.value = false;
});

watch(auditionText, () => {
  batchCacheKey = "";
  batchUrls.clear();
});

onBeforeUnmount(() => {
  disposed = true;
  loadToken += 1;
  stopPolling();
  releaseAllAuditionUrls();
});
</script>

<template>
  <Teleport to="body">
    <div v-if="open" class="fixed inset-0 z-50 flex justify-end">
      <div
        class="cast-drawer-backdrop absolute inset-0"
        aria-hidden="true"
        @click="closeDrawer"
      ></div>

      <aside
        class="cast-drawer relative flex h-full flex-col border-l border-ink-line bg-ink-surface text-ink-text shadow-studio-md"
        :style="{ width: `${drawerPane.size.value}px`, maxWidth: '100vw' }"
        role="dialog"
        aria-modal="true"
        aria-labelledby="cast-voice-drawer-title"
      >
        <ResizeHandle
          axis="x"
          :dragging="drawerPane.dragging.value"
          class="absolute inset-y-0 left-0 z-20"
          aria-label="调整换声抽屉宽度，双击恢复默认"
          @pointerdown="drawerPane.onPointerDown"
          @keydown="drawerPane.onKeyDown"
          @dblclick="drawerPane.resetSize"
        />
        <header
          class="flex shrink-0 items-start justify-between gap-3 border-b border-ink-line px-4 py-3"
        >
          <div class="flex min-w-0 items-start gap-2.5">
            <span
              class="mt-0.5 flex h-8 w-8 shrink-0 items-center justify-center rounded-xl bg-studio-accent-soft text-studio-accent"
            >
              <Sparkles :size="17" :stroke-width="1.75" aria-hidden="true" />
            </span>
            <div class="min-w-0">
              <h2
                id="cast-voice-drawer-title"
                class="truncate text-sm font-semibold"
              >
                换声 · {{ characterName }}
              </h2>
              <p class="mt-0.5 text-[11px] text-ink-secondary">
                真实台词试听 · 智能推荐 · 应用即重算
              </p>
            </div>
          </div>
          <button
            type="button"
            class="flex h-7 w-7 shrink-0 items-center justify-center rounded-full border border-ink-line text-ink-secondary transition-colors hover:bg-ink-chip hover:text-ink-text"
            title="关闭换声抽屉"
            aria-label="关闭换声抽屉"
            @click="closeDrawer"
          >
            <X :size="14" :stroke-width="1.75" aria-hidden="true" />
          </button>
        </header>

        <div
          v-if="applying || applyError"
          class="shrink-0 border-b border-ink-line bg-ink-surface-subtle px-4 py-2.5"
        >
          <div class="flex items-center justify-between gap-2 text-[11px]">
            <span class="flex min-w-0 items-center gap-1.5 font-medium">
              <LoaderCircle
                v-if="applying"
                class="animate-spin"
                :size="13"
                :stroke-width="1.75"
                aria-hidden="true"
              />
              <Check
                v-else-if="!applyError"
                class="text-ink-ok"
                :size="13"
                :stroke-width="1.75"
                aria-hidden="true"
              />
              {{ applyError ? "执行失败" : taskStatusLabel }}
            </span>
            <span
              v-if="!applyError && taskTotal > 0"
              class="font-mono-num shrink-0 text-ink-secondary"
            >
              {{ taskCurrent }} / {{ taskTotal }}
            </span>
          </div>
          <div
            v-if="applying && !applyError"
            class="mt-1.5 h-1.5 overflow-hidden rounded-full bg-ink-chip"
          >
            <div
              class="cast-progress-fill h-full rounded-full bg-studio-accent"
              :style="{ width: `${progressPercent}%` }"
            ></div>
          </div>
          <p v-if="applyError" class="mt-1 text-[11px] text-ink-err">
            {{ applyError }}
          </p>
        </div>

        <div class="min-h-0 flex-1 overflow-y-auto">
          <section class="border-b border-ink-line px-4 py-3">
            <div class="flex flex-wrap items-center gap-1.5">
              <span class="cast-chip">{{ characterGenderLabel }}</span>
              <span class="cast-chip">{{ characterAgeLabel }}</span>
              <span
                v-if="character?.isNarrator"
                class="cast-chip cast-chip--accent"
              >
                <Volume2 :size="11" :stroke-width="1.75" aria-hidden="true" />
                旁白声线
              </span>
              <span
                v-if="character?.isEphemeral"
                class="cast-chip cast-chip--warn"
              >
                临时龙套（仅在本章出现）
              </span>
              <span
                v-for="tag in characterTags"
                :key="tag"
                class="cast-chip"
              >
                {{ tag }}
              </span>
            </div>

            <p
              v-if="character?.persona"
              class="mt-2 text-xs leading-relaxed text-ink-secondary"
            >
              {{ character.persona }}
            </p>

            <div
              class="mt-2 flex flex-wrap items-center justify-between gap-2 rounded-xl border border-studio-accent/40 bg-studio-accent-soft px-2.5 py-2 text-[11px]"
            >
              <div class="flex min-w-0 items-center gap-1.5">
                <span class="shrink-0 text-ink-secondary">当前音色</span>
                <strong
                  class="min-w-0 truncate text-xs font-semibold text-ink-text"
                  :title="currentVoiceDisplayName"
                >
                  {{ currentVoiceDisplayName || "未指定" }}
                </strong>
              </div>
              <div class="flex shrink-0 items-center gap-1.5">
                <button
                  type="button"
                  class="ink-btn gap-1 rounded-lg px-2 py-1 text-[11px]"
                  :disabled="
                    !currentVoiceId ||
                    (auditionLoading && auditionVoiceId === currentVoiceId)
                  "
                  title="试听当前音色"
                  @click="auditionVoice(currentVoiceId)"
                >
                  <LoaderCircle
                    v-if="auditionLoading && auditionVoiceId === currentVoiceId"
                    class="animate-spin"
                    :size="12"
                    :stroke-width="1.75"
                    aria-hidden="true"
                  />
                  <Pause
                    v-else-if="auditionPlaying && auditionVoiceId === currentVoiceId"
                    :size="12"
                    :stroke-width="1.75"
                    aria-hidden="true"
                  />
                  <Play v-else :size="12" :stroke-width="1.75" aria-hidden="true" />
                  试听
                </button>
                <button
                  type="button"
                  class="ink-btn gap-1 rounded-lg px-2 py-1 text-[11px]"
                  :class="{ 'text-studio-accent': character?.lockedByUser }"
                  :disabled="lockToggling || !character"
                  :title="
                    character?.lockedByUser
                      ? '解锁该角色的音色绑定'
                      : '锁定当前音色，避免自动换声'
                  "
                  @click="toggleCastLock"
                >
                  <LoaderCircle
                    v-if="lockToggling"
                    class="animate-spin"
                    :size="12"
                    :stroke-width="1.75"
                    aria-hidden="true"
                  />
                  <Lock
                    v-else-if="character?.lockedByUser"
                    :size="12"
                    :stroke-width="1.75"
                    aria-hidden="true"
                  />
                  <LockOpen
                    v-else
                    :size="12"
                    :stroke-width="1.75"
                    aria-hidden="true"
                  />
                  {{ character?.lockedByUser ? "已锁定" : "锁定音色" }}
                </button>
              </div>
            </div>

            <div
              class="mt-3 rounded-xl border border-ink-line bg-ink-surface-subtle p-3"
            >
              <div class="flex items-start gap-2">
                <textarea
                  v-model="auditionText"
                  rows="2"
                  class="ink-input min-h-[54px] flex-1 resize-y text-xs"
                  placeholder="输入试听台词"
                  aria-label="试听台词"
                ></textarea>
                <button
                  type="button"
                  class="ink-btn shrink-0 gap-1 rounded-lg px-2 py-1 text-[11px]"
                  :disabled="!sampleLines.length"
                  title="在真实台词样本之间循环"
                  @click="cycleSampleLine"
                >
                  <Shuffle :size="12" :stroke-width="1.75" aria-hidden="true" />
                  换一句台词
                </button>
              </div>

              <div class="mt-2 flex flex-wrap items-center gap-2">
                <span class="cast-filter-label">试听方式</span>
                <div class="cast-segment" role="group" aria-label="试听方式">
                  <button
                    type="button"
                    :class="{ 'is-active': auditionMode === 'live' }"
                    :aria-pressed="auditionMode === 'live'"
                    @click="setAuditionMode('live')"
                  >
                    真实台词实时试听
                  </button>
                  <button
                    type="button"
                    :class="{ 'is-active': auditionMode === 'sample' }"
                    :aria-pressed="auditionMode === 'sample'"
                    @click="setAuditionMode('sample')"
                  >
                    默认样音秒播
                  </button>
                </div>
                <span v-if="currentEmotion" class="cast-chip">
                  情绪 · {{ currentEmotion }}
                </span>
                <button
                  type="button"
                  class="ink-btn ink-btn-solid ml-auto gap-1.5 rounded-lg px-2.5 py-1 text-[11px]"
                  :disabled="!targetVoiceId"
                  @click="auditionVoice(targetVoiceId)"
                >
                  <LoaderCircle
                    v-if="auditionLoading && auditionVoiceId === targetVoiceId"
                    class="animate-spin"
                    :size="13"
                    :stroke-width="1.75"
                    aria-hidden="true"
                  />
                  <Pause
                    v-else-if="auditionPlaying && auditionVoiceId === targetVoiceId"
                    :size="13"
                    :stroke-width="1.75"
                    aria-hidden="true"
                  />
                  <Play v-else :size="13" :stroke-width="1.75" aria-hidden="true" />
                  {{
                    auditionLoading && auditionVoiceId === targetVoiceId
                      ? "合成中…"
                      : auditionPlaying && auditionVoiceId === targetVoiceId
                        ? "暂停试听"
                        : "试听目标音色"
                  }}
                </button>
              </div>

              <p v-if="errorMessage" class="mt-2 text-[11px] text-ink-err">
                {{ errorMessage }}
              </p>
              <p
                v-if="isOnlineVoice(auditionVoiceId) || isOnlineVoice(targetVoiceId)"
                class="mt-2 flex items-center gap-1 text-[11px] text-studio-accent"
              >
                <Sparkles :size="11" :stroke-width="1.75" aria-hidden="true" />
                在线样音预览，点击应用后自动下载
              </p>
            </div>
          </section>

          <section class="border-b border-ink-line px-4 py-3">
            <div class="flex flex-wrap items-center justify-between gap-2">
              <div class="flex items-center gap-1.5">
                <Sparkles
                  class="text-studio-accent"
                  :size="14"
                  :stroke-width="1.75"
                  aria-hidden="true"
                />
                <h3 class="text-xs font-semibold">智能推荐候选</h3>
                <span class="text-[10px] text-ink-tertiary">
                  {{ recommendations.length }} 个
                </span>
              </div>
              <button
                type="button"
                class="ink-btn gap-1.5 rounded-lg px-2.5 py-1 text-[11px]"
                :disabled="batchLoading || !recommendations.length"
                @click="auditionTopRecommendations"
              >
                <LoaderCircle
                  v-if="batchLoading"
                  class="animate-spin"
                  :size="13"
                  :stroke-width="1.75"
                  aria-hidden="true"
                />
                <AudioLines
                  v-else
                  :size="13"
                  :stroke-width="1.75"
                  aria-hidden="true"
                />
                {{ batchLoading ? "合成中…" : "一键试听前 3 个推荐" }}
              </button>
            </div>

            <p
              v-if="loadError"
              class="mt-2 whitespace-pre-wrap break-all text-[11px] text-ink-err"
            >
              {{ loadError }}
            </p>
            <p
              v-else-if="loadingRecommendations"
              class="mt-2 flex items-center gap-1.5 text-[11px] text-ink-secondary"
            >
              <LoaderCircle
                class="animate-spin"
                :size="12"
                :stroke-width="1.75"
                aria-hidden="true"
              />
              正在分析本章上下文与占用情况…
            </p>
            <p
              v-else-if="!recommendations.length"
              class="mt-2 text-[11px] text-ink-tertiary"
            >
              暂无推荐音色，可从下方全部音色库挑选。
            </p>

            <div v-else class="mt-2 grid grid-cols-1 gap-2 sm:grid-cols-2">
              <article
                v-for="recommendation in recommendations"
                :key="recommendation.voice_id"
                class="cast-rec"
                :class="{
                  'is-selected': targetVoiceId === recommendation.voice_id,
                }"
                tabindex="0"
                @click="selectTarget(recommendation.voice_id)"
                @keydown.enter.prevent="selectTarget(recommendation.voice_id)"
                @keydown.space.prevent="selectTarget(recommendation.voice_id)"
              >
                <div class="flex items-start justify-between gap-2">
                  <div class="min-w-0 flex-1">
                    <div class="flex min-w-0 items-center gap-1">
                      <p class="truncate text-xs font-medium">
                        {{ recommendation.name || recommendation.voice_id }}
                      </p>
                      <span
                        v-if="recommendation.installed === false"
                        class="cast-badge cast-badge--accent shrink-0"
                      >
                        在线
                      </span>
                    </div>
                    <div class="mt-1 flex flex-wrap gap-1">
                      <span
                        v-if="recommendation.packName"
                        class="cast-tag"
                      >
                        {{ packLabel(recommendation.packName) }}
                      </span>
                      <span
                        v-for="reason in recommendationReasons(recommendation)"
                        :key="reason"
                        class="cast-tag"
                      >
                        {{ reason }}
                      </span>
                    </div>
                  </div>
                  <button
                    type="button"
                    class="cast-play-btn"
                    :class="{
                      'is-active':
                        auditionVoiceId === recommendation.voice_id &&
                        (auditionLoading || auditionPlaying),
                    }"
                    :title="
                      auditionPlaying && auditionVoiceId === recommendation.voice_id
                        ? '暂停试听'
                        : '试听该音色'
                    "
                    :aria-label="
                      auditionPlaying && auditionVoiceId === recommendation.voice_id
                        ? '暂停试听'
                        : '试听该音色'
                    "
                    @click.stop="auditionVoice(recommendation.voice_id)"
                  >
                    <LoaderCircle
                      v-if="
                        auditionLoading &&
                        auditionVoiceId === recommendation.voice_id
                      "
                      class="animate-spin"
                      :size="13"
                      :stroke-width="1.75"
                      aria-hidden="true"
                    />
                    <Pause
                      v-else-if="
                        auditionPlaying &&
                        auditionVoiceId === recommendation.voice_id
                      "
                      :size="13"
                      :stroke-width="1.75"
                      aria-hidden="true"
                    />
                    <Play v-else :size="13" :stroke-width="1.75" aria-hidden="true" />
                  </button>
                </div>

                <div
                  class="mt-2 flex flex-wrap items-center justify-between gap-1.5"
                >
                  <span
                    class="cast-badge"
                    :class="
                      recommendation.occupiedBy.length
                        ? 'cast-badge--muted'
                        : 'cast-badge--ok'
                    "
                  >
                    {{
                      recommendation.occupiedBy.length
                        ? `已由 ${recommendation.occupiedBy.join("、")} 使用`
                        : "本章未占用"
                    }}
                  </span>
                  <span
                    v-if="targetVoiceId === recommendation.voice_id"
                    class="flex items-center gap-1 text-[10px] text-studio-accent"
                  >
                    <Check :size="11" :stroke-width="2" aria-hidden="true" />
                    目标音色
                  </span>
                </div>
              </article>
            </div>
          </section>

          <section class="border-b border-ink-line px-4 py-3">
            <PersonaVoiceDesignPanel
              :key="`${bookHash}:${characterName}`"
              :book-hash="bookHash"
              :character-name="characterName"
              :content-digest="contentDigest"
              @saved="handlePersonaSaved"
            />
            <p
              v-if="personaNotice"
              class="mt-2 flex items-start gap-1.5 text-[11px] text-ink-ok"
            >
              <Check
                class="mt-0.5 shrink-0"
                :size="12"
                :stroke-width="2"
                aria-hidden="true"
              />
              <span>{{ personaNotice }}</span>
            </p>
          </section>

          <section class="px-4 py-3">
            <button
              type="button"
              class="flex w-full items-center justify-between gap-2 text-left"
              :aria-expanded="libraryOpen"
              @click="libraryOpen = !libraryOpen"
            >
              <span class="flex min-w-0 items-center gap-1.5">
                <Volume2
                  class="text-ink-secondary"
                  :size="14"
                  :stroke-width="1.75"
                  aria-hidden="true"
                />
                <span class="text-xs font-semibold">从全部音色库挑选</span>
                <LoaderCircle
                  v-if="registryLoading"
                  class="animate-spin text-ink-tertiary"
                  :size="11"
                  :stroke-width="1.75"
                  aria-hidden="true"
                />
                <span class="text-[10px] text-ink-tertiary">
                  {{ filteredVoices.length }} / {{ libraryVoices.length }}
                </span>
              </span>
              <ChevronUp
                v-if="libraryOpen"
                class="shrink-0 text-ink-tertiary"
                :size="14"
                :stroke-width="1.75"
                aria-hidden="true"
              />
              <ChevronDown
                v-else
                class="shrink-0 text-ink-tertiary"
                :size="14"
                :stroke-width="1.75"
                aria-hidden="true"
              />
            </button>

            <div v-if="libraryOpen" class="mt-3">
              <div class="flex flex-wrap items-center gap-1.5">
                <span class="cast-filter-label">来源</span>
                <button
                  v-for="option in SOURCE_OPTIONS"
                  :key="option.value"
                  type="button"
                  class="cast-pill"
                  :class="{ 'is-active': sourceFilter === option.value }"
                  :aria-pressed="sourceFilter === option.value"
                  @click="sourceFilter = option.value"
                >
                  {{ option.label }}
                </button>
              </div>

              <div class="mt-1.5 flex flex-wrap items-center gap-1.5">
                <span class="cast-filter-label">性别</span>
                <button
                  v-for="option in GENDER_OPTIONS"
                  :key="option.value"
                  type="button"
                  class="cast-pill"
                  :class="{ 'is-active': genderFilter === option.value }"
                  :aria-pressed="genderFilter === option.value"
                  @click="genderFilter = option.value"
                >
                  {{ option.label }}
                </button>
              </div>

              <div class="mt-1.5 flex flex-wrap items-center gap-1.5">
                <span class="cast-filter-label">年龄</span>
                <button
                  v-for="option in AGE_OPTIONS"
                  :key="option.value"
                  type="button"
                  class="cast-pill"
                  :class="{ 'is-active': ageFilter === option.value }"
                  :aria-pressed="ageFilter === option.value"
                  @click="ageFilter = option.value"
                >
                  {{ option.label }}
                </button>
              </div>

              <div class="mt-2 flex flex-wrap items-center gap-2">
                <label class="flex items-center gap-1.5">
                  <span class="cast-filter-label">题材</span>
                  <select
                    v-model="genreFilter"
                    class="ink-input h-7 w-[112px] px-2 py-0 text-[11px]"
                    aria-label="按题材筛选"
                  >
                    <option value="all">全部题材</option>
                    <option v-for="genre in genreOptions" :key="genre" :value="genre">
                      {{ genre }}
                    </option>
                  </select>
                </label>
                <label class="flex items-center gap-1.5">
                  <span class="cast-filter-label">气质</span>
                  <select
                    v-model="tagFilter"
                    class="ink-input h-7 w-[112px] px-2 py-0 text-[11px]"
                    aria-label="按声学质感或气质筛选"
                  >
                    <option value="all">全部气质</option>
                    <option v-for="tag in tagOptions" :key="tag" :value="tag">
                      {{ tag }}
                    </option>
                  </select>
                </label>
                <div class="relative min-w-[150px] flex-1">
                  <Search
                    class="pointer-events-none absolute left-2 top-1/2 -translate-y-1/2 text-ink-tertiary"
                    :size="12"
                    :stroke-width="1.75"
                    aria-hidden="true"
                  />
                  <input
                    v-model="keyword"
                    type="search"
                    class="ink-input h-7 py-0 pl-7 text-[11px]"
                    placeholder="关键词筛选音色"
                    aria-label="关键词筛选音色"
                  />
                </div>
              </div>

              <p class="mt-2 text-[10px] text-ink-tertiary">
                点击音色行选中为目标音色，再点播放按钮用上方台词试听。
              </p>

              <div
                class="mt-1.5 max-h-[300px] overflow-y-auto rounded-xl border border-ink-line"
              >
                <div
                  v-for="voice in filteredVoices"
                  :key="voice.voice_id"
                  class="flex items-center gap-2 border-b border-ink-line px-2.5 py-2 transition-colors last:border-b-0 hover:bg-ink-chip"
                  :class="{
                    'bg-studio-accent-soft': targetVoiceId === voice.voice_id,
                  }"
                >
                  <button
                    type="button"
                    class="min-w-0 flex-1 text-left"
                    :aria-pressed="targetVoiceId === voice.voice_id"
                    @click="selectTarget(voice.voice_id)"
                  >
                    <span class="flex items-center gap-1.5">
                      <span class="truncate text-xs font-medium">
                        {{ voice.name || voice.voice_id }}
                      </span>
                      <span
                        v-if="voice.isOnline"
                        class="cast-badge cast-badge--accent shrink-0"
                      >
                        在线
                      </span>
                      <Check
                        v-if="targetVoiceId === voice.voice_id"
                        class="shrink-0 text-studio-accent"
                        :size="12"
                        :stroke-width="2"
                        aria-hidden="true"
                      />
                      <span
                        v-if="voice.is_narrator"
                        class="cast-badge cast-badge--muted shrink-0"
                      >
                        旁白
                      </span>
                    </span>
                    <span
                      v-if="voice.description"
                      class="mt-0.5 block truncate text-[10px] text-ink-secondary"
                    >
                      {{ voice.description }}
                    </span>
                    <span
                      v-if="voice.isOnline && (voice.packName || voice.pack_name)"
                      class="mt-1 flex flex-wrap gap-1"
                    >
                      <span class="cast-tag">
                        {{ packLabel(voice.packName || voice.pack_name) }}
                      </span>
                    </span>
                    <span
                      v-if="voiceChips(voice).length"
                      class="mt-1 flex flex-wrap gap-1"
                    >
                      <span
                        v-for="chip in voiceChips(voice)"
                        :key="chip"
                        class="cast-tag"
                      >
                        {{ chip }}
                      </span>
                    </span>
                  </button>
                  <button
                    type="button"
                    class="cast-play-btn shrink-0"
                    :class="{
                      'is-active':
                        auditionVoiceId === voice.voice_id &&
                        (auditionLoading || auditionPlaying),
                    }"
                    :title="
                      auditionPlaying && auditionVoiceId === voice.voice_id
                        ? '暂停试听'
                        : '试听该音色'
                    "
                    :aria-label="
                      auditionPlaying && auditionVoiceId === voice.voice_id
                        ? '暂停试听'
                        : '试听该音色'
                    "
                    @click="auditionVoice(voice.voice_id)"
                  >
                    <LoaderCircle
                      v-if="auditionLoading && auditionVoiceId === voice.voice_id"
                      class="animate-spin"
                      :size="13"
                      :stroke-width="1.75"
                      aria-hidden="true"
                    />
                    <Pause
                      v-else-if="
                        auditionPlaying && auditionVoiceId === voice.voice_id
                      "
                      :size="13"
                      :stroke-width="1.75"
                      aria-hidden="true"
                    />
                    <Play v-else :size="13" :stroke-width="1.75" aria-hidden="true" />
                  </button>
                </div>

                <p
                  v-if="!filteredVoices.length"
                  class="px-3 py-5 text-center text-[11px] text-ink-tertiary"
                >
                  没有匹配的音色
                </p>
              </div>
            </div>
          </section>
        </div>

        <footer class="shrink-0 border-t border-ink-line px-4 py-3">
          <div class="mb-2 flex items-center justify-end">
            <label
              class="inline-flex cursor-pointer items-center gap-1.5 text-[11px] text-ink-secondary select-none"
            >
              <input
                v-model="lockOnApply"
                type="checkbox"
                class="accent-[var(--studio-accent)]"
              />
              <span>应用并锁定音色</span>
            </label>
          </div>

          <div class="flex flex-wrap items-center gap-2 text-[11px]">
            <span class="cast-chip">{{ currentVoiceName }}</span>
            <ArrowRight
              class="text-ink-tertiary"
              :size="13"
              :stroke-width="1.75"
              aria-hidden="true"
            />
            <span class="cast-chip cast-chip--accent">{{ targetVoiceName }}</span>
            <span
              v-if="isSameAsCurrentVoice"
              class="rounded-full bg-amber-500/15 px-2 py-0.5 text-[10px] font-medium text-amber-600 dark:text-amber-400"
            >
              与当前音色相同
            </span>
          </div>

          <div class="mt-2 flex flex-wrap items-center justify-end gap-2">
            <template v-if="contentDigest">
              <button
                v-if="segmentId"
                type="button"
                class="ink-btn gap-1.5 rounded-lg px-2.5 py-1 text-[11px]"
                :disabled="!canSubmit"
                @click="applySegment"
              >
                <LoaderCircle
                  v-if="applying && applyScope === 'segment'"
                  class="animate-spin"
                  :size="13"
                  :stroke-width="1.75"
                  aria-hidden="true"
                />
                <Mic v-else :size="13" :stroke-width="1.75" aria-hidden="true" />
                仅修改当前这一句
              </button>
              <button
                type="button"
                class="ink-btn gap-1.5 rounded-lg px-2.5 py-1 text-[11px]"
                :disabled="!canSubmit"
                @click="applyCast('book')"
              >
                <LoaderCircle
                  v-if="applying && applyScope === 'book'"
                  class="animate-spin"
                  :size="13"
                  :stroke-width="1.75"
                  aria-hidden="true"
                />
                重算全书已生成章节
              </button>
              <button
                type="button"
                class="ink-btn ink-btn-solid gap-1.5 rounded-lg px-2.5 py-1 text-[11px]"
                :disabled="!canSubmit"
                @click="applyCast('chapter')"
              >
                <LoaderCircle
                  v-if="applying && applyScope === 'chapter'"
                  class="animate-spin"
                  :size="13"
                  :stroke-width="1.75"
                  aria-hidden="true"
                />
                <Sparkles
                  v-else
                  :size="13"
                  :stroke-width="1.75"
                  aria-hidden="true"
                />
                应用并重算本章该角色
              </button>
            </template>
            <template v-else>
              <button
                type="button"
                class="ink-btn ink-btn-solid gap-1.5 rounded-lg px-2.5 py-1 text-[11px]"
                :disabled="!canSubmit"
                @click="applyCast('book')"
              >
                <LoaderCircle
                  v-if="applying && applyScope === 'book'"
                  class="animate-spin"
                  :size="13"
                  :stroke-width="1.75"
                  aria-hidden="true"
                />
                <Sparkles
                  v-else
                  :size="13"
                  :stroke-width="1.75"
                  aria-hidden="true"
                />
                重算全书已生成章节
              </button>
            </template>
          </div>

          <p class="mt-1 text-right text-[10px] text-ink-tertiary">
            {{ scopeHint }}
          </p>
        </footer>
      </aside>
    </div>
  </Teleport>
</template>

<style scoped>
.cast-drawer {
  width: 600px;
  max-width: 100vw;
  animation: cast-drawer-in 160ms ease-out;
}

.cast-drawer-backdrop {
  background: rgb(15 23 42 / 36%);
}

.cast-chip {
  display: inline-flex;
  align-items: center;
  gap: 4px;
  padding: 1px 7px;
  border: 1px solid var(--ink-line);
  border-radius: 999px;
  background: var(--ink-surface-subtle);
  color: var(--ink-text-secondary);
  font-size: 10.5px;
  line-height: 16px;
  white-space: nowrap;
}

.cast-chip--accent {
  border-color: var(--studio-accent);
  background: var(--studio-accent-soft);
  color: var(--studio-accent);
}

.cast-chip--warn {
  border-color: var(--ink-semantic-warn);
  color: var(--ink-semantic-warn);
  background: transparent;
}

.cast-filter-label {
  flex: none;
  color: var(--ink-text-tertiary);
  font-size: 10.5px;
}

.cast-rec {
  display: flex;
  flex-direction: column;
  padding: 9px 10px;
  border: 1px solid var(--ink-line);
  border-radius: 12px;
  background: var(--ink-surface);
  cursor: pointer;
  transition:
    border-color 120ms ease,
    background-color 120ms ease,
    box-shadow 120ms ease;
}

.cast-rec:hover {
  border-color: var(--ink-text-tertiary);
}

.cast-rec:focus-visible {
  outline: 2px solid var(--studio-ring);
  outline-offset: 1px;
}

.cast-rec.is-selected {
  border-color: var(--studio-accent);
  background: var(--studio-accent-soft);
  box-shadow: 0 0 0 1px var(--studio-accent);
}

.cast-tag {
  display: inline-flex;
  padding: 0 5px;
  border: 1px solid var(--ink-line);
  border-radius: 4px;
  background: var(--ink-surface-subtle);
  color: var(--ink-text-secondary);
  font-size: 10px;
  line-height: 15px;
  white-space: nowrap;
}

.cast-badge {
  display: inline-flex;
  align-items: center;
  padding: 0 5px;
  border: 1px solid var(--ink-line);
  border-radius: 4px;
  font-size: 10px;
  line-height: 16px;
  white-space: nowrap;
}

.cast-badge--ok {
  border-color: var(--ink-semantic-ok);
  color: var(--ink-semantic-ok);
}

.cast-badge--accent {
  border-color: var(--studio-accent);
  background: var(--studio-accent-soft);
  color: var(--studio-accent);
}

.cast-badge--muted {
  background: var(--ink-surface-subtle);
  color: var(--ink-text-tertiary);
}

.cast-play-btn {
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

.cast-play-btn:hover {
  border-color: var(--studio-accent);
  background: var(--studio-accent-soft);
  color: var(--studio-accent);
}

.cast-play-btn:focus-visible {
  outline: 2px solid var(--studio-ring);
  outline-offset: 1px;
}

.cast-play-btn.is-active {
  border-color: var(--studio-accent);
  background: var(--studio-accent-soft);
  color: var(--studio-accent);
}

.cast-segment {
  display: inline-flex;
  gap: 2px;
  padding: 2px;
  border: 1px solid var(--ink-line);
  border-radius: 8px;
  background: var(--ink-surface);
}

.cast-segment button {
  height: 24px;
  padding: 0 8px;
  border: 0;
  border-radius: 6px;
  background: transparent;
  color: var(--ink-text-secondary);
  font: inherit;
  font-size: 11px;
  line-height: 1;
  white-space: nowrap;
  cursor: pointer;
  transition:
    background-color 100ms ease,
    color 100ms ease;
}

.cast-segment button:hover {
  background: var(--ink-chip);
  color: var(--ink-text);
}

.cast-segment button:focus-visible {
  outline: 1px solid var(--studio-accent);
  outline-offset: 1px;
}

.cast-segment button.is-active {
  background: var(--studio-accent-soft);
  color: var(--studio-accent);
}

.cast-pill {
  height: 24px;
  padding: 0 9px;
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

.cast-pill:hover {
  background: var(--ink-chip);
  color: var(--ink-text);
}

.cast-pill:focus-visible {
  outline: 1px solid var(--studio-accent);
  outline-offset: 1px;
}

.cast-pill.is-active {
  border-color: var(--studio-accent);
  background: var(--studio-accent-soft);
  color: var(--studio-accent);
}

.cast-progress-fill {
  transition: width 300ms ease;
}

@keyframes cast-drawer-in {
  from {
    opacity: 0;
    transform: translateX(16px);
  }
  to {
    opacity: 1;
    transform: translateX(0);
  }
}

@media (prefers-reduced-motion: reduce) {
  .cast-drawer {
    animation: none;
  }

  .cast-rec,
  .cast-play-btn,
  .cast-segment button,
  .cast-pill {
    transition: none;
  }

  .cast-progress-fill {
    transition: none;
  }
}
</style>
