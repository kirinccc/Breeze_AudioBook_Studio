<script setup lang="ts">
import {
  computed,
  onActivated,
  onBeforeUnmount,
  onDeactivated,
  onMounted,
  reactive,
  ref,
  type Component,
  watch,
} from "vue";
import {
  Archive,
  ArchiveRestore,
  Check,
  ChevronDown,
  ChevronUp,
  CloudDownload,
  Download,
  FlaskConical,
  GitCompareArrows,
  Globe,
  Grid3x3,
  Layers,
  LoaderCircle,
  MicVocal,
  Package,
  Pause,
  Pencil,
  Play,
  Plus,
  RefreshCw,
  Save,
  Search,
  Shuffle,
  Sparkles,
  Star,
  Trash2,
  TriangleAlert,
  Upload,
  Waves,
  X,
} from "lucide-vue-next";

import {
  api,
  type BakeDefaultVoicesRequest,
  type DefaultVoicePreset,
  type DesktopTask,
  type PatchVoiceRequest,
  type RegistryInstallPayload,
  type RegistryPackItem,
  type RegistrySourceError,
  type RegistryVoiceItem,
  type VoiceCatalogFacetsResponse,
  type VoiceFacetItem,
  type VoiceProfile,
} from "../api/client";
import ConfirmModal from "../components/ConfirmModal.vue";
import InkSwitch from "../components/InkSwitch.vue";
import ResizeHandle from "../components/studio/ResizeHandle.vue";
import StudioSelect from "../components/studio/StudioSelect.vue";
import StudioSlider from "../components/studio/StudioSlider.vue";
import VoiceClonePanel from "../components/studio/VoiceClonePanel.vue";
import VoiceDesignPanel from "../components/studio/VoiceDesignPanel.vue";
import WaveformCanvas from "../components/studio/WaveformCanvas.vue";
import { useOverlayLayer } from "../composables/useOverlayStack";
import { useResizablePane } from "../composables/useResizablePane";
import {
  appStore,
  pushToast,
  refreshEngineStatus,
  refreshTasks,
  refreshVoices,
} from "../stores/appStore";
import * as audioHub from "../utils/audioHub";
import {
  originTypeLabel,
  packLabel,
  voiceCategoryLabel,
} from "../utils/voiceLabels";

const editDrawerPane = useResizablePane({
  storageKey: "voiceWorkshop.editDrawer",
  defaultSize: 448,
  minSize: 360,
  maxSize: () => Math.min(760, window.innerWidth - 32),
  axis: "x",
  edge: "left",
});

type WorkshopTab =
  | "all"
  | "marketplace"
  | "defaults"
  | "design"
  | "clone";

type RegistryStatusFilter =
  | "all"
  | "not_installed"
  | "installed"
  | "update_available";

interface PresetGroup {
  key: string;
  title: string;
  hint: string;
}

interface FilterOption {
  value: string;
  label: string;
}

type FacetKey = "genres" | "timbre_tags" | "persona_tags" | "pack_name";

interface FacetGroup {
  key: FacetKey;
  label: string;
}

interface DimensionTag {
  label: string;
  value: string;
}

interface SampleEntry {
  url: string;
  peaks: number[];
  loading: boolean;
  duration: number;
  progress: number;
  playing: boolean;
  revision: number;
}

interface AuditionResultView {
  voiceId: string;
  name: string;
  durationMs: number;
  url: string;
  peaks: number[];
  progress: number;
  playing: boolean;
}

const TABS: ReadonlyArray<{
  key: WorkshopTab;
  label: string;
  icon: Component;
}> = [
  { key: "all", label: "全部音色", icon: Grid3x3 },
  { key: "marketplace", label: "在线广场", icon: Globe },
  { key: "defaults", label: "标准预设矩阵", icon: Layers },
  { key: "design", label: "音色设计", icon: Sparkles },
  { key: "clone", label: "声纹克隆", icon: MicVocal },
];

const PRESET_GROUPS: ReadonlyArray<PresetGroup> = [
  { key: "narrator", title: "旁白", hint: "叙事主线，先定旁白" },
  { key: "male", title: "男声角色", hint: "男性角色与少年声线" },
  { key: "female", title: "女声角色", hint: "女性角色与少女声线" },
  { key: "special", title: "童声 · 播客 · 系统", hint: "特殊场景与功能音色" },
];

const GENDER_OPTIONS: FilterOption[] = [
  { value: "all", label: "全部性别" },
  { value: "M", label: "男声" },
  { value: "F", label: "女声" },
  { value: "U", label: "中性" },
];

const AGE_OPTIONS: FilterOption[] = [
  { value: "all", label: "全部年龄" },
  { value: "child", label: "童声" },
  { value: "youth", label: "青年" },
  { value: "adult", label: "成年" },
  { value: "middle", label: "中年" },
  { value: "elder", label: "老年" },
];

const LANGUAGE_OPTIONS: FilterOption[] = [
  { value: "all", label: "全部语种" },
  { value: "zh", label: "中文" },
  { value: "zh-en", label: "中英双语" },
  { value: "en", label: "英文" },
];

const CATEGORY_OPTIONS: FilterOption[] = [
  { value: "all", label: "全部分类" },
  { value: "narrator", label: "旁白" },
  { value: "character", label: "角色" },
  { value: "podcast", label: "播客" },
  { value: "system", label: "系统" },
];

const REGISTRY_STATUS_OPTIONS: FilterOption[] = [
  { value: "all", label: "全部状态" },
  { value: "not_installed", label: "未安装" },
  { value: "installed", label: "已安装" },
  { value: "update_available", label: "可更新" },
];

const FORM_GENDER_OPTIONS = GENDER_OPTIONS.filter(
  (option) => option.value !== "all",
);
const FORM_AGE_OPTIONS = AGE_OPTIONS.filter(
  (option) => option.value !== "all",
);
const FORM_LANGUAGE_OPTIONS = LANGUAGE_OPTIONS.filter(
  (option) => option.value !== "all",
);
const FORM_CATEGORY_OPTIONS = CATEGORY_OPTIONS.filter(
  (option) => option.value !== "all",
);

const EMOTIONS: ReadonlyArray<string> = [
  "平静自然",
  "开心轻快",
  "低沉克制",
  "惊讶激昂",
];

const VOCAL_TAGS: ReadonlyArray<string> = ["[笑]", "[叹气]", "[咳嗽]", "[清嗓子]"];

const FACET_GROUPS: ReadonlyArray<FacetGroup> = [
  { key: "genres", label: "题材" },
  { key: "timbre_tags", label: "声学质感" },
  { key: "persona_tags", label: "人设气质" },
  { key: "pack_name", label: "音色包来源" },
];

function emptyFacets(): VoiceCatalogFacetsResponse {
  return {
    gender: [],
    age: [],
    genres: [],
    timbre_tags: [],
    persona_tags: [],
    pack_name: [],
  };
}

const AUDITION_TEXT =
  "你好，这是一段音色试听。愿这段声音，陪你听完整个故事。";
const TERMINAL_STATUSES = new Set(["completed", "failed", "cancelled"]);

const activeTab = ref<WorkshopTab>("all");
const defaultVoices = ref<DefaultVoicePreset[]>([]);
const includeArchived = ref(false);
const archivedVoices = ref<VoiceProfile[]>([]);
const voices = computed(() =>
  includeArchived.value ? archivedVoices.value : appStore.voices,
);
const presetsLoading = ref(true);
const voicesLoading = ref(false);
const selectedPresetIds = ref<Set<string>>(new Set());
const submittingBake = ref(false);
const bakeTask = ref<DesktopTask | null>(null);
const favoriteBusyId = ref("");
const deletingId = ref("");

const search = ref("");
const genderFilter = ref("all");
const ageFilter = ref("all");
const languageFilter = ref("all");
const categoryFilter = ref("all");
const narratorOnly = ref(false);
const favoriteOnly = ref(false);

const facets = ref<VoiceCatalogFacetsResponse>(emptyFacets());
const facetFilters = reactive<Record<FacetKey, string[]>>({
  genres: [],
  timbre_tags: [],
  persona_tags: [],
  pack_name: [],
});

// Online marketplace + archive management
const archivingPresets = ref(false);
const restoringId = ref("");

const registryVoices = ref<RegistryVoiceItem[]>([]);
const registryPacks = ref<RegistryPackItem[]>([]);
const registryFacets = ref<VoiceCatalogFacetsResponse>(emptyFacets());
const registryLoading = ref(false);
const registryUpdateCount = ref(0);
const registryInstalledCount = ref(0);
const registryTotalCount = ref(0);
const registryCompatible = ref(true);
const registryEngineCompat = ref("");
const registrySourceErrors = ref<RegistrySourceError[]>([]);
const registryUpdatedAt = ref("");
const registryCanAutoRestart = ref(true);
const registryInstallTask = ref<DesktopTask | null>(null);

const registrySearch = ref("");
const registryGender = ref("all");
const registryAge = ref("all");
const registryGenre = ref("all");
const registryTimbre = ref("all");
const registryPersona = ref("all");
const registryStatus = ref<RegistryStatusFilter>("all");

const importInput = ref<HTMLInputElement | null>(null);
const importTask = ref<DesktopTask | null>(null);

const samples = reactive<Record<string, SampleEntry>>({});
const compareIds = ref<string[]>([]);
const trayCollapsed = ref(false);

const auditionText = ref(AUDITION_TEXT);
const auditionInstruction = ref("");
const auditionCfg = ref(3);
const auditionBusy = ref(false);
const auditionResults = ref<AuditionResultView[]>([]);

const editDrawer = reactive({
  open: false,
  voiceId: "",
  name: "",
  description: "",
  gender: "U",
  age: "adult",
  language: "zh",
  category: "character",
  tags: "",
  timbreTags: "",
  personaTags: "",
  genres: "",
  packName: "",
  baseCps: null as number | null,
  isNarrator: false,
  cfgEnabled: false,
  cfgScale: 3,
  sampleText: "",
  busy: false,
});

const bakeEditor = reactive({
  open: false,
  busy: false,
  voiceId: "",
  name: "",
  seed: 42,
  description: "",
  sampleText: "",
  cfgScale: 3,
});

type ConfirmAction =
  | "delete"
  | "bakeAll"
  | "archivePresets"
  | "syncAll"
  | null;

const confirmDialog = reactive({
  open: false,
  kind: null as ConfirmAction,
  title: "",
  message: "",
  danger: false,
  voice: null as VoiceProfile | null,
});

let disposed = false;
let activatedOnce = false;
let isViewActive = true;
const handledBakeTaskIds = new Set<string>();
const handledImportTaskIds = new Set<string>();
const handledRegistryTaskIds = new Set<string>();

const presetsByGroup = computed(() =>
  PRESET_GROUPS.map((group) => ({
    ...group,
    voices: defaultVoices.value.filter(
      (preset) => presetGroupKey(preset) === group.key,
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

const favoriteCount = computed(
  () => voices.value.filter((voice) => voice.favorite).length,
);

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

const filteredVoices = computed(() => {
  const keyword = search.value.trim().toLocaleLowerCase();
  return voices.value.filter((voice) => {
    if (narratorOnly.value && !voice.is_narrator) {
      return false;
    }
    if (favoriteOnly.value && !voice.favorite) {
      return false;
    }
    if (
      genderFilter.value !== "all" &&
      normalizeKey(voice.gender) !== genderFilter.value
    ) {
      return false;
    }
    if (
      ageFilter.value !== "all" &&
      normalizeKey(voice.age) !== ageFilter.value
    ) {
      return false;
    }
    if (!matchesLanguage(voice, languageFilter.value)) {
      return false;
    }
    if (
      categoryFilter.value !== "all" &&
      voiceCategory(voice) !== categoryFilter.value
    ) {
      return false;
    }
    for (const group of FACET_GROUPS) {
      if (!matchesFacetFilter(voice, group.key)) {
        return false;
      }
    }
    if (!keyword) {
      return true;
    }
    const haystack = [
      voice.name,
      voice.description,
      voice.voice_id,
      languageLabel(voice.language),
      categoryLabel(voiceCategory(voice)),
      voice.pack_name ?? "",
      packLabel(voice.pack_name),
      ...voiceTags(voice),
      ...facetValues(voice.genres),
      ...facetValues(voice.timbre_tags),
      ...facetValues(voice.persona_tags),
    ]
      .join(" ")
      .toLocaleLowerCase();
    return haystack.includes(keyword);
  });
});

const archivablePresetCount = computed(
  () =>
    voices.value.filter(
      (voice) =>
        !voice.archived &&
        (voice.source === "preset" ||
          presetIdSet.value.has(voice.voice_id)),
    ).length,
);

const filteredRegistryVoices = computed(() => {
  const keyword = registrySearch.value.trim().toLocaleLowerCase();
  return registryVoices.value.filter((voice) => {
    if (
      registryGender.value !== "all" &&
      normalizeKey(voice.gender) !== registryGender.value
    ) {
      return false;
    }
    if (
      registryAge.value !== "all" &&
      normalizeKey(voice.age) !== registryAge.value
    ) {
      return false;
    }
    if (!matchesRegistryFacet(voice.genres, registryGenre.value)) {
      return false;
    }
    if (!matchesRegistryFacet(voice.timbre_tags, registryTimbre.value)) {
      return false;
    }
    if (!matchesRegistryFacet(voice.persona_tags, registryPersona.value)) {
      return false;
    }
    if (
      registryStatus.value !== "all" &&
      registryStatusOf(voice) !== registryStatus.value
    ) {
      return false;
    }
    if (!keyword) {
      return true;
    }
    const haystack = [
      voice.name,
      voice.description,
      voice.voice_id,
      voice.pack_name ?? "",
      packLabel(voice.pack_name),
      ...facetValues(voice.tags),
      ...facetValues(voice.genres),
      ...facetValues(voice.timbre_tags),
      ...facetValues(voice.persona_tags),
    ]
      .join(" ")
      .toLocaleLowerCase();
    return haystack.includes(keyword);
  });
});

const registryGenreOptions = computed(() =>
  registryFacetSelectOptions(registryFacets.value.genres, "全部题材"),
);

const registryTimbreOptions = computed(() =>
  registryFacetSelectOptions(registryFacets.value.timbre_tags, "全部质感"),
);

const registryPersonaOptions = computed(() =>
  registryFacetSelectOptions(registryFacets.value.persona_tags, "全部人设"),
);

const activeRegistryFilterCount = computed(() => {
  let count = 0;
  if (registrySearch.value.trim()) {
    count += 1;
  }
  for (const value of [
    registryGender.value,
    registryAge.value,
    registryGenre.value,
    registryTimbre.value,
    registryPersona.value,
    registryStatus.value,
  ]) {
    if (value !== "all") {
      count += 1;
    }
  }
  return count;
});

const registrySyncCandidates = computed(() =>
  registryVoices.value.filter((voice) => {
    const status = registryStatusOf(voice);
    return status === "not_installed" || status === "update_available";
  }),
);

const registrySyncCount = computed(() => registrySyncCandidates.value.length);

const registrySyncBytes = computed(() =>
  registrySyncCandidates.value.reduce((total, voice) => {
    const size = Number(voice.breeze_size_bytes);
    return total + (Number.isFinite(size) && size > 0 ? size : 0);
  }, 0),
);

const registrySyncEtaText = computed(() => {
  const count = registrySyncCount.value;
  if (!count) {
    return "0";
  }
  const low = Math.max(1, Math.ceil(count / 60));
  return `${low}–${low * 2}`;
});

interface RegistryPackPill {
  packId: string;
  name: string;
  description: string;
  installed: number;
  total: number;
}

const registryPackPills = computed<RegistryPackPill[]>(() => {
  const pills: RegistryPackPill[] = [];
  for (const pack of registryPacks.value) {
    const packId = String(pack.pack_id ?? "").trim();
    if (!packId) {
      continue;
    }
    const matched = registryVoices.value.filter((voice) =>
      registryVoicePacks(voice).includes(packId),
    );
    const declared = Number(pack.count);
    pills.push({
      packId,
      name: pack.name || packLabel(packId) || packId,
      description: pack.description || "",
      installed: matched.filter((voice) => isRegistryInstalled(voice)).length,
      total: Number.isFinite(declared) && declared > 0 ? declared : matched.length,
    });
  }
  const weight = (packId: string): number =>
    packId === "core_starter" ? 0 : 1;
  return pills.sort((left, right) => weight(left.packId) - weight(right.packId));
});

const confirmBusy = computed(() => {
  if (confirmDialog.kind === "delete") {
    return Boolean(deletingId.value);
  }
  if (confirmDialog.kind === "archivePresets") {
    return archivingPresets.value;
  }
  if (confirmDialog.kind === "syncAll") {
    return Boolean(runningRegistryTask.value);
  }
  return submittingBake.value;
});

const confirmLabel = computed(() => {
  if (confirmDialog.kind === "delete") {
    return "删除";
  }
  if (confirmDialog.kind === "archivePresets") {
    return "确认归档";
  }
  if (confirmDialog.kind === "syncAll") {
    return "确认同步";
  }
  return "开始重烘";
});

const facetFilterCount = computed(() =>
  FACET_GROUPS.reduce(
    (total, group) => total + facetFilters[group.key].length,
    0,
  ),
);

const hasFacetOptions = computed(() =>
  FACET_GROUPS.some((group) => facetOptions(group.key).length > 0),
);

const activeFilterCount = computed(() => {
  let count = 0;
  if (search.value.trim()) {
    count += 1;
  }
  for (const value of [
    genderFilter.value,
    ageFilter.value,
    languageFilter.value,
    categoryFilter.value,
  ]) {
    if (value !== "all") {
      count += 1;
    }
  }
  if (narratorOnly.value) {
    count += 1;
  }
  if (favoriteOnly.value) {
    count += 1;
  }
  return count + facetFilterCount.value;
});

const compareVoices = computed(() =>
  compareIds.value
    .map((id) => voices.value.find((voice) => voice.voice_id === id))
    .filter((voice): voice is VoiceProfile => Boolean(voice)),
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

const bakePercent = computed(() => progressPercent(runningBakeTask.value));

const runningImportTask = computed<DesktopTask | null>(() => {
  if (importTask.value && !isTerminal(importTask.value.status)) {
    return importTask.value;
  }
  return (
    appStore.tasks.find(
      (task) => task.kind === "import_voice_pack" && !isTerminal(task.status),
    ) ?? null
  );
});

const importPercent = computed(() =>
  progressPercent(runningImportTask.value),
);

const runningRegistryTask = computed<DesktopTask | null>(() => {
  if (
    registryInstallTask.value &&
    !isTerminal(registryInstallTask.value.status)
  ) {
    return registryInstallTask.value;
  }
  return (
    appStore.tasks.find(
      (task) =>
        task.kind === "registry_install" && !isTerminal(task.status),
    ) ?? null
  );
});

const registryInstallPercent = computed(() =>
  progressPercent(runningRegistryTask.value),
);

const canRunAudition = computed(
  () =>
    compareIds.value.length > 0 &&
    auditionText.value.trim().length > 0 &&
    !auditionBusy.value,
);

const scrollPaddingClass = computed(() => {
  if (!compareIds.value.length) {
    return "pb-6";
  }
  return trayCollapsed.value ? "pb-32" : "pb-[28rem]";
});

function normalizeKey(value: string | undefined): string {
  return String(value ?? "").trim().toLocaleLowerCase();
}

function isTerminal(status: string): boolean {
  return TERMINAL_STATUSES.has(String(status ?? ""));
}

function progressPercent(task: DesktopTask | null): number {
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
}

function presetGroupKey(preset: DefaultVoicePreset): string {
  if (preset.isNarrator) {
    return "narrator";
  }
  if (preset.age === "child") {
    return "special";
  }
  if (preset.tags.includes("播客") || preset.tags.includes("系统")) {
    return "special";
  }
  if (preset.gender === "M") {
    return "male";
  }
  if (preset.gender === "F") {
    return "female";
  }
  return "special";
}

function presetSampleId(preset: DefaultVoicePreset): string {
  return preset.existingVoiceId || preset.voiceId;
}

function voiceTags(voice: VoiceProfile): string[] {
  return Array.isArray(voice.tags) ? voice.tags : [];
}

function facetValues(values: string[] | undefined): string[] {
  if (!Array.isArray(values)) {
    return [];
  }
  return values.map((value) => String(value ?? "").trim()).filter(Boolean);
}

function facetOptions(key: FacetKey) {
  return facets.value[key] ?? [];
}

function facetValueLabel(key: FacetKey, value: string): string {
  return key === "pack_name" ? packLabel(value) : value;
}

function isFacetActive(key: FacetKey, value: string): boolean {
  return facetFilters[key].includes(value);
}

function toggleFacet(key: FacetKey, value: string): void {
  const selected = facetFilters[key];
  const index = selected.indexOf(value);
  if (index >= 0) {
    selected.splice(index, 1);
  } else {
    selected.push(value);
  }
}

function clearFacetFilters(): void {
  for (const group of FACET_GROUPS) {
    facetFilters[group.key].splice(0);
  }
}

function voiceFacetValues(voice: VoiceProfile, key: FacetKey): string[] {
  switch (key) {
    case "genres":
      return facetValues(voice.genres);
    case "timbre_tags":
      return facetValues(voice.timbre_tags);
    case "persona_tags":
      return facetValues(voice.persona_tags);
    case "pack_name":
      return facetValues([voice.pack_name ?? ""]);
  }
}

function matchesFacetFilter(voice: VoiceProfile, key: FacetKey): boolean {
  const selected = facetFilters[key];
  if (!selected.length) {
    return true;
  }
  const values = voiceFacetValues(voice, key);
  return selected.some((value) => values.includes(value));
}

function voiceDimensionTags(voice: {
  genres?: string[];
  timbre_tags?: string[];
  persona_tags?: string[];
}): DimensionTag[] {
  const groups: ReadonlyArray<[string, string[]]> = [
    ["题材", facetValues(voice.genres)],
    ["质感", facetValues(voice.timbre_tags)],
    ["人设", facetValues(voice.persona_tags)],
  ];
  const tags: DimensionTag[] = [];
  for (const [label, values] of groups) {
    for (const value of values) {
      if (!tags.some((tag) => tag.label === label && tag.value === value)) {
        tags.push({ label, value });
      }
    }
  }
  return tags;
}

function registryStatusOf(voice: RegistryVoiceItem): string {
  const status = normalizeKey(voice.status);
  if (status === "update_available") {
    return "update_available";
  }
  if (status === "installed") {
    return "installed";
  }
  return "not_installed";
}

function isRegistryInstalled(voice: RegistryVoiceItem): boolean {
  const status = registryStatusOf(voice);
  return status === "installed" || status === "update_available";
}

function isRegistryCustomConflict(voice: RegistryVoiceItem): boolean {
  return Boolean(voice.conflict_custom);
}

function registryStatusLabel(voice: RegistryVoiceItem): string {
  if (isRegistryCustomConflict(voice)) {
    return "自定义冲突（已保护）";
  }
  const status = registryStatusOf(voice);
  if (status === "update_available") {
    return "可更新";
  }
  if (status === "installed") {
    return "已安装";
  }
  return "未安装";
}

function registryVoicePacks(voice: RegistryVoiceItem): string[] {
  const packs = Array.isArray(voice.pack_ids)
    ? voice.pack_ids.map((value) => String(value ?? "").trim()).filter(Boolean)
    : [];
  const packName = String(voice.pack_name ?? "").trim();
  if (packName && !packs.includes(packName)) {
    packs.push(packName);
  }
  return packs;
}

function matchesRegistryFacet(
  values: string[] | undefined,
  filter: string,
): boolean {
  if (filter === "all") {
    return true;
  }
  return facetValues(values).includes(filter);
}

function registryFacetSelectOptions(
  items: VoiceFacetItem[] | undefined,
  allLabel: string,
): FilterOption[] {
  const options: FilterOption[] = [{ value: "all", label: allLabel }];
  for (const item of items ?? []) {
    options.push({
      value: item.value,
      label: `${item.value} (${item.count})`,
    });
  }
  return options;
}

function formatSize(bytes: number): string {
  if (!Number.isFinite(bytes) || bytes <= 0) {
    return "体积未知";
  }
  if (bytes >= 1024 * 1024 * 1024) {
    return `${(bytes / (1024 * 1024 * 1024)).toFixed(1)} GB`;
  }
  if (bytes >= 1024 * 1024) {
    return `${(bytes / (1024 * 1024)).toFixed(1)} MB`;
  }
  return `${Math.max(1, Math.round(bytes / 1024))} KB`;
}

function baseCpsText(value: number | null | undefined): string {
  if (typeof value !== "number" || !Number.isFinite(value) || value <= 0) {
    return "";
  }
  return `${value.toFixed(1)} 字/秒`;
}

function genderLabel(gender: string | undefined): string {
  const key = normalizeKey(gender).toUpperCase();
  if (key === "M") {
    return "男";
  }
  if (key === "F") {
    return "女";
  }
  return "中性";
}

function ageLabel(age: string | undefined): string {
  const key = normalizeKey(age);
  const labels: Record<string, string> = {
    child: "童声",
    youth: "青年",
    adult: "成年",
    middle: "中年",
    elder: "老年",
  };
  return labels[key] ?? (key || "未标注");
}

function voiceCategory(voice: VoiceProfile): string {
  const key = normalizeKey(voice.category);
  if (key) {
    return key;
  }
  return voice.is_narrator ? "narrator" : "character";
}

function categoryLabel(category: string | undefined): string {
  return voiceCategoryLabel(category) || "角色";
}

function languageLabel(language: string | undefined): string {
  const key = normalizeKey(language);
  if (!key) {
    return "中文";
  }
  if (key.includes("zh") && key.includes("en")) {
    return "双语";
  }
  if (key === "zh" || key.startsWith("zh-")) {
    return "中文";
  }
  if (key.startsWith("en")) {
    return "英文";
  }
  return language ?? key;
}

function matchesLanguage(voice: VoiceProfile, filter: string): boolean {
  if (filter === "all") {
    return true;
  }
  const key = normalizeKey(voice.language) || "zh";
  if (filter === "zh-en") {
    return key.includes("zh") && key.includes("en");
  }
  if (filter === "zh") {
    return key.startsWith("zh") && !key.includes("en");
  }
  if (filter === "en") {
    return key.startsWith("en");
  }
  return key === filter;
}

function sourceLabel(voice: VoiceProfile): string {
  if (voice.source === "preset" || presetIdSet.value.has(voice.voice_id)) {
    return "标准预设";
  }
  if (voice.source === "registry") {
    return "精选音色库";
  }
  if (voice.source === "designed") {
    return "音色设计";
  }
  if (voice.source === "cloned") {
    return "声纹克隆";
  }
  if (voice.voice_type === "personal") {
    return "个人音色";
  }
  return "引擎音色";
}

function canDeleteVoice(voice: VoiceProfile): boolean {
  return (
    !presetIdSet.value.has(voice.voice_id) && voice.source !== "preset"
  );
}

function splitTags(text: string): string[] {
  const tags: string[] = [];
  for (const part of String(text ?? "").split(/[,，、]/)) {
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
    return 3;
  }
  return Math.min(4.5, Math.max(1, Math.round(numeric * 10) / 10));
}

function failureText(error: unknown): string {
  if (error instanceof Error) {
    return error.message;
  }
  return String(error);
}

function resetFilters(): void {
  search.value = "";
  genderFilter.value = "all";
  ageFilter.value = "all";
  languageFilter.value = "all";
  categoryFilter.value = "all";
  narratorOnly.value = false;
  favoriteOnly.value = false;
  clearFacetFilters();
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

async function loadFacets(
  includeArchivedFacets = includeArchived.value,
): Promise<void> {
  try {
    facets.value = await api.desktop.voiceFacets(includeArchivedFacets);
  } catch {
    // Facets are decorative; a failure must not block the catalogue.
  }
}

async function loadVoices(silent = false, force = false): Promise<void> {
  voicesLoading.value = true;
  try {
    if (includeArchived.value) {
      const response = await api.v1.listVoices({
        page_size: 200,
        include_archived: true,
      });
      archivedVoices.value = response.voices ?? [];
      await loadFacets(true);
    } else {
      await Promise.all([refreshVoices(force), loadFacets(false)]);
    }
  } catch (error) {
    if (!silent) {
      pushToast(`读取音色库失败：${failureText(error)}`, "err");
    }
  } finally {
    voicesLoading.value = false;
  }
}

watch(includeArchived, () => {
  void loadVoices(false, true);
});

async function loadRegistryVoices(
  force = false,
  silent = false,
): Promise<void> {
  registryLoading.value = true;
  try {
    const response = await api.desktop.getRegistryVoices(
      force ? { refresh: true } : undefined,
    );
    registryVoices.value = response.voices ?? [];
    registryPacks.value = response.packs ?? [];
    registryFacets.value = response.facets ?? emptyFacets();
    registryUpdateCount.value = response.update_count ?? 0;
    registryInstalledCount.value = response.installed_count ?? 0;
    registryTotalCount.value =
      response.total_count ?? registryVoices.value.length;
    registryCompatible.value = response.compatible !== false;
    registryEngineCompat.value = response.engine_compat ?? "";
    registrySourceErrors.value = response.source_errors ?? [];
    registryUpdatedAt.value = response.updated_at ?? "";
    registryCanAutoRestart.value = response.can_auto_restart !== false;
  } catch (error) {
    if (!silent) {
      pushToast(`读取在线音色广场失败：${failureText(error)}`, "err");
    }
  } finally {
    registryLoading.value = false;
  }
}

function selectTab(tab: WorkshopTab): void {
  activeTab.value = tab;
  if (tab === "marketplace" && !registryVoices.value.length) {
    void loadRegistryVoices(false, true);
  }
}

async function checkRegistryUpdates(): Promise<void> {
  if (registryLoading.value) {
    return;
  }
  await loadRegistryVoices(true);
  if (!registrySourceErrors.value.length) {
    if (registryUpdateCount.value) {
      pushToast(
        `检查完成：发现 ${registryUpdateCount.value} 个可更新音色`,
        "info",
      );
    } else {
      pushToast("在线音色已是最新版本", "ok");
    }
  }
}

async function submitRegistryInstall(
  payload: RegistryInstallPayload,
  successText: string,
): Promise<boolean> {
  if (runningRegistryTask.value) {
    pushToast("已有在线音色任务正在进行，请稍候", "warn");
    return false;
  }
  if (!registryCompatible.value) {
    pushToast("在线音色库与当前引擎不兼容，已禁止安装", "err");
    return false;
  }
  try {
    const task = await api.desktop.installRegistryVoices(payload);
    registryInstallTask.value = task;
    pushToast(successText, "ok");
    await refreshTasks();
    if (isTerminal(task.status)) {
      await handleTerminalRegistryTask(task);
    }
    return true;
  } catch (error) {
    pushToast(`提交在线音色任务失败：${failureText(error)}`, "err");
    return false;
  }
}

async function installRegistryVoice(
  voice: RegistryVoiceItem,
  update = false,
): Promise<void> {
  const label = update ? "更新" : "安装";
  await submitRegistryInstall(
    { voiceIds: [voice.voice_id], autoRestart: true },
    `已提交音色「${voice.name || voice.voice_id}」${label}任务`,
  );
}

async function installRegistryPack(pill: RegistryPackPill): Promise<void> {
  await submitRegistryInstall(
    { packId: pill.packId, autoRestart: true },
    `已提交题材包「${pill.name}」整包安装任务`,
  );
}

async function updateAllRegistryVoices(): Promise<void> {
  if (!registryUpdateCount.value) {
    pushToast("当前没有可更新的音色", "info");
    return;
  }
  await submitRegistryInstall(
    { updatesOnly: true, autoRestart: true },
    `已提交 ${registryUpdateCount.value} 个音色的批量更新任务`,
  );
}

function openRegistrySyncAll(): void {
  if (runningRegistryTask.value) {
    pushToast("已有在线音色任务正在进行，请稍候", "warn");
    return;
  }
  confirmDialog.open = true;
  confirmDialog.kind = "syncAll";
  confirmDialog.title = "同步全部在线音色";
  confirmDialog.message =
    `将下载 / 更新 ${registrySyncCount.value} 个音色` +
    `（约 ${formatSize(registrySyncBytes.value)}），` +
    `预计耗时 ${registrySyncEtaText.value} 分钟。\n\n` +
    "下载完成后会自动重启引擎加载新声纹，期间合成任务可能短暂等待。确定继续吗？";
  confirmDialog.danger = false;
  confirmDialog.voice = null;
}

async function confirmRegistrySyncAll(): Promise<void> {
  await submitRegistryInstall(
    { syncAll: true, autoRestart: true },
    "已提交全量在线音色同步任务",
  );
  confirmDialog.open = false;
}

async function handleTerminalRegistryTask(task: DesktopTask): Promise<void> {
  if (handledRegistryTaskIds.has(task.task_id)) {
    return;
  }
  handledRegistryTaskIds.add(task.task_id);
  await Promise.all([
    loadVoices(true, true),
    loadRegistryVoices(false, true),
    loadDefaultVoices(true),
  ]);
  await refreshEngineStatus();
  if (task.status === "completed") {
    const result = task.result as {
      installed?: string[];
      updated?: string[];
      skipped?: string[];
      failed?: Array<{ voice_id?: string; error?: string }>;
      restart?: { restarted?: boolean; reason?: string } | null;
    } | null;
    const installed = result?.installed?.length ?? 0;
    const updated = result?.updated?.length ?? 0;
    const skipped = result?.skipped?.length ?? 0;
    const failed = result?.failed?.length ?? 0;
    const needsManualRestart =
      result?.restart?.restarted === false && installed + updated > 0;
    pushToast(
      `在线音色任务完成：新增 ${installed} · 更新 ${updated} · 跳过 ${skipped} · 失败 ${failed}` +
        (needsManualRestart ? "（外部引擎需手动重启生效）" : ""),
      failed ? "warn" : "ok",
    );
  } else if (task.status === "failed") {
    pushToast(`在线音色安装失败：${task.error || "未知错误"}`, "err");
  } else {
    pushToast("在线音色安装任务已取消", "warn");
  }
}

async function handleRegistryTasksSnapshot(
  tasks: DesktopTask[],
): Promise<void> {
  const trackedId = registryInstallTask.value?.task_id;
  const tracked = trackedId
    ? (tasks.find((task) => task.task_id === trackedId) ??
      registryInstallTask.value)
    : null;
  if (tracked) {
    registryInstallTask.value = tracked;
  }
  if (tracked && isTerminal(tracked.status)) {
    await handleTerminalRegistryTask(tracked);
  }
  const active =
    tasks.find(
      (task) => task.kind === "registry_install" && !isTerminal(task.status),
    ) ?? null;
  if (active) {
    registryInstallTask.value = active;
  }
}

function resetRegistryFilters(): void {
  registrySearch.value = "";
  registryGender.value = "all";
  registryAge.value = "all";
  registryGenre.value = "all";
  registryTimbre.value = "all";
  registryPersona.value = "all";
  registryStatus.value = "all";
}

function openArchivePresets(): void {
  if (archivingPresets.value) {
    return;
  }
  const count = archivablePresetCount.value;
  if (!count) {
    pushToast("没有可归档的旧版默认音色", "info");
    return;
  }
  confirmDialog.open = true;
  confirmDialog.kind = "archivePresets";
  confirmDialog.title = "一键归档旧版默认音色";
  confirmDialog.message =
    `将归档 ${count} 个旧版默认预设音色。归档后它们不再参与新书选角与默认列表展示，` +
    "但磁盘上的 .breeze 文件会完整保留，旧书回放与重算不受影响。\n\n确定继续吗？";
  confirmDialog.danger = false;
  confirmDialog.voice = null;
}

async function confirmArchivePresets(): Promise<void> {
  if (archivingPresets.value) {
    return;
  }
  archivingPresets.value = true;
  try {
    const result = await api.desktop.archiveVoicesBatch({
      archiveDefaultPresets: true,
      archived: true,
    });
    pushToast(
      `已归档 ${result.count} 个旧版默认音色（.breeze 文件已保留）`,
      "ok",
    );
    await Promise.all([
      loadVoices(true, true),
      loadDefaultVoices(true),
    ]);
  } catch (error) {
    pushToast(`归档旧版默认音色失败：${failureText(error)}`, "err");
  } finally {
    archivingPresets.value = false;
    confirmDialog.open = false;
  }
}

async function restoreVoice(voice: VoiceProfile): Promise<void> {
  if (restoringId.value) {
    return;
  }
  restoringId.value = voice.voice_id;
  try {
    const result = await api.desktop.archiveVoicesBatch({
      voiceIds: [voice.voice_id],
      archived: false,
    });
    pushToast(
      result.count
        ? `已恢复音色「${voice.name || voice.voice_id}」`
        : `音色「${voice.name || voice.voice_id}」无需恢复`,
      result.count ? "ok" : "info",
    );
    await Promise.all([
      loadVoices(true, true),
      loadDefaultVoices(true),
    ]);
  } catch (error) {
    pushToast(`恢复音色失败：${failureText(error)}`, "err");
  } finally {
    restoringId.value = "";
  }
}

// ---------------------------------------------------------------------------
// Static sample fast playback
// ---------------------------------------------------------------------------

function ensureSample(voiceId: string): SampleEntry {
  const existing = samples[voiceId];
  if (existing) {
    return existing;
  }
  const created: SampleEntry = {
    url: "",
    peaks: [],
    loading: false,
    duration: 0,
    progress: 0,
    playing: false,
    revision: 0,
  };
  samples[voiceId] = created;
  return samples[voiceId];
}

function sampleOwner(voiceId: string): string {
  return `voice-sample:${voiceId}`;
}

function sampleLoading(voiceId: string): boolean {
  return samples[voiceId]?.loading ?? false;
}

function samplePlaying(voiceId: string): boolean {
  return samples[voiceId]?.playing ?? false;
}

function samplePeaks(voiceId: string): number[] {
  return samples[voiceId]?.peaks ?? [];
}

function sampleProgress(voiceId: string): number {
  return samples[voiceId]?.progress ?? 0;
}

function sampleCallbacks(voiceId: string): audioHub.AudioPlayCallbacks {
  return {
    onPlay: () => {
      const state = samples[voiceId];
      if (state) {
        state.playing = true;
      }
    },
    onPause: () => {
      const state = samples[voiceId];
      if (state) {
        state.playing = false;
      }
    },
    onEnded: () => {
      const state = samples[voiceId];
      if (state) {
        state.playing = false;
        state.progress = 0;
      }
    },
    onTimeUpdate: (current: number, duration: number) => {
      const state = samples[voiceId];
      if (!state) {
        return;
      }
      state.duration = duration;
      state.progress = duration > 0 ? current / duration : 0;
    },
    onError: (reason: string) => {
      const state = samples[voiceId];
      if (state) {
        state.playing = false;
      }
      pushToast(`样音播放失败：${reason}`, "err");
    },
  };
}

async function toggleSample(voiceId: string, refresh = false): Promise<void> {
  if (!voiceId) {
    return;
  }
  const state = ensureSample(voiceId);
  const owner = sampleOwner(voiceId);
  if (!refresh && state.url) {
    if (state.playing) {
      audioHub.pauseOwner(owner);
      return;
    }
    void audioHub.playExclusive(owner, state.url, 1, sampleCallbacks(voiceId));
    return;
  }
  if (state.loading) {
    return;
  }
  state.loading = true;
  audioHub.pauseOwner(owner);
  try {
    const url = await api.desktop.fetchVoiceSampleBlobUrl(voiceId, refresh);
    if (disposed) {
      URL.revokeObjectURL(url);
      return;
    }
    if (state.url) {
      URL.revokeObjectURL(state.url);
    }
    state.url = url;
    state.revision += 1;
    state.duration = 0;
    state.progress = 0;
    state.peaks = await audioHub.extractWaveformPeaks(
      `voice-sample:${voiceId}:${state.revision}`,
      url,
      56,
    );
    if (disposed || !isViewActive) {
      return;
    }
    void audioHub.playExclusive(owner, url, 1, sampleCallbacks(voiceId));
  } catch (error) {
    pushToast(`读取样音失败：${failureText(error)}`, "err");
  } finally {
    state.loading = false;
  }
}

function refreshSample(voiceId: string): void {
  void toggleSample(voiceId, true);
}

function registrySampleKey(voiceId: string): string {
  return `registry:${voiceId}`;
}

function registrySampleLoading(voiceId: string): boolean {
  return sampleLoading(registrySampleKey(voiceId));
}

function registrySamplePlaying(voiceId: string): boolean {
  return samplePlaying(registrySampleKey(voiceId));
}

function registrySamplePeaks(voiceId: string): number[] {
  return samplePeaks(registrySampleKey(voiceId));
}

function registrySampleProgress(voiceId: string): number {
  return sampleProgress(registrySampleKey(voiceId));
}

async function toggleRegistrySample(voiceId: string): Promise<void> {
  if (!voiceId) {
    return;
  }
  const key = registrySampleKey(voiceId);
  const owner = sampleOwner(key);
  const state = ensureSample(key);
  if (!state.url) {
    if (state.loading) {
      return;
    }
    state.loading = true;
    audioHub.pauseOwner(owner);
    try {
      const url = api.desktop.registryVoiceSampleUrl(voiceId);
      state.url = url;
      state.revision += 1;
      state.duration = 0;
      state.progress = 0;
      state.peaks = await audioHub.extractWaveformPeaks(
        `${owner}:${state.revision}`,
        url,
        56,
      );
      if (disposed || !isViewActive) {
        return;
      }
      void audioHub.playExclusive(owner, url, 1, sampleCallbacks(key));
    } finally {
      state.loading = false;
    }
    return;
  }
  if (state.playing) {
    audioHub.pauseOwner(owner);
    return;
  }
  void audioHub.playExclusive(owner, state.url, 1, sampleCallbacks(key));
}

function seekRegistrySample(voiceId: string, ratio: number): void {
  const key = registrySampleKey(voiceId);
  const state = samples[key];
  if (!state?.url) {
    return;
  }
  const owner = sampleOwner(key);
  state.progress = ratio;
  if (state.playing) {
    audioHub.seekOwner(owner, ratio * (state.duration || 0));
    return;
  }
  void audioHub
    .playExclusive(owner, state.url, 1, sampleCallbacks(key))
    .then(() => {
      if (state.duration > 0) {
        audioHub.seekOwner(owner, ratio * state.duration);
      }
    });
}

function seekSample(voiceId: string, ratio: number): void {
  const state = samples[voiceId];
  if (!state?.url) {
    return;
  }
  const owner = sampleOwner(voiceId);
  state.progress = ratio;
  if (state.playing) {
    audioHub.seekOwner(owner, ratio * (state.duration || 0));
    return;
  }
  void audioHub
    .playExclusive(owner, state.url, 1, sampleCallbacks(voiceId))
    .then(() => {
      if (state.duration > 0) {
        audioHub.seekOwner(owner, ratio * state.duration);
      }
    });
}

function revokeSample(voiceId: string): void {
  const state = samples[voiceId];
  if (!state) {
    return;
  }
  audioHub.pauseOwner(sampleOwner(voiceId));
  if (state.url) {
    URL.revokeObjectURL(state.url);
  }
  state.url = "";
  state.peaks = [];
  state.progress = 0;
  state.playing = false;
  state.duration = 0;
}

// ---------------------------------------------------------------------------
// Favorites / online metadata editing / deletion
// ---------------------------------------------------------------------------

async function toggleFavorite(voice: VoiceProfile): Promise<void> {
  if (favoriteBusyId.value) {
    return;
  }
  favoriteBusyId.value = voice.voice_id;
  try {
    const result = await api.desktop.patchVoice(voice.voice_id, {
      favorite: !voice.favorite,
    });
    voice.favorite = Boolean(result.voice.favorite);
    await loadVoices(true, true);
  } catch (error) {
    pushToast(`更新收藏失败：${failureText(error)}`, "err");
  } finally {
    favoriteBusyId.value = "";
  }
}

function openEdit(voice: VoiceProfile): void {
  editDrawer.open = true;
  editDrawer.voiceId = voice.voice_id;
  editDrawer.name = voice.name || "";
  editDrawer.description = voice.description || "";
  editDrawer.gender = normalizeKey(voice.gender).toUpperCase() || "U";
  editDrawer.age = normalizeKey(voice.age) || "adult";
  editDrawer.language = normalizeKey(voice.language) || "zh";
  editDrawer.category = voiceCategory(voice);
  editDrawer.tags = voiceTags(voice).join(", ");
  editDrawer.timbreTags = facetValues(voice.timbre_tags).join(", ");
  editDrawer.personaTags = facetValues(voice.persona_tags).join(", ");
  editDrawer.genres = facetValues(voice.genres).join(", ");
  editDrawer.packName = voice.pack_name || "";
  editDrawer.baseCps =
    typeof voice.base_cps === "number" && Number.isFinite(voice.base_cps)
      ? voice.base_cps
      : null;
  editDrawer.isNarrator = Boolean(voice.is_narrator);
  editDrawer.cfgEnabled =
    voice.default_cfg !== null && voice.default_cfg !== undefined;
  editDrawer.cfgScale = clampCfg(Number(voice.default_cfg ?? 3));
  editDrawer.sampleText = voice.sample_text || "";
  editDrawer.busy = false;
}

function closeEdit(): void {
  if (editDrawer.busy) {
    return;
  }
  editDrawer.open = false;
}

function resampleEditVoice(): void {
  if (!editDrawer.voiceId) {
    return;
  }
  refreshSample(editDrawer.voiceId);
  pushToast("已重新采样刷新该音色样音", "ok");
}

async function saveEdit(): Promise<void> {
  if (editDrawer.busy) {
    return;
  }
  const name = editDrawer.name.trim();
  if (!name) {
    pushToast("请填写音色名称", "warn");
    return;
  }
  const payload: PatchVoiceRequest = {
    name,
    description: editDrawer.description.trim(),
    gender: editDrawer.gender,
    age: editDrawer.age,
    language: editDrawer.language,
    category: editDrawer.category,
    tags: splitTags(editDrawer.tags),
    timbre_tags: splitTags(editDrawer.timbreTags),
    persona_tags: splitTags(editDrawer.personaTags),
    genres: splitTags(editDrawer.genres),
    pack_name: editDrawer.packName.trim(),
    is_narrator: editDrawer.isNarrator,
    default_cfg: editDrawer.cfgEnabled
      ? clampCfg(editDrawer.cfgScale)
      : null,
    sample_text: editDrawer.sampleText.trim(),
  };
  editDrawer.busy = true;
  try {
    const result = await api.desktop.patchVoice(
      editDrawer.voiceId,
      payload,
    );
    editDrawer.open = false;
    pushToast(`音色「${result.voice.name}」已更新`, "ok");
    await Promise.all([
      loadVoices(true, true),
      loadDefaultVoices(true),
      loadFacets(),
    ]);
  } catch (error) {
    pushToast(`保存音色信息失败：${failureText(error)}`, "err");
  } finally {
    editDrawer.busy = false;
  }
}

function deleteCustomVoice(voice: VoiceProfile): void {
  if (deletingId.value || !canDeleteVoice(voice)) {
    return;
  }
  confirmDialog.open = true;
  confirmDialog.kind = "delete";
  confirmDialog.title = "删除自定义音色";
  confirmDialog.message = `确定删除音色「${voice.name || voice.voice_id}」吗？删除后需重启引擎生效。`;
  confirmDialog.danger = true;
  confirmDialog.voice = voice;
}

async function confirmDeleteCustomVoice(): Promise<void> {
  const voice = confirmDialog.voice;
  if (!voice || deletingId.value) {
    return;
  }
  deletingId.value = voice.voice_id;
  try {
    await api.desktop.deleteVoice(voice.voice_id);
    revokeSample(voice.voice_id);
    compareIds.value = compareIds.value.filter(
      (id) => id !== voice.voice_id,
    );
    removeAuditionResult(voice.voice_id);
    await Promise.all([loadVoices(true, true), loadDefaultVoices(true)]);
    await refreshEngineStatus();
    pushToast(
      `已删除音色「${voice.name || voice.voice_id}」，重启引擎后生效`,
      "ok",
    );
  } catch (error) {
    pushToast(`删除音色失败：${failureText(error)}`, "err");
  } finally {
    deletingId.value = "";
    confirmDialog.open = false;
    confirmDialog.voice = null;
  }
}

// ---------------------------------------------------------------------------
// Voice pack import (.zip)
// ---------------------------------------------------------------------------

function openImportPicker(): void {
  if (runningImportTask.value) {
    pushToast("已有音色包正在导入，请稍候", "warn");
    return;
  }
  importInput.value?.click();
}

function onImportFileChange(event: Event): void {
  const input = event.target as HTMLInputElement;
  const file = input.files?.[0] ?? null;
  input.value = "";
  if (!file) {
    return;
  }
  if (!file.name.toLocaleLowerCase().endsWith(".zip")) {
    pushToast("请选择 .zip 格式的音色包", "warn");
    return;
  }
  void submitImportVoicePack(file);
}

async function submitImportVoicePack(file: File): Promise<void> {
  try {
    const task = await api.desktop.importVoicePack({ file, force: false });
    importTask.value = task;
    pushToast(`已提交音色包「${file.name}」导入任务`, "ok");
    await refreshTasks();
    if (isTerminal(task.status)) {
      await handleTerminalImportTask(task);
    }
  } catch (error) {
    pushToast(`导入音色包失败：${failureText(error)}`, "err");
  }
}

async function handleTerminalImportTask(task: DesktopTask): Promise<void> {
  if (handledImportTaskIds.has(task.task_id)) {
    return;
  }
  handledImportTaskIds.add(task.task_id);
  await Promise.all([loadVoices(true, true), loadFacets()]);
  await refreshEngineStatus();
  if (task.status === "completed") {
    const result = task.result as {
      pack_name?: string;
      imported?: number;
      skipped?: number;
      failed?: number;
    } | null;
    const packLabel = result?.pack_name ? `「${result.pack_name}」` : "";
    pushToast(
      `音色包${packLabel}导入完成：新增 ${result?.imported ?? 0} 个 · 跳过 ${
        result?.skipped ?? 0
      } 个 · 失败 ${result?.failed ?? 0} 个，重启引擎生效`,
      "ok",
    );
  } else if (task.status === "failed") {
    pushToast(`音色包导入失败：${task.error || "未知错误"}`, "err");
  } else {
    pushToast("音色包导入任务已取消", "warn");
  }
}

async function handleImportTasksSnapshot(tasks: DesktopTask[]): Promise<void> {
  const trackedId = importTask.value?.task_id;
  const tracked = trackedId
    ? (tasks.find((task) => task.task_id === trackedId) ?? importTask.value)
    : null;
  if (tracked) {
    importTask.value = tracked;
  }
  if (tracked && isTerminal(tracked.status)) {
    await handleTerminalImportTask(tracked);
  }
  const active =
    tasks.find(
      (task) => task.kind === "import_voice_pack" && !isTerminal(task.status),
    ) ?? null;
  if (active) {
    importTask.value = active;
  }
}

// ---------------------------------------------------------------------------
// Standard preset matrix baking
// ---------------------------------------------------------------------------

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
    pushToast("36 个标准音色都已就绪", "info");
  }
}

/** Finish a tracked bake task once it reaches a terminal status. */
async function handleTerminalBakeTask(task: DesktopTask): Promise<void> {
  if (handledBakeTaskIds.has(task.task_id)) {
    return;
  }
  handledBakeTaskIds.add(task.task_id);
  await Promise.all([loadDefaultVoices(true), loadVoices(true, true)]);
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
    pushToast(`标准音色烘焙失败：${task.error || "未知错误"}`, "err");
  } else {
    pushToast("标准音色烘焙任务已取消", "warn");
  }
}

/** Track the current bake_voices task from the shared task snapshot. */
async function handleTasksSnapshot(tasks: DesktopTask[]): Promise<void> {
  const trackedId = bakeTask.value?.task_id;
  const tracked = trackedId
    ? (tasks.find((task) => task.task_id === trackedId) ?? bakeTask.value)
    : null;
  if (tracked && isTerminal(tracked.status)) {
    await handleTerminalBakeTask(tracked);
  }
  const active =
    tasks.find(
      (task) => task.kind === "bake_voices" && !isTerminal(task.status),
    ) ?? null;
  if (active) {
    bakeTask.value = active;
  } else if (tracked && !isTerminal(tracked.status)) {
    bakeTask.value = tracked;
  }
}

watch(
  () => appStore.tasks,
  (tasks) => {
    void handleTasksSnapshot(tasks);
    void handleImportTasksSnapshot(tasks);
    void handleRegistryTasksSnapshot(tasks);
  },
  { deep: true },
);

async function submitBake(
  payload: BakeDefaultVoicesRequest,
  successText: string,
): Promise<boolean> {
  if (submittingBake.value || runningBakeTask.value) {
    return false;
  }
  submittingBake.value = true;
  try {
    const task = await api.desktop.bakeDefaultVoices(payload);
    bakeTask.value = task;
    pushToast(successText, "ok");
    await refreshTasks();
    return true;
  } catch (error) {
    pushToast(`提交烘焙失败：${failureText(error)}`, "err");
    return false;
  } finally {
    submittingBake.value = false;
  }
}

async function bakeSelected(): Promise<void> {
  const voiceIds = Array.from(selectedPresetIds.value);
  if (!voiceIds.length) {
    pushToast("请先勾选未烘焙的标准音色", "warn");
    return;
  }
  const ok = await submitBake(
    { voiceIds },
    `已提交 ${voiceIds.length} 个标准音色烘焙任务`,
  );
  if (ok) {
    selectedPresetIds.value = new Set();
  }
}

function bakeAll(): void {
  if (submittingBake.value || runningBakeTask.value) {
    return;
  }
  confirmDialog.open = true;
  confirmDialog.kind = "bakeAll";
  confirmDialog.title = "全量重烘标准音色";
  confirmDialog.message =
    "全量重烘将重新生成全部 36 个标准音色，耗时较长，确定继续吗？";
  confirmDialog.danger = false;
  confirmDialog.voice = null;
}

async function confirmBakeAll(): Promise<void> {
  if (submittingBake.value) {
    return;
  }
  await submitBake(
    { force: true },
    "已提交全量标准音色烘焙任务",
  );
  confirmDialog.open = false;
}

async function onConfirmDialog(): Promise<void> {
  if (confirmDialog.kind === "delete") {
    await confirmDeleteCustomVoice();
  } else if (confirmDialog.kind === "bakeAll") {
    await confirmBakeAll();
  } else if (confirmDialog.kind === "archivePresets") {
    await confirmArchivePresets();
  } else if (confirmDialog.kind === "syncAll") {
    await confirmRegistrySyncAll();
  } else {
    confirmDialog.open = false;
  }
}

function openBakeEditor(preset: DefaultVoicePreset): void {
  if (!preset.ready) {
    return;
  }
  bakeEditor.open = true;
  bakeEditor.busy = false;
  bakeEditor.voiceId = preset.voiceId;
  bakeEditor.name = preset.name;
  bakeEditor.seed = preset.seed;
  bakeEditor.description = preset.description;
  bakeEditor.sampleText = preset.sampleText;
  bakeEditor.cfgScale = 3;
}

function closeBakeEditor(): void {
  if (bakeEditor.busy) {
    return;
  }
  bakeEditor.open = false;
}

useOverlayLayer(() => editDrawer.open, {
  kind: "modal",
  close: closeEdit,
});
useOverlayLayer(() => bakeEditor.open, {
  kind: "modal",
  close: closeBakeEditor,
});

function randomizeSeed(): void {
  bakeEditor.seed = Math.floor(Math.random() * 1_000_000);
}

async function submitBakeOverride(): Promise<void> {
  if (bakeEditor.busy) {
    return;
  }
  const seed = Number(bakeEditor.seed);
  if (!Number.isFinite(seed) || seed < 0) {
    pushToast("请填写有效的 seed", "warn");
    return;
  }
  const description = bakeEditor.description.trim();
  const sampleText = bakeEditor.sampleText.trim();
  if (!description) {
    pushToast("请填写音色描述", "warn");
    return;
  }
  if (!sampleText) {
    pushToast("请填写示例文本", "warn");
    return;
  }
  bakeEditor.busy = true;
  try {
    const task = await api.desktop.bakeDefaultVoices({
      voiceIds: [bakeEditor.voiceId],
      force: true,
      overrides: {
        [bakeEditor.voiceId]: {
          seed: Math.trunc(seed),
          description,
          sampleText,
          cfgScale: clampCfg(bakeEditor.cfgScale),
        },
      },
    });
    bakeTask.value = task;
    bakeEditor.open = false;
    pushToast(`已提交「${bakeEditor.name}」重烘任务`, "ok");
    await refreshTasks();
  } catch (error) {
    pushToast(`提交重烘失败：${failureText(error)}`, "err");
  } finally {
    bakeEditor.busy = false;
  }
}

// ---------------------------------------------------------------------------
// A/B comparison tray
// ---------------------------------------------------------------------------

function isCompared(voiceId: string): boolean {
  return compareIds.value.includes(voiceId);
}

function toggleCompare(voiceId: string): void {
  if (compareIds.value.includes(voiceId)) {
    removeCompare(voiceId);
    return;
  }
  if (compareIds.value.length >= 4) {
    pushToast("A/B 对比托盘最多放入 4 个音色", "warn");
    return;
  }
  compareIds.value = [...compareIds.value, voiceId];
  trayCollapsed.value = false;
}

function removeCompare(voiceId: string): void {
  compareIds.value = compareIds.value.filter((id) => id !== voiceId);
  removeAuditionResult(voiceId);
}

function clearCompare(): void {
  compareIds.value = [];
  clearAuditionAudio();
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

function hasEmotion(label: string): boolean {
  return auditionInstruction.value
    .split(/[，,、]/)
    .map((part) => part.trim())
    .filter(Boolean)
    .includes(label);
}

function toggleEmotion(label: string): void {
  const parts = auditionInstruction.value
    .split(/[，,、]/)
    .map((part) => part.trim())
    .filter(Boolean);
  const index = parts.indexOf(label);
  if (index >= 0) {
    parts.splice(index, 1);
  } else {
    parts.push(label);
  }
  auditionInstruction.value = parts.join("，");
}

function insertVocalTag(tag: string): void {
  const current = auditionText.value.trimEnd();
  auditionText.value = current ? `${current} ${tag}` : tag;
}

function voiceName(voiceId: string): string {
  const match =
    voices.value.find((voice) => voice.voice_id === voiceId) ??
    compareVoices.value.find((voice) => voice.voice_id === voiceId);
  return match?.name || voiceId;
}

function auditionOwner(voiceId: string): string {
  return `voice-audition:${voiceId}`;
}

function auditionCallbacks(
  voiceId: string,
): audioHub.AudioPlayCallbacks {
  const currentView = (): AuditionResultView | undefined =>
    auditionResults.value.find((item) => item.voiceId === voiceId);
  return {
    onPlay: () => {
      const view = currentView();
      if (view) {
        view.playing = true;
      }
    },
    onPause: () => {
      const view = currentView();
      if (view) {
        view.playing = false;
      }
    },
    onEnded: () => {
      const view = currentView();
      if (view) {
        view.playing = false;
        view.progress = 0;
      }
    },
    onTimeUpdate: (current: number, duration: number) => {
      const view = currentView();
      if (!view) {
        return;
      }
      const seconds = duration > 0 ? duration : view.durationMs / 1000;
      view.progress = seconds > 0 ? Math.min(1, current / seconds) : 0;
    },
    onError: (reason: string) => {
      const view = currentView();
      if (view) {
        view.playing = false;
      }
      pushToast(`对比试听播放失败：${reason}`, "err");
    },
  };
}

function toggleAudition(view: AuditionResultView): void {
  const owner = auditionOwner(view.voiceId);
  if (view.playing) {
    audioHub.pauseOwner(owner);
    return;
  }
  void audioHub.playExclusive(
    owner,
    view.url,
    1,
    auditionCallbacks(view.voiceId),
  );
}

function seekAudition(view: AuditionResultView, ratio: number): void {
  const seconds = view.durationMs > 0 ? view.durationMs / 1000 : 0;
  view.progress = ratio;
  audioHub.seekOwner(auditionOwner(view.voiceId), ratio * seconds);
}

function removeAuditionResult(voiceId: string): void {
  const index = auditionResults.value.findIndex(
    (item) => item.voiceId === voiceId,
  );
  if (index < 0) {
    return;
  }
  const [item] = auditionResults.value.splice(index, 1);
  if (item) {
    audioHub.pauseOwner(auditionOwner(item.voiceId));
    URL.revokeObjectURL(item.url);
  }
}

function clearAuditionAudio(): void {
  for (const item of auditionResults.value) {
    audioHub.pauseOwner(auditionOwner(item.voiceId));
    URL.revokeObjectURL(item.url);
  }
  auditionResults.value = [];
}

async function runAudition(): Promise<void> {
  const voiceIds = compareIds.value.slice(0, 4);
  if (!voiceIds.length) {
    pushToast("请先把音色加入 A/B 对比托盘", "warn");
    return;
  }
  const text = auditionText.value.trim();
  if (!text) {
    pushToast("请填写对比台词", "warn");
    return;
  }
  if (auditionBusy.value) {
    return;
  }
  auditionBusy.value = true;
  clearAuditionAudio();
  try {
    const response = await api.desktop.auditionBatch({
      voiceIds,
      text,
      instruction: auditionInstruction.value.trim(),
      cfgScale: clampCfg(auditionCfg.value),
    });
    if (disposed) {
      return;
    }
    const views: AuditionResultView[] = [];
    try {
      for (const item of response.items ?? []) {
        views.push({
          voiceId: item.voiceId,
          name: voiceName(item.voiceId),
          durationMs: item.durationMs,
          url: base64ToBlobUrl(
            item.audioBase64,
            item.mimeType || "audio/ogg",
          ),
          peaks: [],
          progress: 0,
          playing: false,
        });
      }
    } catch (error) {
      for (const view of views) {
        URL.revokeObjectURL(view.url);
      }
      throw error;
    }
    auditionResults.value = views;
    void Promise.all(
      auditionResults.value.map(async (view) => {
        view.peaks = await audioHub.extractWaveformPeaks(
          `voice-audition:${view.voiceId}:${view.durationMs}`,
          view.url,
          48,
        );
      }),
    );
    pushToast(`已完成 ${views.length} 个音色的横向对比试听`, "ok");
  } catch (error) {
    pushToast(`对比试听失败：${failureText(error)}`, "err");
  } finally {
    auditionBusy.value = false;
  }
}

async function handleSubPanelSaved(): Promise<void> {
  await Promise.all([loadVoices(true, true), loadDefaultVoices(true)]);
  await refreshEngineStatus();
}

onMounted(() => {
  void (async () => {
    await Promise.all([
      loadDefaultVoices(),
      loadVoices(),
      refreshTasks(),
      loadRegistryVoices(false, true),
    ]);
    const active = appStore.tasks.find(
      (task) => task.kind === "bake_voices" && !isTerminal(task.status),
    );
    if (active) {
      bakeTask.value = active;
    }
    const activeImport = appStore.tasks.find(
      (task) => task.kind === "import_voice_pack" && !isTerminal(task.status),
    );
    if (activeImport) {
      importTask.value = activeImport;
    }
    const activeRegistry = appStore.tasks.find(
      (task) => task.kind === "registry_install" && !isTerminal(task.status),
    );
    if (activeRegistry) {
      registryInstallTask.value = activeRegistry;
    }
  })();
});

onActivated(() => {
  isViewActive = true;
  if (!activatedOnce) {
    activatedOnce = true;
    return;
  }
  void loadVoices(true, false);
  void loadDefaultVoices(true);
  void loadRegistryVoices(false, true);
});

onDeactivated(() => {
  isViewActive = false;
  for (const voiceId of Object.keys(samples)) {
    audioHub.pauseOwner(sampleOwner(voiceId));
  }
  for (const item of auditionResults.value) {
    audioHub.pauseOwner(auditionOwner(item.voiceId));
  }
});

onBeforeUnmount(() => {
  disposed = true;
  for (const voiceId of Object.keys(samples)) {
    revokeSample(voiceId);
  }
  clearAuditionAudio();
});
</script>

<template>
  <section class="relative flex h-full min-h-0 flex-col bg-ink-bg text-ink-text">
    <header class="shrink-0 border-b border-ink-line bg-ink-surface px-4 py-3">
      <div class="flex flex-wrap items-center gap-3">
        <div class="flex min-w-0 items-center gap-2.5">
          <span
            class="flex h-9 w-9 shrink-0 items-center justify-center rounded-xl bg-[var(--studio-accent-soft)] text-[var(--studio-accent)]"
          >
            <Waves :size="18" :stroke-width="1.75" aria-hidden="true" />
          </span>
          <div class="min-w-0">
            <h1 class="truncate text-sm font-semibold tracking-tight">
              音色库
            </h1>
            <p
              class="font-mono-num mt-0.5 truncate text-[11px] text-ink-secondary"
            >
              音色 {{ voices.length }} · 收藏 {{ favoriteCount }} · 预设就绪
              {{ readyCount }}/{{ defaultVoices.length }}
            </p>
          </div>
        </div>

        <nav
          class="ml-auto flex flex-wrap items-center gap-1 rounded-full border border-ink-line bg-ink-surface-subtle p-1"
          aria-label="音色库分区"
        >
          <button
            v-for="tab in TABS"
            :key="tab.key"
            type="button"
            class="inline-flex items-center gap-1.5 rounded-full px-3 py-1.5 text-[11.5px] transition-colors"
            :class="
              activeTab === tab.key
                ? 'bg-ink-surface font-medium text-ink-text shadow-studio-sm'
                : 'text-ink-secondary hover:text-ink-text'
            "
            :aria-pressed="activeTab === tab.key"
            @click="selectTab(tab.key)"
          >
            <component
              :is="tab.icon"
              :size="14"
              :stroke-width="1.75"
              aria-hidden="true"
            />
            <span>{{ tab.label }}</span>
            <span
              v-if="tab.key === 'marketplace' && registryUpdateCount > 0"
              class="font-mono-num rounded-full bg-ink-err px-1.5 py-0.5 text-[9.5px] leading-none text-white"
              :title="`${registryUpdateCount} 个音色可更新`"
            >
              {{ registryUpdateCount }}
            </span>
          </button>
        </nav>

        <button
          type="button"
          class="ink-btn px-2.5 py-1.5 text-xs"
          :disabled="Boolean(runningImportTask)"
          @click="openImportPicker"
        >
          <Upload :size="14" :stroke-width="1.75" aria-hidden="true" />
          导入音色包（.zip）
        </button>
        <input
          ref="importInput"
          type="file"
          accept=".zip"
          class="hidden"
          aria-hidden="true"
          tabindex="-1"
          @change="onImportFileChange"
        />
      </div>
    </header>

    <div
      v-if="runningImportTask"
      class="shrink-0 border-b border-ink-line bg-ink-surface px-4 py-2"
    >
      <div class="flex flex-wrap items-center gap-2">
        <Upload
          :size="13"
          :stroke-width="1.75"
          class="text-[var(--studio-accent)]"
          aria-hidden="true"
        />
        <span class="text-[11px] text-ink-secondary">
          {{ runningImportTask.message || "正在导入音色包…" }}
        </span>
        <span class="font-mono-num ml-auto text-[11px] text-ink-secondary">
          {{ runningImportTask.current }} / {{ runningImportTask.total }} ·
          {{ importPercent }}%
        </span>
      </div>
      <div
        class="mt-1.5 h-1 overflow-hidden rounded-full bg-ink-line"
        role="progressbar"
        :aria-valuenow="importPercent"
        aria-valuemin="0"
        aria-valuemax="100"
      >
        <div
          class="h-full rounded-full bg-[var(--studio-accent)] transition-[width] duration-300"
          :style="{ width: `${importPercent}%` }"
        ></div>
      </div>
    </div>

    <div
      class="min-h-0 flex-1 overflow-y-auto px-4 py-4"
      :class="scrollPaddingClass"
    >
      <!-- All voices -->
      <section v-if="activeTab === 'all'" class="flex flex-col gap-3">
        <div class="ink-card p-4">
          <div class="flex flex-wrap items-center gap-2">
            <div class="relative min-w-[240px] flex-1">
              <Search
                class="pointer-events-none absolute left-3 top-1/2 -translate-y-1/2 text-ink-tertiary"
                :size="15"
                :stroke-width="1.75"
                aria-hidden="true"
              />
              <input
                v-model="search"
                type="search"
                class="ink-input pl-9"
                placeholder="搜索名称、描述、标签或音色 ID"
                aria-label="搜索音色"
              />
            </div>
            <button
              v-if="activeFilterCount"
              type="button"
              class="ink-btn px-2.5 py-1.5 text-xs"
              @click="resetFilters"
            >
              <X :size="14" :stroke-width="1.75" aria-hidden="true" />
              重置筛选
            </button>
            <button
              type="button"
              class="ink-btn px-2.5 py-1.5 text-xs"
              :disabled="voicesLoading"
              @click="loadVoices(false, true)"
            >
              <RefreshCw
                :size="14"
                :stroke-width="1.75"
                :class="{ 'animate-spin': voicesLoading }"
                aria-hidden="true"
              />
              刷新
            </button>
            <span
              class="inline-flex items-center gap-1.5 rounded-full border border-ink-line px-2.5 py-1.5 text-[11px] text-ink-secondary"
            >
              <InkSwitch
                v-model="includeArchived"
                aria-label="显示已归档音色"
              />
              显示已归档
            </span>
            <button
              type="button"
              class="ink-btn px-2.5 py-1.5 text-xs"
              :disabled="archivingPresets || !archivablePresetCount"
              :title="`将归档 ${archivablePresetCount} 个旧版默认预设音色（.breeze 文件保留）`"
              @click="openArchivePresets"
            >
              <Archive
                :size="14"
                :stroke-width="1.75"
                aria-hidden="true"
              />
              一键归档旧版默认音色
            </button>
          </div>

          <div class="mt-3 grid grid-cols-2 gap-2 sm:grid-cols-4">
            <StudioSelect
              v-model="genderFilter"
              :options="GENDER_OPTIONS"
              aria-label="按性别筛选"
            />
            <StudioSelect
              v-model="ageFilter"
              :options="AGE_OPTIONS"
              aria-label="按年龄筛选"
            />
            <StudioSelect
              v-model="languageFilter"
              :options="LANGUAGE_OPTIONS"
              aria-label="按语种筛选"
            />
            <StudioSelect
              v-model="categoryFilter"
              :options="CATEGORY_OPTIONS"
              aria-label="按分类筛选"
            />
          </div>

          <div
            v-if="hasFacetOptions"
            class="mt-3 border-t border-ink-line pt-3"
          >
            <div class="flex flex-wrap items-center gap-2">
              <span class="text-[11px] text-ink-tertiary">分面筛选</span>
              <span
                v-if="facetFilterCount"
                class="font-mono-num rounded-full border border-[var(--studio-accent)]/30 bg-[var(--studio-accent-soft)] px-1.5 py-0.5 text-[10px] leading-none text-[var(--studio-accent)]"
              >
                已选 {{ facetFilterCount }}
              </span>
              <button
                v-if="facetFilterCount"
                type="button"
                class="ink-btn ml-auto px-2 py-1 text-[11px]"
                @click="clearFacetFilters"
              >
                <X :size="12" :stroke-width="1.75" aria-hidden="true" />
                清空筛选
              </button>
            </div>
            <div
              v-for="group in FACET_GROUPS"
              v-show="facetOptions(group.key).length"
              :key="group.key"
              class="mt-2 flex flex-wrap items-center gap-1.5"
            >
              <span class="w-16 shrink-0 text-[10px] text-ink-tertiary">
                {{ group.label }}
              </span>
              <button
                v-for="item in facetOptions(group.key)"
                :key="`${group.key}-${item.value}`"
                type="button"
                class="rounded-full border px-2.5 py-1 text-[11px] transition-colors"
                :class="
                  isFacetActive(group.key, item.value)
                    ? 'border-[var(--studio-accent)] bg-[var(--studio-accent-soft)] text-[var(--studio-accent)]'
                    : 'border-ink-line text-ink-secondary hover:text-ink-text'
                "
                :aria-pressed="isFacetActive(group.key, item.value)"
                @click="toggleFacet(group.key, item.value)"
              >
                {{ facetValueLabel(group.key, item.value) }}
                <span class="font-mono-num ml-1 text-[10px] opacity-60">
                  {{ item.count }}
                </span>
              </button>
            </div>
          </div>

          <div class="mt-3 flex flex-wrap items-center gap-1.5">
            <button
              type="button"
              class="rounded-full border px-3 py-1 text-[11px] transition-colors"
              :class="
                narratorOnly
                  ? 'border-[var(--studio-accent)] bg-[var(--studio-accent-soft)] text-[var(--studio-accent)]'
                  : 'border-ink-line text-ink-secondary hover:text-ink-text'
              "
              :aria-pressed="narratorOnly"
              @click="narratorOnly = !narratorOnly"
            >
              仅旁白
            </button>
            <button
              type="button"
              class="rounded-full border px-3 py-1 text-[11px] transition-colors"
              :class="
                favoriteOnly
                  ? 'border-[var(--studio-accent)] bg-[var(--studio-accent-soft)] text-[var(--studio-accent)]'
                  : 'border-ink-line text-ink-secondary hover:text-ink-text'
              "
              :aria-pressed="favoriteOnly"
              @click="favoriteOnly = !favoriteOnly"
            >
              <span class="inline-flex items-center gap-1">
                <Star
                  :size="12"
                  :stroke-width="1.75"
                  :fill="favoriteOnly ? 'currentColor' : 'none'"
                  aria-hidden="true"
                />
                仅收藏
              </span>
            </button>
            <span class="ml-auto text-[11px] text-ink-secondary">
              显示 {{ filteredVoices.length }} / {{ voices.length }}
            </span>
          </div>
        </div>

        <p
          v-if="voicesLoading"
          class="ink-card flex items-center justify-center gap-2 py-16 text-sm text-ink-secondary"
        >
          <LoaderCircle
            class="animate-spin"
            :size="16"
            :stroke-width="1.75"
            aria-hidden="true"
          />
          正在读取音色库…
        </p>
        <div
          v-else-if="!filteredVoices.length"
          class="ink-card flex flex-col items-center justify-center gap-2 py-16 text-center"
        >
          <Waves
            :size="26"
            :stroke-width="1.75"
            class="text-ink-tertiary"
            aria-hidden="true"
          />
          <p class="text-sm text-ink-secondary">
            {{ voices.length ? "没有符合筛选条件的音色" : "音色库暂无音色" }}
          </p>
          <p class="text-[11px] text-ink-tertiary">
            可在「音色设计」或「声纹克隆」中创建新的音色资产。
          </p>
        </div>
        <div
          v-else
          class="grid grid-cols-1 gap-3 md:grid-cols-2 xl:grid-cols-3 2xl:grid-cols-4"
        >
          <article
            v-for="voice in filteredVoices"
            :key="voice.voice_id"
            class="ink-card flex flex-col gap-2.5 p-4"
          >
            <div class="flex items-start gap-2">
              <div class="min-w-0 flex-1">
                <h3 class="truncate text-sm font-semibold">
                  {{ voice.name || voice.voice_id }}
                </h3>
                <p
                  class="font-mono-num mt-0.5 truncate text-[10px] text-ink-tertiary"
                  :title="voice.voice_id"
                >
                  {{ voice.voice_id }}
                </p>
              </div>
              <div class="flex shrink-0 items-center gap-0.5">
                <button
                  type="button"
                  class="flex h-7 w-7 items-center justify-center rounded-lg transition-colors hover:bg-ink-chip disabled:opacity-40"
                  :class="
                    voice.favorite
                      ? 'text-[var(--studio-accent)]'
                      : 'text-ink-tertiary'
                  "
                  :disabled="favoriteBusyId === voice.voice_id"
                  :title="voice.favorite ? '取消收藏' : '收藏音色'"
                  :aria-label="voice.favorite ? '取消收藏' : '收藏音色'"
                  @click="toggleFavorite(voice)"
                >
                  <Star
                    :size="15"
                    :stroke-width="1.75"
                    :fill="voice.favorite ? 'currentColor' : 'none'"
                    aria-hidden="true"
                  />
                </button>
                <button
                  type="button"
                  class="flex h-7 w-7 items-center justify-center rounded-lg text-ink-tertiary transition-colors hover:bg-ink-chip hover:text-ink-text"
                  title="在线编辑音色信息"
                  aria-label="在线编辑音色信息"
                  @click="openEdit(voice)"
                >
                  <Pencil :size="14" :stroke-width="1.75" aria-hidden="true" />
                </button>
                <button
                  v-if="canDeleteVoice(voice)"
                  type="button"
                  class="flex h-7 w-7 items-center justify-center rounded-lg text-ink-tertiary transition-colors hover:bg-ink-chip hover:text-ink-err disabled:opacity-40"
                  :disabled="deletingId === voice.voice_id"
                  title="删除自定义音色"
                  aria-label="删除自定义音色"
                  @click="deleteCustomVoice(voice)"
                >
                  <Trash2
                    :size="14"
                    :stroke-width="1.75"
                    aria-hidden="true"
                  />
                </button>
              </div>
            </div>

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
                class="rounded-full border border-ink-line bg-ink-chip px-1.5 py-0.5 text-[10px] leading-none text-ink-secondary"
              >
                {{ languageLabel(voice.language) }}
              </span>
              <span
                class="rounded-full border border-ink-line bg-ink-chip px-1.5 py-0.5 text-[10px] leading-none text-ink-secondary"
              >
                {{ categoryLabel(voiceCategory(voice)) }}
              </span>
              <span
                class="rounded-full border border-[var(--studio-accent)]/30 bg-[var(--studio-accent-soft)] px-1.5 py-0.5 text-[10px] leading-none text-[var(--studio-accent)]"
              >
                {{ sourceLabel(voice) }}
              </span>
              <span
                v-if="voice.archived"
                class="rounded-full border border-ink-line bg-ink-chip px-1.5 py-0.5 text-[10px] leading-none text-ink-tertiary"
              >
                已归档
              </span>
            </div>

            <p
              v-if="voice.description"
              class="line-clamp-2 text-xs leading-relaxed text-ink-secondary"
              :title="voice.description"
            >
              {{ voice.description }}
            </p>

            <div
              v-if="voiceTags(voice).length"
              class="flex flex-wrap gap-1"
            >
              <span
                v-for="tag in voiceTags(voice)"
                :key="tag"
                class="rounded-md border border-ink-line px-1.5 py-0.5 text-[10px] leading-none text-ink-tertiary"
              >
                {{ tag }}
              </span>
            </div>

            <div
              v-if="voiceDimensionTags(voice).length"
              class="flex flex-wrap gap-1"
            >
              <span
                v-for="tag in voiceDimensionTags(voice)"
                :key="`${tag.label}-${tag.value}`"
                class="rounded-md border border-[var(--studio-accent)]/25 bg-[var(--studio-accent-soft)] px-1.5 py-0.5 text-[10px] leading-none text-[var(--studio-accent)]"
              >
                {{ tag.label }}·{{ tag.value }}
              </span>
            </div>

            <div class="rounded-[10px] border border-ink-line bg-ink-bg p-2">
              <div class="flex items-center gap-2">
                <button
                  type="button"
                  class="flex h-8 w-8 shrink-0 items-center justify-center rounded-full border border-ink-line bg-ink-surface text-ink-text transition-colors hover:bg-ink-chip disabled:opacity-40"
                  :disabled="sampleLoading(voice.voice_id)"
                  :title="
                    samplePlaying(voice.voice_id) ? '暂停样音' : '播放样音'
                  "
                  :aria-label="
                    samplePlaying(voice.voice_id) ? '暂停样音' : '播放样音'
                  "
                  @click="toggleSample(voice.voice_id)"
                >
                  <LoaderCircle
                    v-if="sampleLoading(voice.voice_id)"
                    class="animate-spin"
                    :size="14"
                    :stroke-width="1.75"
                    aria-hidden="true"
                  />
                  <Pause
                    v-else-if="samplePlaying(voice.voice_id)"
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

                <div class="min-w-0 flex-1">
                  <WaveformCanvas
                    v-if="samplePeaks(voice.voice_id).length"
                    :peaks="samplePeaks(voice.voice_id)"
                    :progress="sampleProgress(voice.voice_id)"
                    :height="26"
                    @seek="seekSample(voice.voice_id, $event)"
                  />
                  <div
                    v-else
                    class="flex h-[26px] items-center text-[10px] text-ink-tertiary"
                  >
                    点击播放获取样音
                  </div>
                </div>

                <button
                  type="button"
                  class="flex h-7 w-7 shrink-0 items-center justify-center rounded-lg text-ink-tertiary transition-colors hover:bg-ink-chip hover:text-ink-text disabled:opacity-40"
                  :disabled="sampleLoading(voice.voice_id)"
                  title="刷新样音"
                  aria-label="刷新样音"
                  @click="refreshSample(voice.voice_id)"
                >
                  <RefreshCw
                    :size="13"
                    :stroke-width="1.75"
                    aria-hidden="true"
                  />
                </button>
              </div>
            </div>

            <div class="mt-auto flex flex-wrap items-center gap-1.5 pt-0.5">
              <span
                class="font-mono-num rounded-full border border-ink-line px-2 py-0.5 text-[10px] text-ink-tertiary"
              >
                {{
                  voice.default_cfg !== null &&
                  voice.default_cfg !== undefined
                    ? `cfg ${voice.default_cfg}`
                    : "cfg 默认"
                }}
              </span>
              <span
                v-if="baseCpsText(voice.base_cps)"
                class="font-mono-num rounded-full border border-ink-line px-2 py-0.5 text-[10px] text-ink-tertiary"
                title="基础语速（只读）"
              >
                {{ baseCpsText(voice.base_cps) }}
              </span>
              <button
                v-if="voice.archived"
                type="button"
                class="ink-btn px-2.5 py-1 text-[11px]"
                :disabled="Boolean(restoringId)"
                :title="`恢复音色「${voice.name || voice.voice_id}」`"
                @click="restoreVoice(voice)"
              >
                <LoaderCircle
                  v-if="restoringId === voice.voice_id"
                  class="animate-spin"
                  :size="13"
                  :stroke-width="1.75"
                  aria-hidden="true"
                />
                <ArchiveRestore
                  v-else
                  :size="13"
                  :stroke-width="1.75"
                  aria-hidden="true"
                />
                {{ restoringId === voice.voice_id ? "恢复中…" : "恢复" }}
              </button>
              <button
                type="button"
                class="ink-btn ml-auto px-2.5 py-1 text-[11px]"
                :class="
                  isCompared(voice.voice_id)
                    ? 'border-[var(--studio-accent)] text-[var(--studio-accent)]'
                    : ''
                "
                :aria-pressed="isCompared(voice.voice_id)"
                @click="toggleCompare(voice.voice_id)"
              >
                <Check
                  v-if="isCompared(voice.voice_id)"
                  :size="13"
                  :stroke-width="1.75"
                  aria-hidden="true"
                />
                <Plus
                  v-else
                  :size="13"
                  :stroke-width="1.75"
                  aria-hidden="true"
                />
                {{ isCompared(voice.voice_id) ? "已加入对比" : "加入对比" }}
              </button>
            </div>
          </article>
        </div>
      </section>

      <!-- Online voice marketplace -->
      <section
        v-else-if="activeTab === 'marketplace'"
        class="flex flex-col gap-3"
      >
        <div
          v-if="registrySourceErrors.length || !registryCompatible"
          class="ink-card border-ink-err p-3"
        >
          <div class="flex items-start gap-2">
            <TriangleAlert
              :size="16"
              :stroke-width="1.75"
              class="mt-0.5 shrink-0 text-ink-err"
              aria-hidden="true"
            />
            <div
              class="min-w-0 text-[11px] leading-relaxed text-ink-secondary"
            >
              <p v-if="!registryCompatible" class="font-medium text-ink-err">
                当前在线音色库与引擎不兼容（{{
                  registryEngineCompat || "未知版本"
                }}），已禁止静默安装。
              </p>
              <p
                v-for="item in registrySourceErrors"
                :key="item.url"
                class="break-all"
              >
                音色源拉取失败：{{ item.url }} · {{ item.error }}
              </p>
            </div>
          </div>
        </div>

        <div class="ink-card p-4">
          <div class="flex flex-wrap items-center gap-2">
            <span
              class="flex h-8 w-8 items-center justify-center rounded-lg bg-[var(--studio-accent-soft)] text-[var(--studio-accent)]"
            >
              <Globe :size="16" :stroke-width="1.75" aria-hidden="true" />
            </span>
            <div class="min-w-0">
              <h2 class="text-sm font-semibold">在线音色广场</h2>
              <p
                class="font-mono-num mt-0.5 text-[11px] text-ink-secondary"
              >
                共 {{ registryTotalCount }} · 已装
                {{ registryInstalledCount }} · 待更新
                {{ registryUpdateCount }}
                <span v-if="registryUpdatedAt">
                  · {{ registryUpdatedAt }}
                </span>
              </p>
            </div>
            <div class="ml-auto flex flex-wrap items-center gap-1.5">
              <button
                type="button"
                class="ink-btn px-2.5 py-1.5 text-xs"
                :disabled="registryLoading"
                @click="checkRegistryUpdates"
              >
                <RefreshCw
                  :size="14"
                  :stroke-width="1.75"
                  :class="{ 'animate-spin': registryLoading }"
                  aria-hidden="true"
                />
                检查更新
                <span
                  v-if="registryUpdateCount > 0"
                  class="font-mono-num rounded-full bg-ink-err px-1.5 py-0.5 text-[9.5px] leading-none text-white"
                >
                  {{ registryUpdateCount }}
                </span>
              </button>
              <button
                type="button"
                class="ink-btn px-2.5 py-1.5 text-xs"
                :class="
                  registryUpdateCount
                    ? 'border-[var(--studio-accent)] text-[var(--studio-accent)]'
                    : ''
                "
                :disabled="
                  !registryUpdateCount ||
                  registryLoading ||
                  Boolean(runningRegistryTask)
                "
                @click="updateAllRegistryVoices"
              >
                <CloudDownload
                  :size="14"
                  :stroke-width="1.75"
                  aria-hidden="true"
                />
                一键更新全部
              </button>
              <button
                type="button"
                class="ink-btn px-2.5 py-1.5 text-xs"
                :disabled="
                  registryLoading ||
                  Boolean(runningRegistryTask) ||
                  !registrySyncCount
                "
                @click="openRegistrySyncAll"
              >
                <Package
                  :size="14"
                  :stroke-width="1.75"
                  aria-hidden="true"
                />
                同步全部（200+）
              </button>
            </div>
          </div>

          <div
            v-if="registryPackPills.length"
            class="mt-3 flex flex-wrap items-center gap-1.5 border-t border-ink-line pt-3"
          >
            <span class="text-[10px] text-ink-tertiary">题材包</span>
            <button
              v-for="pack in registryPackPills"
              :key="pack.packId"
              type="button"
              class="rounded-full border px-2.5 py-1 text-[11px] transition-colors disabled:opacity-50"
              :class="
                pack.total > 0 && pack.installed >= pack.total
                  ? 'border-ink-line text-ink-tertiary'
                  : 'border-[var(--studio-accent)]/40 bg-[var(--studio-accent-soft)] text-[var(--studio-accent)] hover:border-[var(--studio-accent)]'
              "
              :disabled="
                Boolean(runningRegistryTask) ||
                !registryCompatible ||
                (pack.total > 0 && pack.installed >= pack.total)
              "
              :title="pack.description"
              @click="installRegistryPack(pack)"
            >
              {{ pack.name }}
              <span class="font-mono-num ml-1 text-[10px] opacity-70">
                {{ pack.installed }} / {{ pack.total }}
              </span>
            </button>
          </div>

          <div
            v-if="runningRegistryTask"
            class="mt-3 rounded-[10px] border border-ink-line bg-ink-subtle px-3 py-2"
          >
            <div class="flex flex-wrap items-center justify-between gap-2">
              <span class="text-[11px] text-ink-secondary">
                {{ runningRegistryTask.message || "正在安装在线音色…" }}
              </span>
              <span class="font-mono-num text-[11px] text-ink-secondary">
                {{ runningRegistryTask.current }} /
                {{ runningRegistryTask.total }} · {{ registryInstallPercent }}%
              </span>
            </div>
            <div
              class="mt-1.5 h-1 overflow-hidden rounded-full bg-ink-line"
              role="progressbar"
              :aria-valuenow="registryInstallPercent"
              aria-valuemin="0"
              aria-valuemax="100"
            >
              <div
                class="h-full rounded-full bg-[var(--studio-accent)] transition-[width] duration-300"
                :style="{ width: `${registryInstallPercent}%` }"
              ></div>
            </div>
          </div>
        </div>

        <div class="ink-card p-4">
          <div class="flex flex-wrap items-center gap-2">
            <div class="relative min-w-[240px] flex-1">
              <Search
                class="pointer-events-none absolute left-3 top-1/2 -translate-y-1/2 text-ink-tertiary"
                :size="15"
                :stroke-width="1.75"
                aria-hidden="true"
              />
              <input
                v-model="registrySearch"
                type="search"
                class="ink-input pl-9"
                placeholder="搜索在线音色名称、描述、标签或音色 ID"
                aria-label="搜索在线音色"
              />
            </div>
            <button
              v-if="activeRegistryFilterCount"
              type="button"
              class="ink-btn px-2.5 py-1.5 text-xs"
              @click="resetRegistryFilters"
            >
              <X :size="14" :stroke-width="1.75" aria-hidden="true" />
              重置筛选
            </button>
            <button
              type="button"
              class="ink-btn px-2.5 py-1.5 text-xs"
              :disabled="registryLoading"
              @click="loadRegistryVoices(false)"
            >
              <RefreshCw
                :size="14"
                :stroke-width="1.75"
                :class="{ 'animate-spin': registryLoading }"
                aria-hidden="true"
              />
              刷新
            </button>
          </div>

          <div class="mt-3 grid grid-cols-2 gap-2 lg:grid-cols-3 xl:grid-cols-6">
            <StudioSelect
              v-model="registryGender"
              :options="GENDER_OPTIONS"
              aria-label="按性别筛选在线音色"
            />
            <StudioSelect
              v-model="registryAge"
              :options="AGE_OPTIONS"
              aria-label="按年龄筛选在线音色"
            />
            <StudioSelect
              v-model="registryGenre"
              :options="registryGenreOptions"
              aria-label="按题材筛选在线音色"
            />
            <StudioSelect
              v-model="registryTimbre"
              :options="registryTimbreOptions"
              aria-label="按声学质感筛选在线音色"
            />
            <StudioSelect
              v-model="registryPersona"
              :options="registryPersonaOptions"
              aria-label="按人设气质筛选在线音色"
            />
            <StudioSelect
              v-model="registryStatus"
              :options="REGISTRY_STATUS_OPTIONS"
              aria-label="按安装状态筛选在线音色"
            />
          </div>

          <div class="mt-3 flex flex-wrap items-center gap-2">
            <span class="text-[11px] text-ink-secondary">
              显示 {{ filteredRegistryVoices.length }} /
              {{ registryVoices.length }}
            </span>
            <span
              v-if="!registryCanAutoRestart"
              class="text-[10px] text-ink-tertiary"
            >
              当前为外部引擎模式，安装完成后需手动重启引擎
            </span>
          </div>
        </div>

        <p
          v-if="registryLoading"
          class="ink-card flex items-center justify-center gap-2 py-16 text-sm text-ink-secondary"
        >
          <LoaderCircle
            class="animate-spin"
            :size="16"
            :stroke-width="1.75"
            aria-hidden="true"
          />
          正在读取在线音色广场…
        </p>
        <div
          v-else-if="!filteredRegistryVoices.length"
          class="ink-card flex flex-col items-center justify-center gap-2 py-16 text-center"
        >
          <Globe
            :size="26"
            :stroke-width="1.75"
            class="text-ink-tertiary"
            aria-hidden="true"
          />
          <p class="text-sm text-ink-secondary">
            {{
              registryVoices.length
                ? "没有符合筛选条件的在线音色"
                : "在线音色广场暂无音色"
            }}
          </p>
          <p class="text-[11px] text-ink-tertiary">
            请先在设置页配置在线音色源 registry.json 地址。
          </p>
        </div>
        <div
          v-else
          class="grid grid-cols-1 gap-3 md:grid-cols-2 xl:grid-cols-3 2xl:grid-cols-4"
        >
          <article
            v-for="voice in filteredRegistryVoices"
            :key="voice.voice_id"
            class="ink-card flex flex-col gap-2.5 p-4"
          >
            <div class="flex items-start gap-2">
              <div class="min-w-0 flex-1">
                <h3 class="truncate text-sm font-semibold">
                  {{ voice.name || voice.voice_id }}
                </h3>
                <p
                  class="font-mono-num mt-0.5 truncate text-[10px] text-ink-tertiary"
                  :title="voice.voice_id"
                >
                  {{ voice.voice_id }}
                </p>
              </div>
              <span
                class="shrink-0 rounded-full border px-1.5 py-0.5 text-[10px] leading-none"
                :class="
                  isRegistryCustomConflict(voice)
                    ? 'border-ink-line bg-ink-chip text-ink-tertiary'
                    : registryStatusOf(voice) === 'update_available'
                      ? 'border-[var(--studio-accent)] bg-[var(--studio-accent-soft)] text-[var(--studio-accent)]'
                      : registryStatusOf(voice) === 'installed'
                        ? 'border-ink-line bg-ink-chip text-ink-ok'
                        : 'border-ink-line bg-ink-chip text-ink-secondary'
                "
              >
                {{ registryStatusLabel(voice) }}
              </span>
            </div>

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
                class="rounded-full border border-ink-line bg-ink-chip px-1.5 py-0.5 text-[10px] leading-none text-ink-secondary"
              >
                {{ languageLabel(voice.language) }}
              </span>
              <span
                class="rounded-full border border-ink-line bg-ink-chip px-1.5 py-0.5 text-[10px] leading-none text-ink-secondary"
              >
                {{
                  categoryLabel(
                    voice.category ||
                      (voice.is_narrator ? "narrator" : "character"),
                  )
                }}
              </span>
              <span
                class="rounded-full border border-[var(--studio-accent)]/30 bg-[var(--studio-accent-soft)] px-1.5 py-0.5 text-[10px] leading-none text-[var(--studio-accent)]"
              >
                在线广场
              </span>
              <span
                v-if="voice.origin_type"
                class="rounded-full border border-ink-line px-1.5 py-0.5 text-[10px] leading-none text-ink-tertiary"
              >
                {{ originTypeLabel(voice.origin_type) }}
              </span>
            </div>

            <p
              v-if="voice.description"
              class="line-clamp-2 text-xs leading-relaxed text-ink-secondary"
              :title="voice.description"
            >
              {{ voice.description }}
            </p>

            <div
              v-if="voiceDimensionTags(voice).length"
              class="flex flex-wrap gap-1"
            >
              <span
                v-for="tag in voiceDimensionTags(voice)"
                :key="`${tag.label}-${tag.value}`"
                class="rounded-md border border-[var(--studio-accent)]/25 bg-[var(--studio-accent-soft)] px-1.5 py-0.5 text-[10px] leading-none text-[var(--studio-accent)]"
              >
                {{ tag.label }}·{{ tag.value }}
              </span>
            </div>

            <div class="rounded-[10px] border border-ink-line bg-ink-bg p-2">
              <div class="flex items-center gap-2">
                <button
                  type="button"
                  class="flex h-8 w-8 shrink-0 items-center justify-center rounded-full border border-ink-line bg-ink-surface text-ink-text transition-colors hover:bg-ink-chip disabled:opacity-40"
                  :disabled="registrySampleLoading(voice.voice_id)"
                  :title="
                    registrySamplePlaying(voice.voice_id)
                      ? '暂停在线样音'
                      : '零下载在线试听'
                  "
                  :aria-label="
                    registrySamplePlaying(voice.voice_id)
                      ? '暂停在线样音'
                      : '零下载在线试听'
                  "
                  @click="toggleRegistrySample(voice.voice_id)"
                >
                  <LoaderCircle
                    v-if="registrySampleLoading(voice.voice_id)"
                    class="animate-spin"
                    :size="14"
                    :stroke-width="1.75"
                    aria-hidden="true"
                  />
                  <Pause
                    v-else-if="registrySamplePlaying(voice.voice_id)"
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

                <div class="min-w-0 flex-1">
                  <WaveformCanvas
                    v-if="registrySamplePeaks(voice.voice_id).length"
                    :peaks="registrySamplePeaks(voice.voice_id)"
                    :progress="registrySampleProgress(voice.voice_id)"
                    :height="26"
                    @seek="seekRegistrySample(voice.voice_id, $event)"
                  />
                  <div
                    v-else
                    class="flex h-[26px] items-center text-[10px] text-ink-tertiary"
                  >
                    在线样音预览 · 零下载
                  </div>
                </div>
              </div>
            </div>

            <div class="mt-auto flex flex-wrap items-center gap-1.5 pt-0.5">
              <span
                class="font-mono-num truncate rounded-full border border-ink-line px-2 py-0.5 text-[10px] text-ink-tertiary"
                :title="registryVoicePacks(voice).map((id) => packLabel(id)).join('、')"
              >
                {{ packLabel(voice.pack_name) || "精选音色" }}
              </span>
              <span
                v-if="voice.registry_version || voice.version"
                class="font-mono-num rounded-full border border-ink-line px-2 py-0.5 text-[10px] text-ink-tertiary"
              >
                v{{ voice.registry_version || voice.version }}
              </span>
              <button
                v-if="isRegistryCustomConflict(voice)"
                type="button"
                class="ink-btn ml-auto px-2.5 py-1 text-[11px] opacity-60"
                disabled
                title="本地自定义音色与远程同名，已保护不被覆盖"
              >
                <Check
                  :size="13"
                  :stroke-width="1.75"
                  aria-hidden="true"
                />
                自定义冲突（已保护）
              </button>
              <button
                v-else-if="registryStatusOf(voice) === 'installed'"
                type="button"
                class="ink-btn ml-auto px-2.5 py-1 text-[11px] text-ink-ok"
                disabled
              >
                <Check
                  :size="13"
                  :stroke-width="1.75"
                  aria-hidden="true"
                />
                已安装
              </button>
              <button
                v-else-if="registryStatusOf(voice) === 'update_available'"
                type="button"
                class="ink-btn ml-auto border-[var(--studio-accent)] px-2.5 py-1 text-[11px] text-[var(--studio-accent)]"
                :disabled="
                  Boolean(runningRegistryTask) ||
                  !registryCompatible ||
                  voice.compatible === false
                "
                @click="installRegistryVoice(voice, true)"
              >
                <RefreshCw
                  :size="13"
                  :stroke-width="1.75"
                  aria-hidden="true"
                />
                更新
              </button>
              <button
                v-else
                type="button"
                class="ink-btn ink-btn-solid ml-auto px-2.5 py-1 text-[11px]"
                :disabled="
                  Boolean(runningRegistryTask) ||
                  !registryCompatible ||
                  voice.compatible === false
                "
                @click="installRegistryVoice(voice)"
              >
                <Download
                  :size="13"
                  :stroke-width="1.75"
                  aria-hidden="true"
                />
                安装
              </button>
            </div>
          </article>
        </div>
      </section>

      <!-- Standard preset matrix -->
      <section
        v-else-if="activeTab === 'defaults'"
        class="flex flex-col gap-3"
      >
        <div class="ink-card p-4">
          <div class="flex flex-wrap items-center gap-2">
            <div class="flex items-center gap-2">
              <span
                class="flex h-8 w-8 items-center justify-center rounded-lg bg-[var(--studio-accent-soft)] text-[var(--studio-accent)]"
              >
                <Layers :size="16" :stroke-width="1.75" aria-hidden="true" />
              </span>
              <div>
                <h2 class="text-sm font-semibold">36 标准预设矩阵</h2>
                <p
                  class="font-mono-num mt-0.5 text-[11px] text-ink-secondary"
                >
                  就绪 {{ readyCount }} · 未烘焙 {{ missingCount }} · 已选
                  {{ selectedCount }}
                </p>
              </div>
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
                class="ink-btn px-2.5 py-1 text-xs"
                :disabled="
                  !selectedCount ||
                  submittingBake ||
                  Boolean(runningBakeTask)
                "
                @click="bakeSelected"
              >
                <FlaskConical
                  :size="13"
                  :stroke-width="1.75"
                  aria-hidden="true"
                />
                批量烘焙 ({{ selectedCount }})
              </button>
              <button
                type="button"
                class="ink-btn px-2.5 py-1 text-xs"
                :disabled="submittingBake || Boolean(runningBakeTask)"
                @click="bakeAll"
              >
                <RefreshCw
                  :size="13"
                  :stroke-width="1.75"
                  aria-hidden="true"
                />
                全量烘焙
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
            class="mt-3 rounded-[10px] border border-ink-line bg-ink-subtle px-3 py-2"
          >
            <div class="flex flex-wrap items-center justify-between gap-2">
              <span class="text-[11px] text-ink-secondary">
                {{ runningBakeTask.message || "正在烘焙标准音色…" }}
              </span>
              <span
                class="font-mono-num text-[11px] text-ink-secondary"
              >
                {{ runningBakeTask.current }} / {{ runningBakeTask.total }} ·
                {{ bakePercent }}%
              </span>
            </div>
            <div
              class="mt-1.5 h-1 overflow-hidden rounded-full bg-ink-line"
              role="progressbar"
              :aria-valuenow="bakePercent"
              aria-valuemin="0"
              aria-valuemax="100"
            >
              <div
                class="h-full rounded-full bg-[var(--studio-accent)] transition-[width] duration-300"
                :style="{ width: `${bakePercent}%` }"
              ></div>
            </div>
          </div>
        </div>

        <p
          v-if="presetsLoading"
          class="ink-card flex items-center justify-center gap-2 py-16 text-sm text-ink-secondary"
        >
          <LoaderCircle
            class="animate-spin"
            :size="16"
            :stroke-width="1.75"
            aria-hidden="true"
          />
          正在读取标准音色…
        </p>

        <div v-else class="flex flex-col gap-4">
          <section
            v-for="group in presetsByGroup"
            :key="group.key"
            v-show="group.voices.length"
          >
            <div class="mb-2 flex flex-wrap items-baseline gap-2">
              <h3 class="text-xs font-semibold">{{ group.title }}</h3>
              <span
                class="font-mono-num text-[10px] text-ink-secondary"
              >
                {{ group.voices.length }}
              </span>
              <span class="text-[10px] text-ink-tertiary">
                {{ group.hint }}
              </span>
            </div>

            <div
              class="grid grid-cols-1 gap-2.5 sm:grid-cols-2 xl:grid-cols-3 2xl:grid-cols-4"
            >
              <article
                v-for="preset in group.voices"
                :key="preset.voiceId"
                class="ink-card flex flex-col gap-2 p-3.5"
                :class="{ 'opacity-80': !preset.ready }"
                :title="preset.description"
              >
                <div class="flex items-start gap-2">
                  <input
                    type="checkbox"
                    class="mt-0.5 h-3.5 w-3.5 shrink-0 accent-[var(--studio-accent)]"
                    :checked="selectedPresetIds.has(preset.voiceId)"
                    :disabled="preset.ready"
                    :aria-label="`选择 ${preset.name}`"
                    @change="togglePreset(preset)"
                  />
                  <div class="min-w-0 flex-1">
                    <h4 class="truncate text-[13px] font-medium">
                      {{ preset.name }}
                    </h4>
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
                      :class="preset.ready ? 'bg-ink-ok' : 'bg-ink-line'"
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
                    {{ genderLabel(preset.gender) }}
                  </span>
                  <span
                    class="rounded-full border border-ink-line bg-ink-chip px-1.5 py-0.5 text-[10px] leading-none text-ink-secondary"
                  >
                    {{ ageLabel(preset.age) }}
                  </span>
                  <span
                    v-for="tag in preset.tags.slice(0, 3)"
                    :key="tag"
                    class="rounded-full border border-ink-line px-1.5 py-0.5 text-[10px] leading-none text-ink-tertiary"
                  >
                    {{ tag }}
                  </span>
                </div>

                <p class="line-clamp-2 text-[11px] leading-relaxed text-ink-secondary">
                  {{ preset.description }}
                </p>

                <div class="mt-auto flex flex-wrap items-center gap-1.5 pt-0.5">
                  <button
                    type="button"
                    class="ink-btn px-2 py-0.5 text-[11px]"
                    :disabled="sampleLoading(presetSampleId(preset))"
                    @click="toggleSample(presetSampleId(preset))"
                  >
                    <LoaderCircle
                      v-if="sampleLoading(presetSampleId(preset))"
                      class="animate-spin"
                      :size="12"
                      :stroke-width="1.75"
                      aria-hidden="true"
                    />
                    <Pause
                      v-else-if="samplePlaying(presetSampleId(preset))"
                      :size="12"
                      :stroke-width="1.75"
                      aria-hidden="true"
                    />
                    <Play
                      v-else
                      :size="12"
                      :stroke-width="1.75"
                      aria-hidden="true"
                    />
                    {{
                      samplePlaying(presetSampleId(preset))
                        ? "暂停"
                        : "试听"
                    }}
                  </button>
                  <button
                    v-if="preset.ready"
                    type="button"
                    class="ink-btn px-2 py-0.5 text-[11px]"
                    :disabled="Boolean(runningBakeTask) || submittingBake"
                    @click="openBakeEditor(preset)"
                  >
                    <Shuffle
                      :size="12"
                      :stroke-width="1.75"
                      aria-hidden="true"
                    />
                    换 Seed 重烘
                  </button>
                  <span
                    class="font-mono-num ml-auto text-[10px] text-ink-tertiary"
                  >
                    seed {{ preset.seed }}
                  </span>
                </div>
              </article>
            </div>
          </section>
        </div>
      </section>

      <!-- Voice design / cloning kept alive across sub-tab switches -->
      <KeepAlive v-else>
        <component
          :is="activeTab === 'design' ? VoiceDesignPanel : VoiceClonePanel"
          @saved="handleSubPanelSaved"
        />
      </KeepAlive>
    </div>

    <!-- Floating A/B comparison tray -->
    <div
      v-if="compareIds.length"
      class="pointer-events-none absolute inset-x-0 bottom-0 z-30 px-3 pb-3"
    >
      <div
        class="pointer-events-auto mx-auto w-full max-w-[1180px] overflow-hidden rounded-[16px] border border-ink-line bg-ink-surface shadow-studio-md"
      >
        <div
          class="flex flex-wrap items-center gap-2 border-b border-ink-line px-3 py-2"
        >
          <GitCompareArrows
            :size="15"
            :stroke-width="1.75"
            class="text-[var(--studio-accent)]"
            aria-hidden="true"
          />
          <span class="text-xs font-semibold">A/B 试音对比托盘</span>
          <span
            class="font-mono-num rounded-full border border-ink-line bg-ink-chip px-1.5 py-0.5 text-[10px] text-ink-secondary"
          >
            {{ compareIds.length }} / 4
          </span>
          <div class="ml-auto flex items-center gap-1">
            <button
              type="button"
              class="flex h-7 items-center gap-1 rounded-lg px-2 text-[11px] text-ink-secondary transition-colors hover:bg-ink-chip hover:text-ink-text"
              @click="clearCompare"
            >
              <X :size="12" :stroke-width="1.75" aria-hidden="true" />
              清空
            </button>
            <button
              type="button"
              class="flex h-7 w-7 items-center justify-center rounded-lg text-ink-secondary transition-colors hover:bg-ink-chip hover:text-ink-text"
              :title="trayCollapsed ? '展开对比托盘' : '收起对比托盘'"
              :aria-label="trayCollapsed ? '展开对比托盘' : '收起对比托盘'"
              @click="trayCollapsed = !trayCollapsed"
            >
              <ChevronUp
                v-if="trayCollapsed"
                :size="15"
                :stroke-width="1.75"
                aria-hidden="true"
              />
              <ChevronDown
                v-else
                :size="15"
                :stroke-width="1.75"
                aria-hidden="true"
              />
            </button>
          </div>
        </div>

        <div class="flex flex-wrap items-center gap-1.5 px-3 py-2">
          <span
            v-for="voice in compareVoices"
            :key="voice.voice_id"
            class="inline-flex items-center gap-1 rounded-full border border-ink-line bg-ink-chip py-1 pl-2.5 pr-1 text-[11px] text-ink-text"
          >
            {{ voice.name || voice.voice_id }}
            <button
              type="button"
              class="flex h-4 w-4 items-center justify-center rounded-full text-ink-tertiary transition-colors hover:bg-ink-line hover:text-ink-text"
              :aria-label="`将 ${voice.name || voice.voice_id} 移出对比`"
              @click="removeCompare(voice.voice_id)"
            >
              <X :size="11" :stroke-width="1.75" aria-hidden="true" />
            </button>
          </span>
          <span
            v-if="!compareVoices.length"
            class="text-[11px] text-ink-tertiary"
          >
            已选音色已不在当前列表中
          </span>
          <span class="text-[10px] text-ink-tertiary">
            最多 4 个，建议 2–4 个
          </span>
        </div>

        <div
          v-if="!trayCollapsed"
          class="max-h-[48vh] overflow-y-auto border-t border-ink-line p-3"
        >
          <div class="grid grid-cols-1 gap-3 lg:grid-cols-2">
            <div class="flex flex-col gap-2">
              <label class="block">
                <span class="mb-1 block text-[11px] text-ink-secondary">
                  对比台词
                </span>
                <textarea
                  v-model="auditionText"
                  rows="3"
                  class="ink-input resize-y text-xs"
                  placeholder="输入用于横向试听的台词"
                ></textarea>
              </label>
              <div class="flex flex-wrap items-center gap-1.5">
                <span class="text-[10px] text-ink-tertiary">情绪预设</span>
                <button
                  v-for="emotion in EMOTIONS"
                  :key="emotion"
                  type="button"
                  class="rounded-full border px-2.5 py-0.5 text-[11px] transition-colors"
                  :class="
                    hasEmotion(emotion)
                      ? 'border-[var(--studio-accent)] bg-[var(--studio-accent-soft)] text-[var(--studio-accent)]'
                      : 'border-ink-line text-ink-secondary hover:text-ink-text'
                  "
                  :aria-pressed="hasEmotion(emotion)"
                  @click="toggleEmotion(emotion)"
                >
                  {{ emotion }}
                </button>
              </div>
              <div class="flex flex-wrap items-center gap-1.5">
                <span class="text-[10px] text-ink-tertiary">气口标签</span>
                <button
                  v-for="tag in VOCAL_TAGS"
                  :key="tag"
                  type="button"
                  class="rounded-md border border-ink-line bg-ink-surface-subtle px-2 py-0.5 text-[10px] text-ink-secondary transition-colors hover:text-ink-text"
                  @click="insertVocalTag(tag)"
                >
                  {{ tag }}
                </button>
              </div>
            </div>

            <div class="flex flex-col gap-2">
              <label class="block">
                <span class="mb-1 block text-[11px] text-ink-secondary">
                  instruction
                </span>
                <input
                  v-model="auditionInstruction"
                  type="text"
                  class="ink-input text-xs"
                  placeholder="例如：平静自然，语速稍慢"
                />
              </label>
              <StudioSlider
                v-model="auditionCfg"
                :min="1"
                :max="4.5"
                :step="0.1"
                label="cfgScale"
                :marks="[
                  { value: 1, label: '1.0' },
                  { value: 3, label: '3.0' },
                  { value: 4.5, label: '4.5' },
                ]"
              />
              <button
                type="button"
                class="ink-btn ink-btn-solid px-3 py-1.5 text-xs"
                :disabled="!canRunAudition"
                @click="runAudition"
              >
                <LoaderCircle
                  v-if="auditionBusy"
                  class="animate-spin"
                  :size="14"
                  :stroke-width="1.75"
                  aria-hidden="true"
                />
                <GitCompareArrows
                  v-else
                  :size="14"
                  :stroke-width="1.75"
                  aria-hidden="true"
                />
                {{
                  auditionBusy
                    ? "正在合成对比音频…"
                    : "一键横向对比试听"
                }}
              </button>
              <p class="text-[10px] leading-relaxed text-ink-tertiary">
                对比结果仅在当前页面保留，重新对比或离开页面时会自动释放音频缓存。
              </p>
            </div>
          </div>

          <div
            v-if="auditionResults.length"
            class="mt-3 grid grid-cols-1 gap-2 sm:grid-cols-2 xl:grid-cols-4"
          >
            <article
              v-for="item in auditionResults"
              :key="item.voiceId"
              class="rounded-[12px] border border-ink-line bg-ink-bg p-2.5"
            >
              <div class="flex items-center gap-2">
                <div class="min-w-0 flex-1">
                  <p class="truncate text-xs font-medium">
                    {{ item.name }}
                  </p>
                  <p
                    class="font-mono-num text-[10px] text-ink-tertiary"
                  >
                    {{ item.durationMs }} ms
                  </p>
                </div>
                <button
                  type="button"
                  class="flex h-7 w-7 shrink-0 items-center justify-center rounded-full border border-ink-line bg-ink-surface text-ink-text transition-colors hover:bg-ink-chip"
                  :title="item.playing ? '暂停' : '播放'"
                  :aria-label="item.playing ? '暂停对比音色' : '播放对比音色'"
                  @click="toggleAudition(item)"
                >
                  <Pause
                    v-if="item.playing"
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
              </div>
              <div class="mt-2">
                <WaveformCanvas
                  v-if="item.peaks.length"
                  :peaks="item.peaks"
                  :progress="item.progress"
                  :height="30"
                  @seek="seekAudition(item, $event)"
                />
                <div
                  v-else
                  class="flex h-[30px] items-center text-[10px] text-ink-tertiary"
                >
                  正在解析波形…
                </div>
              </div>
            </article>
          </div>
          <p
            v-else
            class="mt-3 rounded-[10px] border border-dashed border-ink-line px-3 py-4 text-center text-[11px] text-ink-tertiary"
          >
            选择 2–4 个音色并填写台词，点击「一键横向对比试听」即可并列查看波形与时长。
          </p>
        </div>
      </div>
    </div>

    <!-- Metadata editing drawer -->
    <Teleport to="body">
      <div
        v-if="editDrawer.open"
        class="fixed inset-0 z-50 flex justify-end bg-black/30"
        @click.self="closeEdit"
      >
        <aside
          class="relative flex h-full flex-col border-l border-ink-line bg-ink-surface shadow-studio-md select-text"
          :style="{ width: `${editDrawerPane.size.value}px`, maxWidth: '100vw' }"
          role="dialog"
          aria-modal="true"
          aria-label="编辑音色信息"
        >
          <ResizeHandle
            axis="x"
            :dragging="editDrawerPane.dragging.value"
            class="absolute inset-y-0 left-0 z-20"
            aria-label="调整音色编辑抽屉宽度，双击恢复默认"
            @pointerdown="editDrawerPane.onPointerDown"
            @keydown="editDrawerPane.onKeyDown"
            @dblclick="editDrawerPane.resetSize"
          />
          <div
            class="flex shrink-0 items-center gap-2 border-b border-ink-line px-4 py-3"
          >
            <Pencil
              :size="16"
              :stroke-width="1.75"
              class="text-[var(--studio-accent)]"
              aria-hidden="true"
            />
            <div class="min-w-0 flex-1">
              <h2 class="text-sm font-semibold">编辑音色信息</h2>
              <p
                class="font-mono-num truncate text-[10px] text-ink-tertiary"
              >
                {{ editDrawer.voiceId }}
              </p>
            </div>
            <button
              type="button"
              class="flex h-7 w-7 items-center justify-center rounded-lg text-ink-tertiary transition-colors hover:bg-ink-chip hover:text-ink-text"
              aria-label="关闭编辑面板"
              @click="closeEdit"
            >
              <X :size="16" :stroke-width="1.75" aria-hidden="true" />
            </button>
          </div>

          <div class="min-h-0 flex-1 overflow-y-auto p-4">
            <div class="flex flex-col gap-3">
              <label class="block">
                <span class="mb-1 block text-[11px] text-ink-secondary">
                  名称
                </span>
                <input v-model="editDrawer.name" type="text" class="ink-input" />
              </label>

              <label class="block">
                <span class="mb-1 block text-[11px] text-ink-secondary">
                  描述
                </span>
                <textarea
                  v-model="editDrawer.description"
                  rows="3"
                  class="ink-input resize-y"
                ></textarea>
              </label>

              <div class="grid grid-cols-2 gap-3">
                <div>
                  <span class="mb-1 block text-[11px] text-ink-secondary">
                    性别
                  </span>
                  <StudioSelect
                    v-model="editDrawer.gender"
                    :options="FORM_GENDER_OPTIONS"
                  />
                </div>
                <div>
                  <span class="mb-1 block text-[11px] text-ink-secondary">
                    年龄
                  </span>
                  <StudioSelect
                    v-model="editDrawer.age"
                    :options="FORM_AGE_OPTIONS"
                  />
                </div>
              </div>

              <div class="grid grid-cols-2 gap-3">
                <div>
                  <span class="mb-1 block text-[11px] text-ink-secondary">
                    语种
                  </span>
                  <StudioSelect
                    v-model="editDrawer.language"
                    :options="FORM_LANGUAGE_OPTIONS"
                  />
                </div>
                <div>
                  <span class="mb-1 block text-[11px] text-ink-secondary">
                    分类
                  </span>
                  <StudioSelect
                    v-model="editDrawer.category"
                    :options="FORM_CATEGORY_OPTIONS"
                  />
                </div>
              </div>

              <label class="block">
                <span class="mb-1 block text-[11px] text-ink-secondary">
                  标签（逗号分隔）
                </span>
                <input
                  v-model="editDrawer.tags"
                  type="text"
                  class="ink-input"
                  placeholder="例如：沉稳, 低沉, 说书"
                />
              </label>

              <div class="grid grid-cols-1 gap-3">
                <label class="block">
                  <span class="mb-1 block text-[11px] text-ink-secondary">
                    题材分类（逗号/顿号分隔）
                  </span>
                  <input
                    v-model="editDrawer.genres"
                    type="text"
                    class="ink-input"
                    placeholder="例如：都市, 悬疑, 古风"
                  />
                </label>
                <label class="block">
                  <span class="mb-1 block text-[11px] text-ink-secondary">
                    声学质感（逗号/顿号分隔）
                  </span>
                  <input
                    v-model="editDrawer.timbreTags"
                    type="text"
                    class="ink-input"
                    placeholder="例如：磁性, 沙哑, 清亮"
                  />
                </label>
                <label class="block">
                  <span class="mb-1 block text-[11px] text-ink-secondary">
                    人设气质（逗号/顿号分隔）
                  </span>
                  <input
                    v-model="editDrawer.personaTags"
                    type="text"
                    class="ink-input"
                    placeholder="例如：知性, 少年感, 冷峻"
                  />
                </label>
                <label class="block">
                  <span class="mb-1 block text-[11px] text-ink-secondary">
                    音色包来源
                  </span>
                  <input
                    v-model="editDrawer.packName"
                    type="text"
                    class="ink-input"
                    placeholder="例如：官方音色包 Vol.1"
                  />
                </label>
              </div>

              <div class="flex items-center gap-2">
                <InkSwitch
                  v-model="editDrawer.isNarrator"
                  aria-label="设为旁白音色"
                />
                <span class="text-xs text-ink-secondary">旁白音色</span>
              </div>

              <div class="rounded-[10px] border border-ink-line p-3">
                <div class="flex items-center gap-2">
                  <InkSwitch
                    v-model="editDrawer.cfgEnabled"
                    aria-label="启用默认 cfg"
                  />
                  <span class="text-xs text-ink-secondary">
                    自定义表现力（CFG）
                  </span>
                  <span class="ml-auto text-[10px] text-ink-tertiary">
                    {{ editDrawer.cfgEnabled ? "" : "沿用引擎默认" }}
                  </span>
                </div>
                <div v-if="editDrawer.cfgEnabled" class="mt-2">
                  <StudioSlider
                    v-model="editDrawer.cfgScale"
                    :min="1"
                    :max="4.5"
                    :step="0.1"
                    label="cfgScale"
                  />
                </div>
              </div>

              <div class="rounded-[10px] border border-ink-line p-3">
                <div class="flex items-center gap-2">
                  <span class="text-[11px] text-ink-secondary">
                    基准语速（只读）
                  </span>
                  <span
                    class="font-mono-num ml-auto text-[11px] text-ink-tertiary"
                  >
                    {{ baseCpsText(editDrawer.baseCps) || "未采样" }}
                  </span>
                </div>
                <button
                  type="button"
                  class="ink-btn mt-2 px-2.5 py-1 text-[11px]"
                  @click="resampleEditVoice"
                >
                  <RefreshCw
                    :size="12"
                    :stroke-width="1.75"
                    aria-hidden="true"
                  />
                  重新采样刷新
                </button>
              </div>

              <label class="block">
                <span class="mb-1 block text-[11px] text-ink-secondary">
                  示例文本
                </span>
                <textarea
                  v-model="editDrawer.sampleText"
                  rows="3"
                  class="ink-input resize-y"
                  placeholder="样音合成使用的台词"
                ></textarea>
              </label>
            </div>
          </div>

          <div
            class="flex shrink-0 items-center gap-2 border-t border-ink-line px-4 py-3"
          >
            <button
              type="button"
              class="ink-btn px-3 py-1.5 text-xs"
              :disabled="editDrawer.busy"
              @click="closeEdit"
            >
              取消
            </button>
            <button
              type="button"
              class="ink-btn ink-btn-solid ml-auto px-3 py-1.5 text-xs"
              :disabled="editDrawer.busy"
              @click="saveEdit"
            >
              <LoaderCircle
                v-if="editDrawer.busy"
                class="animate-spin"
                :size="14"
                :stroke-width="1.75"
                aria-hidden="true"
              />
              <Save
                v-else
                :size="14"
                :stroke-width="1.75"
                aria-hidden="true"
              />
              {{ editDrawer.busy ? "保存中…" : "保存修改" }}
            </button>
          </div>
        </aside>
      </div>
    </Teleport>

    <!-- Preset rebake modal -->
    <Teleport to="body">
      <div
        v-if="bakeEditor.open"
        class="fixed inset-0 z-50 flex items-center justify-center bg-black/30 p-4"
        @click.self="closeBakeEditor"
      >
        <div
          class="studio-modal-card flex max-h-[90vh] w-full max-w-lg flex-col overflow-hidden select-text"
          role="dialog"
          aria-modal="true"
          aria-label="换 Seed 重烘标准音色"
        >
          <div
            class="flex shrink-0 items-center gap-2 border-b border-ink-line px-4 py-3"
          >
            <Shuffle
              :size="16"
              :stroke-width="1.75"
              class="text-[var(--studio-accent)]"
              aria-hidden="true"
            />
            <div class="min-w-0 flex-1">
              <h2 class="text-sm font-semibold">换 Seed / 调描述重烘</h2>
              <p class="truncate text-[10px] text-ink-tertiary">
                {{ bakeEditor.name }} · {{ bakeEditor.voiceId }}
              </p>
            </div>
            <button
              type="button"
              class="flex h-7 w-7 items-center justify-center rounded-lg text-ink-tertiary transition-colors hover:bg-ink-chip hover:text-ink-text"
              aria-label="关闭重烘面板"
              @click="closeBakeEditor"
            >
              <X :size="16" :stroke-width="1.75" aria-hidden="true" />
            </button>
          </div>

          <div class="min-h-0 flex-1 overflow-y-auto p-4">
            <div class="flex flex-col gap-3">
              <div>
                <span class="mb-1 block text-[11px] text-ink-secondary">
                  seed
                </span>
                <div class="flex items-center gap-2">
                  <input
                    v-model.number="bakeEditor.seed"
                    type="number"
                    class="ink-input font-mono-num"
                  />
                  <button
                    type="button"
                    class="ink-btn shrink-0 px-2.5 py-1.5 text-xs"
                    @click="randomizeSeed"
                  >
                    <Shuffle
                      :size="14"
                      :stroke-width="1.75"
                      aria-hidden="true"
                    />
                    随机
                  </button>
                </div>
              </div>

              <label class="block">
                <span class="mb-1 block text-[11px] text-ink-secondary">
                  音色描述
                </span>
                <textarea
                  v-model="bakeEditor.description"
                  rows="3"
                  class="ink-input resize-y"
                ></textarea>
              </label>

              <label class="block">
                <span class="mb-1 block text-[11px] text-ink-secondary">
                  示例文本
                </span>
                <textarea
                  v-model="bakeEditor.sampleText"
                  rows="3"
                  class="ink-input resize-y"
                ></textarea>
              </label>

              <StudioSlider
                v-model="bakeEditor.cfgScale"
                :min="1"
                :max="4.5"
                :step="0.1"
                label="cfgScale"
                :marks="[
                  { value: 1, label: '1.0' },
                  { value: 3, label: '3.0' },
                  { value: 4.5, label: '4.5' },
                ]"
              />
            </div>
          </div>

          <div
            class="flex shrink-0 items-center gap-2 border-t border-ink-line px-4 py-3"
          >
            <button
              type="button"
              class="ink-btn px-3 py-1.5 text-xs"
              :disabled="bakeEditor.busy"
              @click="closeBakeEditor"
            >
              取消
            </button>
            <button
              type="button"
              class="ink-btn ink-btn-solid ml-auto px-3 py-1.5 text-xs"
              :disabled="bakeEditor.busy || Boolean(runningBakeTask)"
              @click="submitBakeOverride"
            >
              <LoaderCircle
                v-if="bakeEditor.busy"
                class="animate-spin"
                :size="14"
                :stroke-width="1.75"
                aria-hidden="true"
              />
              <FlaskConical
                v-else
                :size="14"
                :stroke-width="1.75"
                aria-hidden="true"
              />
              {{ bakeEditor.busy ? "提交中…" : "确认重烘" }}
            </button>
          </div>
        </div>
      </div>
    </Teleport>

    <ConfirmModal
      :open="confirmDialog.open"
      :title="confirmDialog.title"
      :message="confirmDialog.message"
      :danger="confirmDialog.danger"
      :busy="confirmBusy"
      :confirm-label="confirmLabel"
      @confirm="onConfirmDialog"
      @cancel="confirmDialog.open = false"
    />
  </section>
</template>
