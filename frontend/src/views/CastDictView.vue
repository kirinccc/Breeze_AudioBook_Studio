<script setup lang="ts">
import { computed, onBeforeUnmount, onMounted, ref, watch } from "vue";

import {
  api,
  type BookCastPayload,
  type BookSummary,
  type CastAuditResult,
  type CastEntry,
  type VoiceProfile,
} from "../api/client";
import InkSwitch from "../components/InkSwitch.vue";
import { appStore, pushToast, refreshTasks } from "../stores/appStore";

interface PronunciationRow {
  term: string;
  replacement: string;
}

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

const books = ref<BookSummary[]>([]);
const voices = ref<VoiceProfile[]>([]);
const bookHash = ref(appStore.selectedBookHash);
const castPayload = ref<BookCastPayload | null>(null);
const pronunciation = ref<PronunciationRow[]>([]);
const newTerm = ref("");
const newReplacement = ref("");

const loadingBooks = ref(true);
const loadingCast = ref(false);
const saving = ref(false);
const auditing = ref(false);
const cleaning = ref(false);
const resetting = ref(false);
const regenName = ref("");
const mergeFor = ref("");
const mergeAlias = ref("");
const mergeBusy = ref(false);

const auditResult = ref<CastAuditResult | null>(null);
const auditOpen = ref(false);

const cast = computed<CastEntry[]>(() => castPayload.value?.cast ?? []);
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
  appStore.selectedBookHash = next.bookHash || bookHash.value;
}

async function loadVoices(): Promise<void> {
  try {
    const response = await api.v1.listVoices({ page_size: 200 });
    voices.value = response.voices ?? [];
  } catch {
    voices.value = [];
  }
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

async function loadBooks(): Promise<void> {
  loadingBooks.value = true;
  try {
    const response = await api.studio.listBooks();
    books.value = response.books ?? [];
  } catch (error) {
    pushToast(`读取书目失败：${failureText(error)}`, "err");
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

function onBookChange(): void {
  appStore.selectedBookHash = bookHash.value;
  void loadCast();
}

function onVoiceChange(entry: CastEntry): void {
  const voice = voices.value.find((item) => item.voice_id === entry.voice_id);
  entry.voiceName = voice ? voice.name || entry.voice_id : entry.voice_id;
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

async function resetUnlocked(): Promise<void> {
  if (!bookHash.value || resetting.value) {
    return;
  }
  if (
    !window.confirm("将清除所有未锁定角色的音色绑定，确定继续吗？")
  ) {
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

function onAuditKeydown(event: KeyboardEvent): void {
  if (event.key === "Escape") {
    closeAudit();
  }
}

watch(auditOpen, (open) => {
  if (open) {
    window.addEventListener("keydown", onAuditKeydown);
  } else {
    window.removeEventListener("keydown", onAuditKeydown);
  }
});

watch(
  () => appStore.selectedBookHash,
  (value) => {
    if (!value || value === bookHash.value) {
      return;
    }
    if (!books.value.some((book) => book.bookHash === value)) {
      return;
    }
    bookHash.value = value;
    void loadCast();
  },
);

onMounted(() => {
  void loadVoices();
  void loadBooks();
});

onBeforeUnmount(() => {
  window.removeEventListener("keydown", onAuditKeydown);
});
</script>

<template>
  <section class="flex h-full min-h-0 flex-col bg-ink-bg text-ink-text">
    <header class="border-b border-ink-line bg-ink-surface px-4 py-3">
      <div class="flex flex-wrap items-center gap-2.5">
        <div class="min-w-0">
          <h2 class="font-serif-book text-base">卡司与词典</h2>
          <p class="font-mono-num mt-0.5 text-[11px] text-ink-secondary">
            {{ cast.length }} 位角色 · {{ pronunciation.length }} 条多音字
          </p>
        </div>

        <div class="flex min-w-0 items-center gap-1.5">
          <label class="shrink-0 text-[11px] text-ink-secondary" for="cast-book">
            书目
          </label>
          <select
            id="cast-book"
            v-model="bookHash"
            class="ink-input w-[200px] py-1 text-xs"
            :disabled="loadingBooks || !books.length"
            @change="onBookChange"
          >
            <option v-if="!books.length" value="" disabled>
              {{ loadingBooks ? "读取中…" : "暂无书目" }}
            </option>
            <option
              v-for="book in books"
              :key="book.bookHash"
              :value="book.bookHash"
            >
              {{ book.bookTitle || book.bookUrl }}
            </option>
          </select>
        </div>

        <div class="ml-auto flex flex-wrap items-center gap-1.5">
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
        class="font-serif-book py-16 text-center text-sm text-ink-secondary"
      >
        正在读取卡司…
      </p>

      <div
        v-else-if="!books.length"
        class="ink-card flex flex-col items-center justify-center px-6 py-20 text-center"
      >
        <p class="font-serif-book text-lg">书架尚空</p>
        <p class="mt-2 max-w-md text-sm leading-relaxed text-ink-secondary">
          先在书架中导入或合成一本书，卡司与多音字词典会在这里出现。
        </p>
      </div>

      <template v-else>
        <div
          v-if="!cast.length"
          class="ink-card flex flex-col items-center justify-center px-6 py-12 text-center"
        >
          <p class="font-serif-book text-lg">暂无角色</p>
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
                  v-for="entry in cast"
                  :key="entry.name"
                  class="border-b border-ink-line align-top last:border-b-0"
                >
                  <td class="max-w-[180px] py-2.5 pl-4 pr-3">
                    <span class="font-serif-book block text-sm">
                      {{ entry.name }}
                    </span>
                    <span
                      class="font-mono-num mt-0.5 block text-[10px] text-ink-tertiary"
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
                      class="font-serif-book block text-xs leading-relaxed text-ink-text"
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
                    <select
                      v-model="entry.voice_id"
                      class="ink-input w-[170px] py-1 text-xs"
                      :aria-label="`${entry.name} 的绑定音色`"
                      @change="onVoiceChange(entry)"
                    >
                      <option value="">未绑定</option>
                      <option
                        v-if="
                          entry.voice_id &&
                          !voices.some(
                            (voice) => voice.voice_id === entry.voice_id,
                          )
                        "
                        :value="entry.voice_id"
                      >
                        {{ entry.voiceName || entry.voice_id }}（未在库）
                      </option>
                      <option
                        v-for="voice in voices"
                        :key="voice.voice_id"
                        :value="voice.voice_id"
                      >
                        {{ voice.name }}
                      </option>
                    </select>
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
                    <div class="flex justify-end">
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
            <h3 class="font-serif-book text-sm">多音字词典</h3>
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
                      class="ink-input font-serif-book py-1 text-xs"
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
                    <button
                      type="button"
                      class="ink-btn px-2 py-0.5 text-[11px]"
                      @click="removePronunciation(index)"
                    >
                      删除
                    </button>
                  </td>
                </tr>
                <tr v-if="!pronunciation.length">
                  <td
                    colspan="3"
                    class="font-serif-book py-6 text-center text-xs text-ink-secondary"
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
        class="ink-card flex max-h-[calc(100vh-2rem)] w-full max-w-2xl flex-col overflow-hidden"
      >
        <div
          class="flex items-start justify-between gap-3 border-b border-ink-line px-5 py-4"
        >
          <div>
            <h2 id="cast-audit-title" class="font-serif-book text-base">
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
            class="ink-btn shrink-0 px-2 py-0.5 text-xs"
            aria-label="关闭体检结果"
            @click="closeAudit"
          >
            ×
          </button>
        </div>

        <div class="min-h-0 flex-1 overflow-y-auto px-5 py-4">
          <p
            v-if="!auditItems.length"
            class="font-serif-book py-10 text-center text-sm text-ink-secondary"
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
  </section>
</template>

<style scoped>
.ink-modal-backdrop {
  background: color-mix(in srgb, var(--ink-text) 35%, transparent);
}
</style>
