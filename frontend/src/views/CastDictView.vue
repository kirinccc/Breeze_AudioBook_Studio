<script setup lang="ts">
import {
  computed,
  onActivated,
  onBeforeUnmount,
  onDeactivated,
  onMounted,
  ref,
  watch,
} from "vue";
import {
  Clapperboard,
  LoaderCircle,
  Square,
  Volume2,
  X,
} from "lucide-vue-next";

import {
  api,
  type BookCastPayload,
  type CastAuditResult,
  type CastEntry,
  type NarratorBinding,
} from "../api/client";
import ConfirmModal from "../components/ConfirmModal.vue";
import InkSwitch from "../components/InkSwitch.vue";
import SpeakerBadge from "../components/studio/SpeakerBadge.vue";
import StudioSelect from "../components/studio/StudioSelect.vue";
import VoicePicker from "../components/studio/VoicePicker.vue";
import { useOverlayLayer } from "../composables/useOverlayStack";
import {
  appStore,
  pushToast,
  refreshBooks,
  refreshTasks,
  refreshVoices,
  resolveVoiceDisplayName,
} from "../stores/appStore";
import { pauseOwner, playExclusive } from "../utils/audioHub";

interface PronunciationRow {
  term: string;
  replacement: string;
}

const AUDITION_OWNER = "cast-dict-audition";
const NARRATOR_NAME = "旁白";
const NARRATOR_AUDITION_KEY = "cast:旁白";
const NARRATOR_SAMPLE_TEXT =
  "夜色落下时，风从很远的地方赶来，把旧日的回音送进了窗内。";

const GENDER_LABELS: Record<string, string> = {
  M: "男",
  F: "女",
  U: "中性",
};

const CONFIDENCE_LABELS: Record<string, string> = {
  high: "高",
  medium: "中",
  low: "低",
};

const books = computed(() => appStore.books);
const voices = computed(() => appStore.voices);
const bookHash = ref(appStore.selectedBookHash);
const castPayload = ref<BookCastPayload | null>(null);
const pronunciation = ref<PronunciationRow[]>([]);
const narratorEntry = ref<NarratorBinding>({
  voice_id: "",
  voiceName: "",
  lockedByUser: false,
});
const newTerm = ref("");
const newReplacement = ref("");

const loadingBooks = ref(true);
const loadingCast = ref(false);
const saving = ref(false);
const auditing = ref(false);
const cleaning = ref(false);
const resetting = ref(false);
const resetConfirmOpen = ref(false);
const regenName = ref("");
const mergeFor = ref("");
const mergeAlias = ref("");
const mergeBusy = ref(false);

const auditResult = ref<CastAuditResult | null>(null);
const auditOpen = ref(false);

const cast = computed<CastEntry[]>(() => castPayload.value?.cast ?? []);
const dirtyBaseline = ref("");

function dirtySnapshot(): string {
  return JSON.stringify({
    cast: castPayload.value?.cast ?? [],
    pronunciation: pronunciation.value,
    narrator: narratorEntry.value,
  });
}

function resetDirtyBaseline(): void {
  dirtyBaseline.value = dirtySnapshot();
}

const hasUnsavedChanges = computed(() => {
  if (!castPayload.value) {
    return false;
  }
  return dirtySnapshot() !== dirtyBaseline.value;
});

const bookOptions = computed(() =>
  books.value.map((book) => ({
    value: book.bookHash,
    label: book.bookTitle || book.bookUrl,
  })),
);
const auditItems = computed(() => auditResult.value?.items ?? []);
const auditIssueCount = computed(() => {
  const result = auditResult.value;
  if (!result) {
    return 0;
  }
  return result.cleaned
    ? (result.changesCount ?? 0)
    : (result.issuesCount ?? result.changesCount ?? 0);
});

const auditionKey = ref("");
const auditionBusy = ref(false);
const auditionPlaying = ref(false);

const lineCache = new Map<string, string>();

let auditionUrl = "";
let auditionToken = 0;
let disposed = false;
let activatedOnce = false;

function failureText(error: unknown): string {
  if (error instanceof Error) {
    return error.message;
  }
  return String(error);
}

function genderLabel(gender: string): string {
  return GENDER_LABELS[String(gender ?? "").toUpperCase()] ?? "未知";
}

function confidenceLabel(confidence: string): string {
  const key = String(confidence ?? "").toLowerCase();
  return CONFIDENCE_LABELS[key] ?? "—";
}

function applyPayload(next: BookCastPayload): void {
  castPayload.value = next;
  pronunciation.value = Object.entries(next.pronunciationMap ?? {}).map(
    ([term, replacement]) => ({ term, replacement }),
  );
  narratorEntry.value = next.narrator
    ? {
        voice_id: next.narrator.voice_id ?? "",
        voiceName: next.narrator.voiceName ?? "",
        lockedByUser: Boolean(next.narrator.lockedByUser),
      }
    : { voice_id: "", voiceName: "", lockedByUser: false };
  appStore.selectedBookHash = next.bookHash || bookHash.value;
  resetDirtyBaseline();
}

async function loadVoices(force = false): Promise<void> {
  await refreshVoices(force);
}

async function loadCast(): Promise<void> {
  mergeFor.value = "";
  mergeAlias.value = "";
  if (!bookHash.value) {
    castPayload.value = null;
    pronunciation.value = [];
    return;
  }
  loadingCast.value = true;
  try {
    const next = await api.studio.getBookCast(bookHash.value);
    bookHash.value = next.bookHash || bookHash.value;
    applyPayload(next);
  } catch (error) {
    castPayload.value = null;
    pronunciation.value = [];
    pushToast(`读取卡司失败：${failureText(error)}`, "err");
  } finally {
    loadingCast.value = false;
  }
}

async function loadBooks(force = false): Promise<void> {
  loadingBooks.value = true;
  try {
    await refreshBooks(force);
  } finally {
    loadingBooks.value = false;
  }

  const preferred =
    books.value.find((book) => book.bookHash === bookHash.value) ??
    books.value.find((book) => book.bookHash === appStore.selectedBookHash) ??
    books.value[0];
  if (!preferred) {
    bookHash.value = "";
    castPayload.value = null;
    pronunciation.value = [];
    return;
  }
  bookHash.value = preferred.bookHash;
  appStore.selectedBookHash = preferred.bookHash;
  await loadCast();
}

function onBookSelect(value: string): void {
  if (bookHash.value === value) {
    return;
  }
  bookHash.value = value;
  onBookChange();
}

function onBookChange(): void {
  resetAudition();
  appStore.selectedBookHash = bookHash.value;
  void loadCast();
}

function onVoiceChange(entry: CastEntry, voiceId: string): void {
  entry.voice_id = voiceId;
  const voice = voices.value.find((item) => item.voice_id === voiceId);
  entry.voiceName = voice ? voice.name || voiceId : voiceId;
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

function revokeAuditionUrl(): void {
  if (!auditionUrl) {
    return;
  }
  URL.revokeObjectURL(auditionUrl);
  auditionUrl = "";
}

function resetAudition(): void {
  auditionToken += 1;
  pauseOwner(AUDITION_OWNER);
  revokeAuditionUrl();
  auditionKey.value = "";
  auditionBusy.value = false;
  auditionPlaying.value = false;
}

function castAuditionKey(entry: CastEntry): string {
  return `cast:${entry.name}`;
}

function pronAuditionKey(index: number): string {
  return `pron:${index}`;
}

function isAuditionBusy(key: string): boolean {
  return auditionKey.value === key && auditionBusy.value;
}

function isAuditionPlaying(key: string): boolean {
  return auditionKey.value === key && auditionPlaying.value;
}

function narratorVoiceId(): string {
  return (
    narratorEntry.value.voice_id ||
    voices.value.find((voice) => voice.is_narrator)?.voice_id ||
    voices.value[0]?.voice_id ||
    ""
  );
}

function onNarratorVoiceChange(voiceId: string): void {
  narratorEntry.value.voice_id = voiceId;
  narratorEntry.value.voiceName = resolveVoiceDisplayName(voiceId);
}

function defaultCastLine(entry: CastEntry): string {
  const persona = (entry.persona ?? "").trim();
  const tags = (entry.personaTags ?? []).slice(0, 2).join("、");
  const describe = persona || tags;
  return `我是${entry.name}${describe ? `，${describe}` : ""}。这一句台词，先让我试给你听。`;
}

/** Resolve the role's first synthesized line with one backend request. */
async function resolveCastLine(entry: CastEntry): Promise<string> {
  const hash = bookHash.value;
  if (!hash) {
    return "";
  }
  const cacheKey = `${hash}:${entry.name}`;
  const cached = lineCache.get(cacheKey);
  if (cached) {
    return cached;
  }

  let line = "";
  try {
    const response = await api.desktop.castSampleLine(hash, entry.name);
    line = (response.line ?? "").trim();
  } catch {
    return "";
  }
  if (!line) {
    return "";
  }
  lineCache.set(cacheKey, line);
  return line;
}

function prepareAudition(key: string): number {
  const token = auditionToken + 1;
  auditionToken = token;
  pauseOwner(AUDITION_OWNER);
  revokeAuditionUrl();
  auditionKey.value = key;
  auditionBusy.value = true;
  auditionPlaying.value = false;
  return token;
}

async function synthesizeAndPlay(
  token: number,
  voiceId: string,
  text: string,
  instruction = "",
): Promise<void> {
  try {
    const response = await api.desktop.playgroundSynthesize({
      voiceId,
      text,
      instruction,
    });
    if (token !== auditionToken || disposed) {
      return;
    }
    revokeAuditionUrl();
    auditionUrl = base64ToBlobUrl(response.audioBase64, response.mimeType);
    await playExclusive(AUDITION_OWNER, auditionUrl, 1, {
      onPlay: () => {
        if (token === auditionToken) {
          auditionBusy.value = false;
          auditionPlaying.value = true;
        }
      },
      onPause: () => {
        if (token === auditionToken) {
          auditionPlaying.value = false;
        }
      },
      onEnded: () => {
        if (token === auditionToken) {
          auditionPlaying.value = false;
        }
      },
      onError: (reason: string) => {
        if (token !== auditionToken) {
          return;
        }
        auditionBusy.value = false;
        auditionPlaying.value = false;
        pushToast(`试听失败：${reason}`, "err");
      },
    });
    if (token === auditionToken) {
      auditionBusy.value = false;
    }
  } catch (error) {
    if (token !== auditionToken) {
      return;
    }
    auditionBusy.value = false;
    auditionPlaying.value = false;
    auditionKey.value = "";
    pushToast(`试音失败：${failureText(error)}`, "err");
  }
}

async function auditionCast(entry: CastEntry): Promise<void> {
  const key = castAuditionKey(entry);
  if (isAuditionBusy(key)) {
    return;
  }
  if (isAuditionPlaying(key)) {
    pauseOwner(AUDITION_OWNER);
    auditionPlaying.value = false;
    return;
  }
  if (!entry.voice_id) {
    pushToast(`「${entry.name}」尚未绑定音色`, "warn");
    return;
  }

  const token = prepareAudition(key);
  let line = "";
  try {
    line = await resolveCastLine(entry);
  } catch {
    line = "";
  }
  if (token !== auditionToken || disposed) {
    return;
  }
  const instruction = entry.persona
    ? `以${entry.name}的人设演绎：${entry.persona.trim()}`
    : "";
  await synthesizeAndPlay(
    token,
    entry.voice_id,
    line || defaultCastLine(entry),
    instruction,
  );
}

async function auditionNarrator(): Promise<void> {
  const key = NARRATOR_AUDITION_KEY;
  if (isAuditionBusy(key)) {
    return;
  }
  if (isAuditionPlaying(key)) {
    pauseOwner(AUDITION_OWNER);
    auditionPlaying.value = false;
    return;
  }
  const voiceId = narratorVoiceId();
  if (!voiceId) {
    pushToast("「旁白」尚未绑定音色", "warn");
    return;
  }
  const token = prepareAudition(key);
  await synthesizeAndPlay(token, voiceId, NARRATOR_SAMPLE_TEXT);
}

async function auditionPronunciation(
  row: PronunciationRow,
  index: number,
): Promise<void> {
  const key = pronAuditionKey(index);
  if (isAuditionBusy(key)) {
    return;
  }
  if (isAuditionPlaying(key)) {
    pauseOwner(AUDITION_OWNER);
    auditionPlaying.value = false;
    return;
  }
  const voiceId = narratorVoiceId();
  if (!voiceId) {
    pushToast("暂无可用于验音的音色", "warn");
    return;
  }
  const text = row.replacement.trim() || row.term.trim();
  if (!text) {
    pushToast("请先填写原文词或读音", "warn");
    return;
  }
  const token = prepareAudition(key);
  await synthesizeAndPlay(token, voiceId, text);
}

function addPronunciation(): void {
  const term = newTerm.value.trim();
  const replacement = newReplacement.value.trim();
  if (!term) {
    pushToast("请填写原文词", "warn");
    return;
  }
  const existing = pronunciation.value.find((row) => row.term === term);
  if (existing) {
    existing.replacement = replacement;
  } else {
    pronunciation.value.push({ term, replacement });
  }
  newTerm.value = "";
  newReplacement.value = "";
}

function removePronunciation(index: number): void {
  pronunciation.value.splice(index, 1);
}

async function saveCast(): Promise<void> {
  const current = castPayload.value;
  if (!bookHash.value || !current || saving.value) {
    return;
  }
  const pronunciationMap: Record<string, string> = {};
  for (const row of pronunciation.value) {
    const term = row.term.trim();
    if (!term) {
      continue;
    }
    pronunciationMap[term] = row.replacement.trim();
  }
  saving.value = true;
  try {
    const next = await api.studio.saveBookCast(bookHash.value, {
      bookHash: current.bookHash || bookHash.value,
      bookUrl: current.bookUrl,
      cast: current.cast,
      pronunciationMap,
      narrator: { ...narratorEntry.value },
    });
    applyPayload(next);
    pushToast("卡司与词典已保存", "ok");
  } catch (error) {
    pushToast(`保存卡司失败：${failureText(error)}`, "err");
  } finally {
    saving.value = false;
  }
}

async function openAudit(): Promise<void> {
  if (auditing.value) {
    return;
  }
  auditing.value = true;
  try {
    auditResult.value = await api.desktop.auditCasts();
    auditOpen.value = true;
  } catch (error) {
    pushToast(`体检失败：${failureText(error)}`, "err");
  } finally {
    auditing.value = false;
  }
}

async function cleanAudit(): Promise<void> {
  if (cleaning.value) {
    return;
  }
  cleaning.value = true;
  try {
    auditResult.value = await api.desktop.cleanCasts();
    await loadCast();
    pushToast(
      `已备份并清洗 ${auditResult.value.totalFiles} 个卡司文件`,
      "ok",
    );
  } catch (error) {
    pushToast(`清洗卡司失败：${failureText(error)}`, "err");
  } finally {
    cleaning.value = false;
  }
}

function resetUnlocked(): void {
  if (!bookHash.value || resetting.value) {
    return;
  }
  resetConfirmOpen.value = true;
}

async function confirmResetUnlocked(): Promise<void> {
  if (!bookHash.value || resetting.value) {
    return;
  }
  resetting.value = true;
  try {
    applyPayload(await api.studio.resetUnlockedCast(bookHash.value));
    pushToast("已重置未锁定角色", "ok");
  } catch (error) {
    pushToast(`重置失败：${failureText(error)}`, "err");
  } finally {
    resetting.value = false;
    resetConfirmOpen.value = false;
  }
}

async function regenCast(entry: CastEntry): Promise<void> {
  if (!bookHash.value || regenName.value) {
    return;
  }
  if (!entry.voice_id) {
    pushToast(`「${entry.name}」尚未绑定音色`, "warn");
    return;
  }
  regenName.value = entry.name;
  try {
    const task = await api.desktop.regenCast(bookHash.value, entry.name, {
      voiceId: entry.voice_id,
    });
    pushToast(`「${entry.name}」重生成任务已创建（${task.task_id}）`, "ok");
    await refreshTasks();
  } catch (error) {
    pushToast(`重生成对白失败：${failureText(error)}`, "err");
  } finally {
    regenName.value = "";
  }
}

async function regenNarratorCast(): Promise<void> {
  if (!bookHash.value || regenName.value) {
    return;
  }
  if (!narratorEntry.value.voice_id) {
    pushToast("「旁白」尚未绑定音色", "warn");
    return;
  }
  regenName.value = NARRATOR_NAME;
  try {
    const task = await api.desktop.regenCast(bookHash.value, NARRATOR_NAME, {
      voiceId: narratorEntry.value.voice_id,
      scope: "book",
      lockCast: narratorEntry.value.lockedByUser,
    });
    pushToast(`「旁白」重生成任务已创建（${task.task_id}）`, "ok");
    await refreshTasks();
  } catch (error) {
    pushToast(`重生成旁白失败：${failureText(error)}`, "err");
  } finally {
    regenName.value = "";
  }
}

function openMerge(entry: CastEntry): void {
  mergeFor.value = entry.name;
  mergeAlias.value = "";
}

async function submitMerge(entry: CastEntry): Promise<void> {
  const alias = mergeAlias.value.trim();
  if (!alias) {
    pushToast("请输入要合并的别名或角色名", "warn");
    return;
  }
  if (!bookHash.value || mergeBusy.value) {
    return;
  }
  mergeBusy.value = true;
  try {
    applyPayload(
      await api.studio.mergeCastAlias(bookHash.value, entry.name, alias),
    );
    mergeFor.value = "";
    mergeAlias.value = "";
    pushToast(`已将「${alias}」合并到「${entry.name}」`, "ok");
  } catch (error) {
    pushToast(`合并别名失败：${failureText(error)}`, "err");
  } finally {
    mergeBusy.value = false;
  }
}

function closeAudit(): void {
  auditOpen.value = false;
}

useOverlayLayer(auditOpen, { kind: "modal", close: closeAudit });

watch(
  () => appStore.selectedBookHash,
  async (value) => {
    if (!value || value === bookHash.value) {
      return;
    }
    if (!books.value.some((book) => book.bookHash === value)) {
      await loadBooks(true);
    }
    if (!books.value.some((book) => book.bookHash === value)) {
      return;
    }
    if (value === bookHash.value) {
      return;
    }
    bookHash.value = value;
    resetAudition();
    void loadCast();
  },
);

async function syncActiveBook(): Promise<void> {
  const target = appStore.selectedBookHash;
  if (!target) {
    return;
  }
  if (!books.value.some((book) => book.bookHash === target)) {
    await loadBooks(true);
  }
  if (!books.value.some((book) => book.bookHash === target)) {
    return;
  }
  if (target !== bookHash.value) {
    bookHash.value = target;
    resetAudition();
    await loadCast();
  }
}

onMounted(() => {
  void loadVoices();
  void loadBooks();
});

onActivated(() => {
  if (!activatedOnce) {
    activatedOnce = true;
    return;
  }
  void loadVoices();
  void syncActiveBook();
});

onDeactivated(() => {
  auditionToken += 1;
  pauseOwner(AUDITION_OWNER);
  auditionBusy.value = false;
  auditionPlaying.value = false;
});

onBeforeUnmount(() => {
  disposed = true;
  resetAudition();
});
</script>

<template>
  <section class="flex h-full min-h-0 flex-col bg-ink-bg text-ink-text">
    <header class="border-b border-ink-line bg-ink-surface px-4 py-3">
      <div class="flex flex-wrap items-center gap-2.5">
        <div class="min-w-0">
          <h2 class="text-base font-semibold">卡司与词典</h2>
          <p class="font-mono-num mt-0.5 text-[11px] text-ink-secondary">
            {{ cast.length }} 位角色 · {{ pronunciation.length }} 条多音字
          </p>
        </div>

        <div class="flex min-w-0 items-center gap-1.5">
          <span class="shrink-0 text-[11px] text-ink-secondary">书目</span>
          <StudioSelect
            style="width: 220px"
            :model-value="bookHash"
            :options="bookOptions"
            searchable
            placeholder="选择书目"
            :disabled="loadingBooks || !books.length"
            @update:model-value="onBookSelect"
          />
        </div>

        <div class="ml-auto flex flex-wrap items-center gap-1.5">
          <span
            v-if="hasUnsavedChanges && !saving"
            class="inline-flex items-center gap-1.5 rounded-full border border-ink-line bg-ink-subtle px-2 py-0.5 text-[11px] text-ink-warn"
          >
            <span
              class="h-1.5 w-1.5 rounded-full bg-ink-warn"
              aria-hidden="true"
            ></span>
            有未保存更改
          </span>
          <button
            type="button"
            class="ink-btn px-2.5 py-1 text-xs"
            :disabled="auditing"
            @click="openAudit"
          >
            {{ auditing ? "体检中…" : "一键脏数据体检" }}
          </button>
          <button
            type="button"
            class="ink-btn px-2.5 py-1 text-xs"
            :disabled="resetting || !bookHash"
            @click="resetUnlocked"
          >
            {{ resetting ? "重置中…" : "重置未锁定角色" }}
          </button>
          <button
            type="button"
            class="ink-btn ink-btn-solid px-2.5 py-1 text-xs"
            :disabled="saving || !castPayload"
            @click="saveCast"
          >
            {{ saving ? "保存中…" : "保存卡司与词典" }}
          </button>
        </div>
      </div>
    </header>

    <div class="min-h-0 flex-1 overflow-y-auto px-4 py-4">
      <p
        v-if="loadingBooks || loadingCast"
        class="py-16 text-center text-sm text-ink-secondary"
      >
        正在读取卡司…
      </p>

      <div
        v-else-if="!books.length"
        class="ink-card flex flex-col items-center justify-center px-6 py-20 text-center"
      >
        <p class="text-lg font-semibold">书架尚空</p>
        <p class="mt-2 max-w-md text-sm leading-relaxed text-ink-secondary">
          先在书架中导入或合成一本书，卡司与多音字词典会在这里出现。
        </p>
      </div>

      <template v-else>
        <div
          v-if="!cast.length"
          class="ink-card flex flex-col items-center justify-center px-6 py-12 text-center"
        >
          <p class="text-lg font-semibold">暂无角色</p>
          <p class="mt-2 max-w-md text-sm leading-relaxed text-ink-secondary">
            这本书还没有卡司记录。完成一次章节合成后，角色会按出场顺序自动收集。
          </p>
        </div>

        <div v-else class="ink-card overflow-hidden">
          <div class="overflow-x-auto">
            <table class="w-full min-w-[1040px] border-collapse text-left">
              <thead>
                <tr
                  class="border-b border-ink-line text-[11px] text-ink-secondary"
                >
                  <th class="py-2 pl-4 pr-3 font-normal">角色名</th>
                  <th class="py-2 pr-3 font-normal">别名</th>
                  <th class="py-2 pr-3 font-normal">性别 / 置信度</th>
                  <th class="py-2 pr-3 font-normal">人设标签</th>
                  <th class="py-2 pr-3 font-normal">绑定音色</th>
                  <th class="py-2 pr-3 font-normal">出现句数</th>
                  <th class="py-2 pr-3 font-normal">锁定</th>
                  <th class="py-2 pr-4 text-right font-normal">操作</th>
                </tr>
              </thead>
              <tbody>
                <tr
                  class="narrator-row border-b border-ink-line align-top"
                >
                  <td
                    class="max-w-[180px] border-l-2 border-[var(--studio-accent)] py-2.5 pl-4 pr-3"
                  >
                    <SpeakerBadge speaker="旁白" />
                    <span
                      class="mt-1 inline-flex items-center rounded-full border border-[var(--studio-accent)]/30 bg-ink-surface px-1.5 py-0.5 text-[10px] leading-none text-[var(--studio-accent)]"
                    >
                      旁白声线
                    </span>
                  </td>

                  <td class="max-w-[220px] py-2.5 pr-3">
                    <span class="text-xs text-ink-tertiary">—</span>
                  </td>

                  <td colspan="2" class="py-2.5 pr-3">
                    <span class="text-xs leading-relaxed text-ink-secondary">
                      全书叙事与非对白旁白
                    </span>
                  </td>

                  <td class="py-2.5 pr-3">
                    <VoicePicker
                      style="width: 190px"
                      compact
                      allow-empty
                      empty-label="未绑定"
                      :model-value="narratorEntry.voice_id"
                      :voices="voices"
                      :fallback-label="
                        resolveVoiceDisplayName(
                          narratorEntry.voice_id,
                          narratorEntry.voiceName,
                        )
                      "
                      @update:model-value="onNarratorVoiceChange"
                    />
                  </td>

                  <td class="py-2.5 pr-3">
                    <span class="font-mono-num text-xs text-ink-tertiary">
                      —
                    </span>
                  </td>

                  <td class="py-2.5 pr-3">
                    <InkSwitch
                      v-model="narratorEntry.lockedByUser"
                      aria-label="锁定旁白音色"
                    />
                  </td>

                  <td class="py-2.5 pr-4">
                    <div class="flex justify-end gap-1.5">
                      <button
                        type="button"
                        class="ink-btn px-2 py-1 text-xs"
                        :disabled="
                          isAuditionBusy(NARRATOR_AUDITION_KEY) ||
                          !narratorVoiceId()
                        "
                        title="试听旁白样例句"
                        @click="auditionNarrator"
                      >
                        <LoaderCircle
                          v-if="isAuditionBusy(NARRATOR_AUDITION_KEY)"
                          class="icon-spin"
                          :size="13"
                          :stroke-width="1.75"
                          aria-hidden="true"
                        />
                        <Square
                          v-else-if="isAuditionPlaying(NARRATOR_AUDITION_KEY)"
                          :size="13"
                          :stroke-width="1.75"
                          aria-hidden="true"
                        />
                        <Clapperboard
                          v-else
                          :size="13"
                          :stroke-width="1.75"
                          aria-hidden="true"
                        />
                        {{
                          isAuditionBusy(NARRATOR_AUDITION_KEY)
                            ? "合成中…"
                            : isAuditionPlaying(NARRATOR_AUDITION_KEY)
                              ? "停止"
                              : "试一句"
                        }}
                      </button>
                      <button
                        type="button"
                        class="ink-btn px-2 py-1 text-xs"
                        :disabled="
                          Boolean(regenName) || !narratorEntry.voice_id
                        "
                        @click="regenNarratorCast"
                      >
                        {{
                          regenName === NARRATOR_NAME ? "提交中…" : "整书重算"
                        }}
                      </button>
                    </div>
                  </td>
                </tr>

                <tr
                  v-for="entry in cast"
                  :key="entry.name"
                  class="border-b border-ink-line align-top last:border-b-0"
                >
                  <td class="max-w-[180px] py-2.5 pl-4 pr-3">
                    <SpeakerBadge :speaker="entry.name" />
                    <span
                      class="font-mono-num mt-1 block text-[10px] text-ink-tertiary"
                    >
                      {{ entry.ageGroup || "adult" }}
                    </span>
                  </td>

                  <td class="max-w-[220px] py-2.5 pr-3">
                    <div class="flex flex-wrap items-center gap-1">
                      <span
                        v-for="alias in entry.aliases"
                        :key="alias"
                        class="rounded-full border border-ink-line bg-ink-chip px-1.5 py-0.5 text-[10px] leading-none text-ink-secondary"
                      >
                        {{ alias }}
                      </span>
                      <span
                        v-if="!entry.aliases?.length"
                        class="text-xs text-ink-tertiary"
                      >
                        —
                      </span>
                    </div>
                    <button
                      type="button"
                      class="ink-btn mt-1 px-1.5 py-0.5 text-[10px]"
                      @click="openMerge(entry)"
                    >
                      合并别名
                    </button>
                    <div
                      v-if="mergeFor === entry.name"
                      class="mt-1.5 flex flex-wrap items-center gap-1"
                    >
                      <input
                        v-model="mergeAlias"
                        type="text"
                        class="ink-input w-[120px] py-1 text-[11px]"
                        placeholder="别名 / 角色名"
                        :aria-label="`要并入 ${entry.name} 的别名`"
                        @keydown.enter="submitMerge(entry)"
                      />
                      <button
                        type="button"
                        class="ink-btn px-1.5 py-0.5 text-[10px]"
                        :disabled="mergeBusy"
                        @click="submitMerge(entry)"
                      >
                        合并
                      </button>
                      <button
                        type="button"
                        class="ink-btn px-1.5 py-0.5 text-[10px]"
                        @click="mergeFor = ''"
                      >
                        取消
                      </button>
                    </div>
                  </td>

                  <td class="whitespace-nowrap py-2.5 pr-3">
                    <span class="font-mono-num text-xs">
                      {{ entry.gender || "U" }}
                    </span>
                    <span class="ml-1 text-[11px] text-ink-secondary">
                      {{ genderLabel(entry.gender) }}
                    </span>
                    <span
                      class="ml-1.5 rounded-full border border-ink-line px-1.5 py-0.5 text-[10px] text-ink-secondary"
                      :title="`性别置信度：${entry.genderConfidence || 'low'}`"
                    >
                      置信 {{ confidenceLabel(entry.genderConfidence) }}
                    </span>
                  </td>

                  <td class="max-w-[230px] py-2.5 pr-3">
                    <span
                      v-if="entry.persona"
                      class="block text-xs leading-relaxed text-ink-text"
                    >
                      {{ entry.persona }}
                    </span>
                    <div
                      v-if="entry.personaTags?.length"
                      class="mt-1 flex flex-wrap gap-1"
                    >
                      <span
                        v-for="tag in entry.personaTags"
                        :key="tag"
                        class="rounded-full border border-ink-line bg-ink-chip px-1.5 py-0.5 text-[10px] leading-none text-ink-secondary"
                      >
                        {{ tag }}
                      </span>
                    </div>
                    <span
                      v-if="!entry.persona && !entry.personaTags?.length"
                      class="text-xs text-ink-tertiary"
                    >
                      —
                    </span>
                  </td>

                  <td class="py-2.5 pr-3">
                    <VoicePicker
                      style="width: 190px"
                      compact
                      allow-empty
                      empty-label="未绑定"
                      :model-value="entry.voice_id"
                      :voices="voices"
                      :fallback-label="
                        resolveVoiceDisplayName(entry.voice_id, entry.voiceName)
                      "
                      @update:model-value="(value) => onVoiceChange(entry, value)"
                    />
                  </td>

                  <td class="py-2.5 pr-3">
                    <span class="font-mono-num text-xs">
                      {{ entry.lineCount }}
                    </span>
                  </td>

                  <td class="py-2.5 pr-3">
                    <InkSwitch
                      v-model="entry.lockedByUser"
                      :aria-label="`锁定 ${entry.name}`"
                    />
                  </td>

                  <td class="py-2.5 pr-4">
                    <div class="flex justify-end gap-1.5">
                      <button
                        type="button"
                        class="ink-btn px-2 py-1 text-xs"
                        :disabled="
                          isAuditionBusy(castAuditionKey(entry)) ||
                          !entry.voice_id
                        "
                        :title="`用 ${entry.voiceName || '当前音色'} 试一句`"
                        @click="auditionCast(entry)"
                      >
                        <LoaderCircle
                          v-if="isAuditionBusy(castAuditionKey(entry))"
                          class="icon-spin"
                          :size="13"
                          :stroke-width="1.75"
                          aria-hidden="true"
                        />
                        <Square
                          v-else-if="isAuditionPlaying(castAuditionKey(entry))"
                          :size="13"
                          :stroke-width="1.75"
                          aria-hidden="true"
                        />
                        <Clapperboard
                          v-else
                          :size="13"
                          :stroke-width="1.75"
                          aria-hidden="true"
                        />
                        {{
                          isAuditionBusy(castAuditionKey(entry))
                            ? "合成中…"
                            : isAuditionPlaying(castAuditionKey(entry))
                              ? "停止"
                              : "试戏"
                        }}
                      </button>
                      <button
                        type="button"
                        class="ink-btn px-2 py-1 text-xs"
                        :disabled="
                          Boolean(regenName) || !entry.voice_id
                        "
                        @click="regenCast(entry)"
                      >
                        {{
                          regenName === entry.name ? "提交中…" : "重生成对白"
                        }}
                      </button>
                    </div>
                  </td>
                </tr>
              </tbody>
            </table>
          </div>
        </div>

        <section class="ink-card mt-4 overflow-hidden">
          <header
            class="flex flex-wrap items-center gap-2 border-b border-ink-line px-4 py-3"
          >
            <h3 class="text-sm font-semibold">多音字词典</h3>
            <span class="font-mono-num text-[11px] text-ink-secondary">
              原文词 → 读音替换
            </span>
            <p class="ml-auto text-[11px] leading-relaxed text-ink-tertiary">
              仅作用于 ttsText，不污染正文与 UTF-16 对齐
            </p>
          </header>

          <div class="px-4 py-3">
            <table class="w-full border-collapse text-left">
              <thead>
                <tr
                  class="border-b border-ink-line text-[11px] text-ink-secondary"
                >
                  <th class="w-[40%] py-1.5 pr-3 font-normal">原文词</th>
                  <th class="w-[40%] py-1.5 pr-3 font-normal">读音替换</th>
                  <th class="py-1.5 text-right font-normal">操作</th>
                </tr>
              </thead>
              <tbody>
                <tr
                  v-for="(row, index) in pronunciation"
                  :key="index"
                  class="border-b border-ink-line last:border-b-0"
                >
                  <td class="py-1.5 pr-3">
                    <input
                      v-model="row.term"
                      type="text"
                      class="ink-input py-1 text-xs"
                      aria-label="原文词"
                    />
                  </td>
                  <td class="py-1.5 pr-3">
                    <input
                      v-model="row.replacement"
                      type="text"
                      class="ink-input py-1 text-xs"
                      aria-label="读音替换"
                    />
                  </td>
                  <td class="py-1.5 text-right">
                    <div class="flex items-center justify-end gap-1.5">
                      <button
                        type="button"
                        class="ink-btn px-2 py-0.5 text-[11px]"
                        :disabled="isAuditionBusy(pronAuditionKey(index))"
                        :title="`用旁白音色试读「${
                          row.replacement.trim() || row.term.trim() || '（空）'
                        }」`"
                        @click="auditionPronunciation(row, index)"
                      >
                        <LoaderCircle
                          v-if="isAuditionBusy(pronAuditionKey(index))"
                          class="icon-spin"
                          :size="12"
                          :stroke-width="1.75"
                          aria-hidden="true"
                        />
                        <Square
                          v-else-if="isAuditionPlaying(pronAuditionKey(index))"
                          :size="12"
                          :stroke-width="1.75"
                          aria-hidden="true"
                        />
                        <Volume2
                          v-else
                          :size="12"
                          :stroke-width="1.75"
                          aria-hidden="true"
                        />
                        {{
                          isAuditionBusy(pronAuditionKey(index))
                            ? "合成中…"
                            : isAuditionPlaying(pronAuditionKey(index))
                              ? "停止"
                              : "验音"
                        }}
                      </button>
                      <button
                        type="button"
                        class="ink-btn px-2 py-0.5 text-[11px]"
                        @click="removePronunciation(index)"
                      >
                        删除
                      </button>
                    </div>
                  </td>
                </tr>
                <tr v-if="!pronunciation.length">
                  <td
                    colspan="3"
                    class="py-6 text-center text-xs text-ink-secondary"
                  >
                    还没有多音字词条。添加「重 → chóng」这样的对照即可。
                  </td>
                </tr>
              </tbody>
            </table>

            <div class="mt-2 flex flex-wrap items-center gap-1.5">
              <input
                v-model="newTerm"
                type="text"
                class="ink-input w-[160px] py-1 text-xs"
                placeholder="原文词，如：重"
                aria-label="新增原文词"
                @keydown.enter="addPronunciation"
              />
              <span class="text-xs text-ink-tertiary" aria-hidden="true">
                →
              </span>
              <input
                v-model="newReplacement"
                type="text"
                class="ink-input w-[160px] py-1 text-xs"
                placeholder="读音，如：chóng"
                aria-label="新增读音替换"
                @keydown.enter="addPronunciation"
              />
              <button
                type="button"
                class="ink-btn px-2.5 py-1 text-xs"
                @click="addPronunciation"
              >
                添加
              </button>
            </div>
          </div>
        </section>
      </template>
    </div>

    <div
      v-if="auditOpen"
      class="ink-modal-backdrop fixed inset-0 z-50 flex items-center justify-center p-4"
      @click.self="closeAudit"
    >
      <div
        role="dialog"
        aria-modal="true"
        aria-labelledby="cast-audit-title"
        class="studio-modal-card flex max-h-[calc(100vh-2rem)] w-full max-w-2xl flex-col overflow-hidden rounded-2xl"
      >
        <div
          class="flex items-start justify-between gap-3 border-b border-ink-line px-5 py-4"
        >
          <div>
            <h2 id="cast-audit-title" class="text-base font-semibold">
              卡司脏数据体检
            </h2>
            <p class="font-mono-num mt-1 text-[11px] text-ink-secondary">
              检测文件 {{ auditResult?.totalFiles ?? 0 }} 个 · 问题
              {{ auditIssueCount }} 处
              <span v-if="auditResult?.cleaned" class="text-ink-ok">
                · 已清洗
              </span>
            </p>
          </div>
          <button
            type="button"
            class="ink-btn shrink-0 px-2 py-1 text-xs"
            aria-label="关闭体检结果"
            @click="closeAudit"
          >
            <X :size="14" :stroke-width="1.75" aria-hidden="true" />
          </button>
        </div>

        <div class="min-h-0 flex-1 overflow-y-auto px-5 py-4">
          <p
            v-if="!auditItems.length"
            class="py-10 text-center text-sm text-ink-secondary"
          >
            未发现脏数据，卡司文件是干净的。
          </p>
          <ul v-else class="flex flex-col gap-2">
            <li
              v-for="item in auditItems"
              :key="item.file"
              class="rounded border border-ink-line px-3 py-2"
            >
              <p class="font-mono-num truncate text-xs" :title="item.file">
                {{ item.file }}
              </p>
              <ul class="mt-1 flex flex-col gap-1">
                <li
                  v-for="(change, index) in item.changes"
                  :key="index"
                  class="text-[11px] leading-relaxed text-ink-secondary"
                >
                  · {{ change }}
                </li>
              </ul>
            </li>
          </ul>
        </div>

        <div
          class="flex flex-wrap items-center justify-end gap-2 border-t border-ink-line px-5 py-3"
        >
          <button
            type="button"
            class="ink-btn px-2.5 py-1 text-xs"
            @click="closeAudit"
          >
            关闭
          </button>
          <button
            type="button"
            class="ink-btn ink-btn-solid px-2.5 py-1 text-xs"
            :disabled="cleaning || !auditItems.length"
            @click="cleanAudit"
          >
            {{ cleaning ? "清洗中…" : "备份并一键清洗" }}
          </button>
        </div>
      </div>
    </div>

    <ConfirmModal
      :open="resetConfirmOpen"
      title="重置未锁定角色"
      message="将清除所有未锁定角色的音色绑定，确定继续吗？"
      confirm-label="确定重置"
      :danger="true"
      :busy="resetting"
      @confirm="confirmResetUnlocked"
      @cancel="resetConfirmOpen = false"
    />
  </section>
</template>

<style scoped>
.narrator-row {
  background: var(--studio-accent-soft);
}

.ink-modal-backdrop {
  background: color-mix(in srgb, var(--ink-text) 35%, transparent);
}

.icon-spin {
  animation: cast-audition-spin 900ms linear infinite;
}

@keyframes cast-audition-spin {
  to {
    transform: rotate(360deg);
  }
}

@media (prefers-reduced-motion: reduce) {
  .icon-spin {
    animation: none;
  }
}
</style>
