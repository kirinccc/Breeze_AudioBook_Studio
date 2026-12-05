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
  ArrowLeftRight,
  Download,
  Image,
  ListChecks,
  LoaderCircle,
  Trash2,
  X,
} from "lucide-vue-next";

import {
  ApiError,
  api,
  bridge,
  type BookSummary,
  type CastEntry,
  type ChapterStatus,
  type DesktopTask,
} from "../api/client";
import CastVoiceDrawer from "../components/studio/CastVoiceDrawer.vue";
import StudioSlider from "../components/studio/StudioSlider.vue";
import {
  appStore,
  jumpToCast,
  jumpToProofing,
  pushToast,
  refreshBooks,
  refreshMetrics,
  refreshTasks,
  refreshVoices,
} from "../stores/appStore";

const props = defineProps<{
  refreshTick?: number;
  lastImportedBookHash?: string;
}>();

const emit = defineEmits<{
  openImport: [];
}>();

interface StatusMeta {
  label: string;
  dot: string;
}

interface ExportFormState {
  format: "mp3" | "m4b";
  title: string;
  author: string;
  coverPath: string;
  chapterGapMs: number;
}

interface CastPickerState {
  book: BookSummary;
  entries: CastEntry[];
  loading: boolean;
  error: string;
}

interface CastDrawerState {
  open: boolean;
  bookHash: string;
  characterName: string;
}

interface CastAppliedPayload {
  bookHash: string;
  contentDigest?: string;
  characterName: string;
  voiceId: string;
  scope: "chapter" | "book" | "segment";
  affectedSegments: string[];
  affectedDigests: string[];
}

const EXPORT_FORMATS: { value: "mp3" | "m4b"; label: string }[] = [
  { value: "mp3", label: "MP3" },
  { value: "m4b", label: "M4B" },
];

const STATUS_META: Record<string, StatusMeta> = {
  pending: { label: "待处理", dot: "bg-ink-tertiary" },
  directing: { label: "导演中", dot: "bg-ink-warn" },
  synthesizing: { label: "合成中", dot: "bg-ink-ok" },
  ready: { label: "已完成", dot: "bg-ink-ok" },
  failed: { label: "失败", dot: "bg-ink-err" },
};

const books = computed<BookSummary[]>(() => appStore.books);
const voices = computed(() => appStore.voices);
const chaptersByBook = ref<Record<string, ChapterStatus[]>>({});
const expandedBookHash = ref("");
const isActive = ref(true);
const searchQuery = ref("");
const loading = ref(true);
const refreshing = ref(false);
const queueBusy = ref(false);
const chaptersLoadingFor = ref("");
const busyAction = ref("");
const exportTaskByBook = ref<Record<string, string>>({});
const cancellingExportId = ref("");
const exportTarget = ref<BookSummary | null>(null);
const exportForm = ref<ExportFormState>({
  format: "mp3",
  title: "",
  author: "",
  coverPath: "",
  chapterGapMs: 0,
});
const exportChapters = ref<ChapterStatus[]>([]);
const exportSelected = ref<string[]>([]);
const exportChaptersLoading = ref(false);
const exportChaptersError = ref("");
const exportBusy = ref(false);
const deleteTarget = ref<BookSummary | null>(null);
const deleteCast = ref(false);
const deleteError = ref("");
const conflictNotice = ref("");
const conflictBookHash = ref("");
const conflictContentDigest = ref("");
const pausingQueue = ref(false);
const castPicker = ref<CastPickerState | null>(null);
const castDrawer = ref<CastDrawerState>({
  open: false,
  bookHash: "",
  characterName: "",
});

const CONFLICT_TEXT =
  "当前存在正在导演/合成的活跃章节，需先暂停合成队列后再删除";

const paused = computed(() =>
  Boolean(appStore.metrics?.user_paused ?? appStore.metrics?.paused),
);
const systemHeld = computed(() => Boolean(appStore.metrics?.system_held));

const filteredBooks = computed<BookSummary[]>(() => {
  const query = searchQuery.value.trim().toLowerCase();
  if (!query) {
    return books.value;
  }
  return books.value.filter((book) => {
    const title = String(book.bookTitle ?? "").toLowerCase();
    const url = String(book.bookUrl ?? "").toLowerCase();
    return title.includes(query) || url.includes(query);
  });
});

const totalReady = computed(() =>
  books.value.reduce((sum, book) => sum + (Number(book.ready) || 0), 0),
);
const totalChapters = computed(() =>
  books.value.reduce((sum, book) => sum + (Number(book.total) || 0), 0),
);

function failureText(error: unknown): string {
  if (error instanceof ApiError || error instanceof Error) {
    return error.message;
  }
  return String(error);
}

function isConflict(error: unknown): boolean {
  return error instanceof ApiError && error.status === 409;
}

function isLocalBook(book: BookSummary): boolean {
  return String(book.bookUrl ?? "").startsWith("local://");
}

function formatBytes(bytes: number | undefined): string {
  const value = Number(bytes ?? 0);
  if (!Number.isFinite(value) || value <= 0) {
    return "0 B";
  }
  const units = ["B", "KB", "MB", "GB", "TB"];
  let size = value;
  let unit = 0;
  while (size >= 1024 && unit < units.length - 1) {
    size /= 1024;
    unit += 1;
  }
  if (unit === 0) {
    return `${Math.round(size)} ${units[unit]}`;
  }
  return `${size.toFixed(1)} ${units[unit]}`;
}

function exportTaskFor(bookHash: string): DesktopTask | undefined {
  const taskId = exportTaskByBook.value[bookHash];
  if (!taskId) {
    return undefined;
  }
  return appStore.tasks.find((task) => task.task_id === taskId);
}

function taskResult(task: DesktopTask | undefined): Record<string, unknown> {
  const result = task?.result;
  return result && typeof result === "object"
    ? (result as Record<string, unknown>)
    : {};
}

function exportOutputPath(task: DesktopTask | undefined): string {
  const value = taskResult(task).outputPath;
  return typeof value === "string" ? value : "";
}

function exportSizeBytes(task: DesktopTask | undefined): number {
  const value = Number(taskResult(task).sizeBytes);
  return Number.isFinite(value) ? value : 0;
}

function exportFileName(task: DesktopTask | undefined): string {
  const path = exportOutputPath(task);
  if (!path) {
    return "";
  }
  return path.split(/[\\/]/).pop() || path;
}

function exportProgress(task: DesktopTask | undefined): number {
  const progress = Number(task?.progress);
  if (!Number.isFinite(progress)) {
    return 0;
  }
  return Math.min(100, Math.max(0, Math.round(progress * 100)));
}

function exportStatus(task: DesktopTask | undefined): string {
  return String(task?.status ?? "").toLowerCase();
}

function exportCurrent(task: DesktopTask | undefined): number {
  return Number(task?.current) || 0;
}

function exportTotal(task: DesktopTask | undefined): number {
  return Number(task?.total) || 0;
}

function exportMessage(task: DesktopTask | undefined): string {
  return String(task?.message ?? "");
}

function exportErrorMessage(task: DesktopTask | undefined): string {
  return String(task?.error || task?.message || "");
}

function isExportActive(task: DesktopTask | undefined): boolean {
  const status = exportStatus(task);
  return status === "queued" || status === "running";
}

function bookProgress(book: BookSummary): number {
  const total = Number(book.total) || 0;
  if (total <= 0) {
    return 0;
  }
  const ready = Number(book.ready) || 0;
  return Math.min(100, Math.max(0, Math.round((ready / total) * 100)));
}

function chapterPercent(chapter: ChapterStatus): number {
  const total = Number(chapter.totalSegments) || 0;
  const completed = Number(chapter.completedSegments) || 0;
  if (total > 0) {
    return Math.min(100, Math.max(0, Math.round((completed / total) * 100)));
  }
  const progress = Number(chapter.progress);
  if (Number.isFinite(progress) && progress > 0) {
    return Math.min(100, Math.max(0, Math.round(progress * 100)));
  }
  return 0;
}

function statusMeta(status: string): StatusMeta {
  return (
    STATUS_META[String(status ?? "").toLowerCase()] ?? {
      label: status || "未知",
      dot: "bg-ink-tertiary",
    }
  );
}

function chaptersOf(book: BookSummary): ChapterStatus[] {
  return chaptersByBook.value[book.bookHash] ?? [];
}

async function loadBooks(silent = false, force = true): Promise<void> {
  try {
    await refreshBooks(force);
    if (
      expandedBookHash.value &&
      !books.value.some((book) => book.bookHash === expandedBookHash.value)
    ) {
      expandedBookHash.value = "";
    }
  } catch (error) {
    if (!silent) {
      pushToast(`读取书架失败：${failureText(error)}`, "err");
    }
  }
}

async function loadChapters(bookHash: string, silent = false): Promise<void> {
  if (!silent) {
    chaptersLoadingFor.value = bookHash;
  }
  try {
    const response = await api.studio.getBookChapters(bookHash);
    chaptersByBook.value = {
      ...chaptersByBook.value,
      [bookHash]: response.chapters ?? [],
    };
  } catch (error) {
    if (!silent) {
      chaptersByBook.value = { ...chaptersByBook.value, [bookHash]: [] };
      pushToast(`读取章节失败：${failureText(error)}`, "err");
    }
  } finally {
    if (!silent && chaptersLoadingFor.value === bookHash) {
      chaptersLoadingFor.value = "";
    }
  }
}

async function toggleChapters(book: BookSummary): Promise<void> {
  if (expandedBookHash.value === book.bookHash) {
    expandedBookHash.value = "";
    return;
  }
  expandedBookHash.value = book.bookHash;
  await loadChapters(book.bookHash);
}

let castPickerToken = 0;

async function openCastPicker(book: BookSummary): Promise<void> {
  const token = ++castPickerToken;
  castPicker.value = {
    book,
    entries: [],
    loading: true,
    error: "",
  };
  try {
    const [payload] = await Promise.all([
      api.studio.getBookCast(book.bookHash),
      refreshVoices(false),
    ]);
    if (token !== castPickerToken) {
      return;
    }
    castPicker.value = {
      book,
      loading: false,
      error: "",
      entries: [...(payload.cast ?? [])].sort(
        (left, right) =>
          (Number(right.lineCount) || 0) - (Number(left.lineCount) || 0),
      ),
    };
  } catch (error) {
    if (token !== castPickerToken) {
      return;
    }
    castPicker.value = {
      book,
      entries: [],
      loading: false,
      error: failureText(error),
    };
  }
}

function closeCastPicker(): void {
  castPickerToken += 1;
  castPicker.value = null;
}

function pickCastCharacter(entry: CastEntry): void {
  const book = castPicker.value?.book;
  if (!book) {
    return;
  }
  castPickerToken += 1;
  castPicker.value = null;
  castDrawer.value = {
    open: true,
    bookHash: book.bookHash,
    characterName: entry.name,
  };
}

function closeCastDrawer(): void {
  castDrawer.value = { ...castDrawer.value, open: false };
}

async function onCastApplied(payload: CastAppliedPayload): Promise<void> {
  const targetHash = payload.bookHash;
  castDrawer.value = { open: false, bookHash: "", characterName: "" };
  pushToast(
    `${payload.characterName} 已换声并重算 ${payload.affectedSegments.length} 句，点击章节即可试听`,
    "ok",
  );
  await loadBooks(true);
  if (expandedBookHash.value === targetHash) {
    await loadChapters(targetHash, true);
  }
  await refreshTasks();
}

async function refreshAll(): Promise<void> {
  if (refreshing.value) {
    return;
  }
  refreshing.value = true;
  try {
    await Promise.all([loadBooks(), refreshMetrics()]);
    if (expandedBookHash.value) {
      await loadChapters(expandedBookHash.value);
    }
    pushToast("书架与队列状态已刷新", "ok");
  } finally {
    refreshing.value = false;
  }
}

async function toggleQueue(): Promise<void> {
  if (queueBusy.value) {
    return;
  }
  queueBusy.value = true;
  try {
    const state = paused.value
      ? await api.studio.resumeQueue()
      : await api.studio.pauseQueue();
    pushToast(state.paused ? "全局队列已暂停" : "全局队列已恢复", "ok");
    await refreshMetrics();
  } catch (error) {
    pushToast(
      `${paused.value ? "恢复" : "暂停"}队列失败：${failureText(error)}`,
      "err",
    );
  } finally {
    queueBusy.value = false;
  }
}

function clearConflict(): void {
  conflictNotice.value = "";
  conflictBookHash.value = "";
  conflictContentDigest.value = "";
}

function showConflict(bookHash: string, contentDigest = ""): void {
  conflictNotice.value = CONFLICT_TEXT;
  conflictBookHash.value = bookHash;
  conflictContentDigest.value = contentDigest;
}

async function pauseQueueForConflict(): Promise<void> {
  if (pausingQueue.value) {
    return;
  }
  pausingQueue.value = true;
  try {
    await api.studio.pauseQueue();
    await refreshMetrics();
    pushToast("已暂停合成队列，请重新尝试删除", "ok");
    clearConflict();
  } catch (error) {
    pushToast(`暂停队列失败：${failureText(error)}`, "err");
  } finally {
    pausingQueue.value = false;
  }
}

function requestDeleteBook(book: BookSummary): void {
  if (busyAction.value.startsWith("delete-book:")) {
    return;
  }
  deleteTarget.value = book;
  deleteCast.value = false;
  deleteError.value = "";
  clearConflict();
}

function closeDeleteModal(): void {
  if (busyAction.value.startsWith("delete-book:")) {
    return;
  }
  deleteTarget.value = null;
  deleteCast.value = false;
  deleteError.value = "";
  clearConflict();
}

async function deleteBook(book: BookSummary, withCast: boolean): Promise<void> {
  const key = `delete-book:${book.bookHash}`;
  if (busyAction.value === key) {
    return;
  }
  busyAction.value = key;
  deleteError.value = "";
  clearConflict();
  try {
    const result = await api.desktop.deleteBook(book.bookHash, withCast);
    if (expandedBookHash.value === book.bookHash) {
      expandedBookHash.value = "";
    }
    const rest = { ...chaptersByBook.value };
    delete rest[book.bookHash];
    chaptersByBook.value = rest;
    const exportMap = { ...exportTaskByBook.value };
    delete exportMap[book.bookHash];
    exportTaskByBook.value = exportMap;
    deleteTarget.value = null;
    deleteCast.value = false;
    clearConflict();
    pushToast(
      `已删除《${book.bookTitle || book.bookUrl}》，释放 ${formatBytes(
        result.freedBytes,
      )}`,
      "ok",
    );
    await refreshBooks(true);
  } catch (error) {
    if (isConflict(error)) {
      showConflict(book.bookHash);
    } else {
      deleteError.value = failureText(error);
      pushToast(`删除整本失败：${failureText(error)}`, "err");
    }
  } finally {
    busyAction.value = "";
  }
}

function confirmDeleteBook(): void {
  const book = deleteTarget.value;
  if (!book) {
    return;
  }
  void deleteBook(book, deleteCast.value);
}

function dismissExport(bookHash: string): void {
  const next = { ...exportTaskByBook.value };
  delete next[bookHash];
  exportTaskByBook.value = next;
}

async function cancelExport(book: BookSummary): Promise<void> {
  const task = exportTaskFor(book.bookHash);
  if (!task || cancellingExportId.value) {
    return;
  }
  cancellingExportId.value = task.task_id;
  try {
    await api.desktop.cancelTask(task.task_id);
    await refreshTasks();
    pushToast("已取消导出任务", "ok");
  } catch (error) {
    pushToast(`取消导出失败：${failureText(error)}`, "err");
  } finally {
    cancellingExportId.value = "";
  }
}

async function openExportFolder(task: DesktopTask | undefined): Promise<void> {
  const path = exportOutputPath(task);
  if (!path) {
    return;
  }
  const opened = await bridge.openInExplorer(String(path));
  if (!opened) {
    pushToast("无法打开所在文件夹", "err");
  }
}

function isChapterSelected(contentDigest: string): boolean {
  return exportSelected.value.includes(contentDigest);
}

function toggleChapterSelection(contentDigest: string): void {
  exportSelected.value = isChapterSelected(contentDigest)
    ? exportSelected.value.filter((item) => item !== contentDigest)
    : [...exportSelected.value, contentDigest];
}

function selectAllChapters(): void {
  exportSelected.value = exportChapters.value.map(
    (chapter) => chapter.contentDigest,
  );
}

function clearChapterSelection(): void {
  exportSelected.value = [];
}

async function openExportDialog(
  book: BookSummary,
  format: "mp3" | "m4b",
): Promise<void> {
  exportTarget.value = book;
  exportForm.value = {
    format,
    title: book.bookTitle || "",
    author: "",
    coverPath: "",
    chapterGapMs: 0,
  };
  exportChapters.value = [];
  exportSelected.value = [];
  exportChaptersError.value = "";
  exportChaptersLoading.value = true;
  try {
    const response = await api.studio.getBookChapters(book.bookHash);
    const ready = (response.chapters ?? []).filter(
      (chapter) => chapter.status === "ready",
    );
    exportChapters.value = ready;
    exportSelected.value = ready.map((chapter) => chapter.contentDigest);
  } catch (error) {
    exportChaptersError.value = `读取章节失败：${failureText(error)}`;
  } finally {
    exportChaptersLoading.value = false;
  }
}

function closeExportDialog(): void {
  if (exportBusy.value) {
    return;
  }
  exportTarget.value = null;
}

function onExportKeydown(event: KeyboardEvent): void {
  if (event.key === "Escape") {
    closeExportDialog();
  }
}

async function pickCoverImage(): Promise<void> {
  const picked = await bridge.pickFile("选择封面图片", [
    "图片文件 (*.png;*.jpg;*.jpeg;*.webp)",
    "All files (*.*)",
  ]);
  if (picked) {
    exportForm.value.coverPath = picked;
  }
}

async function confirmExport(): Promise<void> {
  const book = exportTarget.value;
  if (!book || exportBusy.value) {
    return;
  }
  if (!exportSelected.value.length) {
    pushToast("请至少勾选一个章节", "warn");
    return;
  }
  const format = exportForm.value.format;
  exportBusy.value = true;
  try {
    const task = await api.desktop.exportBook(book.bookHash, {
      format,
      contentDigests: exportSelected.value,
      title: exportForm.value.title.trim(),
      author: exportForm.value.author.trim(),
      coverPath: exportForm.value.coverPath.trim(),
      chapterGapMs: exportForm.value.chapterGapMs,
    });
    exportTaskByBook.value = {
      ...exportTaskByBook.value,
      [book.bookHash]: task.task_id,
    };
    if (expandedBookHash.value !== book.bookHash) {
      expandedBookHash.value = book.bookHash;
    }
    exportTarget.value = null;
    pushToast(
      `${format.toUpperCase()} 导出任务已创建（${task.task_id}）`,
      "ok",
    );
    await refreshTasks();
  } catch (error) {
    pushToast(`${format.toUpperCase()} 导出失败：${failureText(error)}`, "err");
  } finally {
    exportBusy.value = false;
  }
}

watch(exportTarget, (target) => {
  if (typeof window === "undefined") {
    return;
  }
  if (target) {
    window.addEventListener("keydown", onExportKeydown);
  } else {
    window.removeEventListener("keydown", onExportKeydown);
  }
});

let autoRefreshTimer: ReturnType<typeof setTimeout> | null = null;

function clearAutoRefreshTimer(): void {
  if (autoRefreshTimer !== null) {
    clearTimeout(autoRefreshTimer);
    autoRefreshTimer = null;
  }
}

function scheduleAutoRefresh(): void {
  clearAutoRefreshTimer();
  autoRefreshTimer = setTimeout(() => {
    autoRefreshTimer = null;
    if (!isActive.value) {
      return;
    }
    void loadBooks(true);
    if (expandedBookHash.value) {
      void loadChapters(expandedBookHash.value, true);
    }
  }, 1600);
}

const metricsSignature = computed(() => {
  const metrics = appStore.metrics;
  if (!metrics) {
    return "";
  }
  const chapter = metrics.active_chapter;
  const chapterPart = chapter
    ? [
        chapter.bookHash,
        chapter.contentDigest,
        chapter.completedSegments,
        chapter.status,
      ].join("|")
    : "";
  const queuePart = Object.entries(metrics.queue ?? {})
    .sort(([left], [right]) => left.localeCompare(right))
    .map(([key, value]) => `${key}:${value}`)
    .join(",");
  return `${chapterPart}::${metrics.active_slots}::${queuePart}`;
});

watch(metricsSignature, (next, previous) => {
  if (!isActive.value || !previous || next === previous) {
    return;
  }
  scheduleAutoRefresh();
});

function openProofing(book: BookSummary, chapter: ChapterStatus): void {
  jumpToProofing(book.bookHash, chapter.contentDigest);
}

async function retryChapter(
  book: BookSummary,
  chapter: ChapterStatus,
): Promise<void> {
  const key = `retry:${chapter.contentDigest}`;
  if (busyAction.value === key) {
    return;
  }
  busyAction.value = key;
  try {
    await api.studio.retryChapter(book.bookHash, chapter.contentDigest);
    pushToast(`已重新入队：${chapter.chapterTitle || chapter.chapterUrl}`, "ok");
    await Promise.all([loadChapters(book.bookHash), loadBooks(true)]);
  } catch (error) {
    pushToast(`重试失败：${failureText(error)}`, "err");
  } finally {
    busyAction.value = "";
  }
}

async function deletePack(
  book: BookSummary,
  chapter: ChapterStatus,
): Promise<void> {
  const key = `delete-pack:${chapter.contentDigest}`;
  if (busyAction.value === key) {
    return;
  }
  busyAction.value = key;
  clearConflict();
  try {
    const result = await api.desktop.deletePack(
      book.bookHash,
      chapter.contentDigest,
    );
    pushToast(
      `已删除音频包，释放 ${formatBytes(result.freedBytes)}`,
      "ok",
    );
    await Promise.all([loadChapters(book.bookHash, true), loadBooks(true)]);
  } catch (error) {
    if (isConflict(error)) {
      showConflict(book.bookHash, chapter.contentDigest);
    } else {
      pushToast(`删除音频包失败：${failureText(error)}`, "err");
    }
  } finally {
    busyAction.value = "";
  }
}

async function revealImportedBook(): Promise<void> {
  const targetHash = props.lastImportedBookHash;
  if (!targetHash) {
    return;
  }
  expandedBookHash.value = targetHash;
  await loadChapters(targetHash, true);
}

watch(
  () => props.refreshTick,
  async () => {
    await loadBooks();
    await revealImportedBook();
  },
);

onActivated(() => {
  isActive.value = true;
  if (exportTarget.value !== null) {
    window.addEventListener("keydown", onExportKeydown);
  }
  void loadBooks(true);
  if (expandedBookHash.value) {
    void loadChapters(expandedBookHash.value, true);
  }
});

onDeactivated(() => {
  isActive.value = false;
  clearAutoRefreshTimer();
  if (exportBusy.value) {
    window.removeEventListener("keydown", onExportKeydown);
  } else {
    closeExportDialog();
  }
});

onMounted(() => {
  void (async () => {
    await Promise.all([loadBooks(), refreshMetrics()]);
    await revealImportedBook();
    loading.value = false;
  })();
});

onBeforeUnmount(() => {
  clearAutoRefreshTimer();
  window.removeEventListener("keydown", onExportKeydown);
});
</script>

<template>
  <section class="flex h-full min-h-0 flex-col bg-ink-bg text-ink-text">
    <header class="border-b border-ink-line bg-ink-surface px-4 py-3">
      <div class="flex flex-wrap items-center gap-3">
        <div class="min-w-0">
          <h2 class="text-base font-semibold">书架与合成队列</h2>
          <p class="font-mono-num mt-0.5 text-[11px] text-ink-secondary">
            {{ books.length }} 本 · 就绪 {{ totalReady }} / {{ totalChapters }} 章
          </p>
        </div>
        <div class="ml-auto flex flex-wrap items-center gap-2">
          <input
            v-model="searchQuery"
            type="search"
            class="ink-input w-[210px] py-1.5 text-xs"
            placeholder="搜索书名或来源地址"
            aria-label="搜索书目"
          />
          <button
            type="button"
            class="ink-btn px-2.5 py-1.5 text-xs"
            @click="emit('openImport')"
          >
            + 导入本地小说（TXT / EPUB）
          </button>
          <button
            type="button"
            class="ink-btn px-2.5 py-1.5 text-xs"
            :disabled="queueBusy"
            :title="paused ? '恢复全局合成队列' : '暂停全局合成队列'"
            @click="toggleQueue"
          >
            <span
              class="mr-1 inline-block h-1.5 w-1.5 rounded-full"
              :class="paused ? 'bg-ink-warn' : 'bg-ink-ok'"
              aria-hidden="true"
            ></span>
            {{ paused ? "恢复队列" : "暂停队列" }}
          </button>
          <span
            v-if="systemHeld && !paused"
            class="rounded-full border border-ink-line bg-ink-chip px-2 py-1 text-[10px] text-ink-secondary"
            title="独占任务运行中，合成队列已自动挂起"
          >
            独占任务运行中，队列已自动挂起
          </span>
          <button
            type="button"
            class="ink-btn px-2.5 py-1.5 text-xs"
            :disabled="refreshing"
            @click="refreshAll"
          >
            {{ refreshing ? "刷新中…" : "刷新" }}
          </button>
        </div>
      </div>
    </header>

    <div class="min-h-0 flex-1 overflow-y-auto px-4 py-4">
      <p
        v-if="loading"
        class="py-16 text-center text-sm text-ink-secondary"
      >
        正在读取书架…
      </p>

      <div
        v-else-if="!books.length"
        class="ink-card flex flex-col items-center justify-center px-6 py-20 text-center"
      >
        <p class="text-lg font-semibold">书架尚空</p>
        <p class="mt-2 max-w-md text-sm leading-relaxed text-ink-secondary">
          导入一部本地小说，或在手机端推送章节，第一段声音会在这里开始排队。
        </p>
        <button
          type="button"
          class="ink-btn mt-5 px-3 py-1.5 text-xs"
          @click="emit('openImport')"
        >
          + 导入本地小说（TXT / EPUB）
        </button>
      </div>

      <div v-else class="flex flex-col gap-3">
        <p
          v-if="!filteredBooks.length"
          class="py-16 text-center text-sm text-ink-secondary"
        >
          没有匹配「{{ searchQuery }}」的书目。
        </p>

        <article
          v-for="book in filteredBooks"
          :key="book.bookHash"
          class="ink-card overflow-hidden"
        >
          <div class="p-4">
            <div class="flex flex-wrap items-start gap-3">
              <div class="min-w-0 flex-1">
                <div class="flex flex-wrap items-center gap-2">
                  <h3
                    class="min-w-0 max-w-full truncate text-base font-semibold"
                    :title="book.bookTitle || book.bookUrl"
                  >
                    {{ book.bookTitle || book.bookUrl }}
                  </h3>
                  <span
                    class="shrink-0 rounded-full border border-ink-line bg-ink-chip px-2 py-0.5 text-[10px] text-ink-secondary"
                  >
                    {{ isLocalBook(book) ? "本地导入" : "手机推送" }}
                  </span>
                  <span
                    v-if="book.warnCount > 0"
                    class="font-mono-num shrink-0 rounded-full border border-ink-line px-2 py-0.5 text-[10px] text-ink-warn"
                    :title="`${book.warnCount} 句存在质量告警`"
                  >
                    告警 {{ book.warnCount }}
                  </span>
                </div>
                <p
                  class="font-mono-num mt-1 truncate text-[11px] text-ink-tertiary"
                  :title="book.bookUrl"
                >
                  {{ book.bookUrl }}
                </p>
              </div>

              <div class="flex shrink-0 flex-wrap items-center gap-1.5">
                <button
                  type="button"
                  class="ink-btn px-2.5 py-1 text-xs"
                  @click="toggleChapters(book)"
                >
                  {{
                    expandedBookHash === book.bookHash ? "收起" : "展开章节"
                  }}
                </button>
                <button
                  type="button"
                  class="ink-btn px-2.5 py-1 text-xs"
                  @click="jumpToCast(book.bookHash)"
                >
                  卡司词典
                </button>
                <button
                  type="button"
                  class="ink-btn px-2.5 py-1 text-xs"
                  title="按需读取本书卡司，选择角色后换声并重算"
                  @click="openCastPicker(book)"
                >
                  <ArrowLeftRight
                    :size="13"
                    :stroke-width="1.75"
                    aria-hidden="true"
                  />
                  快速换声
                </button>
                <button
                  type="button"
                  class="ink-btn px-2.5 py-1 text-xs"
                  :disabled="busyAction === `delete-book:${book.bookHash}`"
                  @click="requestDeleteBook(book)"
                >
                  <Trash2
                    :size="13"
                    :stroke-width="1.75"
                    aria-hidden="true"
                  />
                  删除整本
                </button>
              </div>
            </div>

            <div class="mt-3 flex flex-wrap items-center gap-3">
              <div
                class="h-[2px] min-w-[140px] flex-1 overflow-hidden bg-ink-line"
                role="progressbar"
                :aria-valuenow="bookProgress(book)"
                aria-valuemin="0"
                aria-valuemax="100"
              >
                <div
                  class="h-full bg-ink-text transition-[width] duration-300"
                  :style="{ width: `${bookProgress(book)}%` }"
                ></div>
              </div>
              <span class="font-mono-num text-[11px] text-ink-secondary">
                {{ book.ready }} / {{ book.total }}
              </span>
              <span class="font-mono-num text-[11px] text-ink-tertiary">
                占用 {{ formatBytes(book.diskBytes) }}
              </span>
            </div>
          </div>

          <div
            v-if="expandedBookHash === book.bookHash"
            class="border-t border-ink-line bg-ink-subtle"
          >
            <div
              v-if="
                isExportActive(exportTaskFor(book.bookHash)) ||
                (exportStatus(exportTaskFor(book.bookHash)) === 'completed' &&
                  Boolean(exportOutputPath(exportTaskFor(book.bookHash)))) ||
                exportStatus(exportTaskFor(book.bookHash)) === 'failed'
              "
              class="mx-4 mt-3 border border-ink-line bg-ink-surface px-3 py-2"
            >
              <template v-if="isExportActive(exportTaskFor(book.bookHash))">
                <div class="flex flex-wrap items-center justify-between gap-2">
                  <span class="text-xs font-medium text-ink-text">
                    正在导出音频…
                  </span>
                  <button
                    type="button"
                    class="ink-btn px-2 py-0.5 text-[11px]"
                    :disabled="
                      cancellingExportId === exportTaskByBook[book.bookHash]
                    "
                    @click="cancelExport(book)"
                  >
                    {{
                      cancellingExportId === exportTaskByBook[book.bookHash]
                        ? "取消中…"
                        : "取消"
                    }}
                  </button>
                </div>
                <div
                  class="mt-2 h-[2px] w-full overflow-hidden bg-ink-line"
                  role="progressbar"
                  :aria-valuenow="exportProgress(exportTaskFor(book.bookHash))"
                  aria-valuemin="0"
                  aria-valuemax="100"
                >
                  <div
                    class="h-full bg-ink-text transition-[width] duration-300"
                    :style="{
                      width: `${exportProgress(
                        exportTaskFor(book.bookHash),
                      )}%`,
                    }"
                  ></div>
                </div>
                <div class="mt-1.5 flex flex-wrap items-center gap-2">
                  <span class="font-mono-num text-[11px] text-ink-secondary">
                    {{ exportCurrent(exportTaskFor(book.bookHash)) }} /
                    {{ exportTotal(exportTaskFor(book.bookHash)) }}
                  </span>
                  <span
                    class="min-w-0 flex-1 truncate text-[11px] text-ink-secondary"
                    :title="exportMessage(exportTaskFor(book.bookHash))"
                  >
                    {{ exportMessage(exportTaskFor(book.bookHash)) }}
                  </span>
                </div>
              </template>

              <div
                v-else-if="
                  exportStatus(exportTaskFor(book.bookHash)) === 'completed'
                "
                class="flex flex-wrap items-center gap-2"
              >
                <span
                  class="font-mono-num min-w-0 flex-1 truncate text-[11px] text-ink-text"
                  :title="exportOutputPath(exportTaskFor(book.bookHash))"
                >
                  {{ exportFileName(exportTaskFor(book.bookHash)) }}
                </span>
                <span class="font-mono-num shrink-0 text-[11px] text-ink-secondary">
                  {{ formatBytes(exportSizeBytes(exportTaskFor(book.bookHash))) }}
                </span>
                <button
                  type="button"
                  class="ink-btn shrink-0 px-2 py-0.5 text-[11px]"
                  @click="openExportFolder(exportTaskFor(book.bookHash))"
                >
                  打开所在文件夹
                </button>
                <button
                  type="button"
                  class="ink-btn shrink-0 px-2 py-0.5 text-[11px]"
                  @click="dismissExport(book.bookHash)"
                >
                  关闭
                </button>
              </div>

              <div
                v-else
                class="flex flex-wrap items-center gap-2"
              >
                <span
                  class="min-w-0 flex-1 whitespace-pre-wrap break-all text-[11px] leading-relaxed text-ink-err"
                >
                  {{
                    exportErrorMessage(exportTaskFor(book.bookHash)) ||
                    "导出失败"
                  }}
                </span>
                <button
                  type="button"
                  class="ink-btn shrink-0 px-2 py-0.5 text-[11px]"
                  @click="dismissExport(book.bookHash)"
                >
                  关闭
                </button>
              </div>
            </div>

            <div
              v-if="
                conflictNotice &&
                conflictBookHash === book.bookHash &&
                conflictContentDigest
              "
              class="mx-4 mt-3 flex flex-wrap items-center gap-2 border border-ink-warn bg-ink-surface px-3 py-2 text-[11px] text-ink-warn"
            >
              <span class="min-w-0 flex-1 leading-relaxed">
                {{ conflictNotice }}
              </span>
              <button
                type="button"
                class="ink-btn shrink-0 px-2 py-0.5 text-[11px]"
                :disabled="pausingQueue"
                @click="pauseQueueForConflict"
              >
                {{ pausingQueue ? "暂停中…" : "一键暂停队列" }}
              </button>
            </div>

            <div class="flex flex-wrap items-center gap-2 px-4 pb-1 pt-3">
              <span class="font-mono-num text-[11px] text-ink-secondary">
                章节 {{ chaptersOf(book).length }} · 已就绪 {{ book.ready }}
              </span>
              <div class="ml-auto flex flex-wrap items-center gap-1.5">
                <button
                  type="button"
                  class="ink-btn px-2.5 py-1 text-xs"
                  :disabled="exportBusy"
                  @click="openExportDialog(book, 'mp3')"
                >
                  <Download
                    :size="13"
                    :stroke-width="1.75"
                    aria-hidden="true"
                  />
                  导出 MP3
                </button>
                <button
                  type="button"
                  class="ink-btn px-2.5 py-1 text-xs"
                  :disabled="exportBusy"
                  @click="openExportDialog(book, 'm4b')"
                >
                  <Download
                    :size="13"
                    :stroke-width="1.75"
                    aria-hidden="true"
                  />
                  导出 M4B
                </button>
              </div>
            </div>

            <div class="px-4 pb-4 pt-1">
              <p
                v-if="chaptersLoadingFor === book.bookHash"
                class="py-6 text-center text-xs text-ink-secondary"
              >
                正在读取章节…
              </p>
              <p
                v-else-if="!chaptersOf(book).length"
                class="py-6 text-center text-xs text-ink-secondary"
              >
                这本书还没有章节记录。
              </p>
              <div v-else class="overflow-x-auto">
                <table class="w-full min-w-[720px] border-collapse text-left">
                  <thead>
                    <tr class="border-b border-ink-line text-[11px] text-ink-secondary">
                      <th class="py-2 pr-3 font-normal">#</th>
                      <th class="py-2 pr-3 font-normal">章节名</th>
                      <th class="py-2 pr-3 font-normal">状态</th>
                      <th class="py-2 pr-3 font-normal">进度</th>
                      <th class="py-2 pr-3 font-normal">告警</th>
                      <th class="py-2 text-right font-normal">操作</th>
                    </tr>
                  </thead>
                  <tbody>
                    <tr
                      v-for="chapter in chaptersOf(book)"
                      :key="chapter.contentDigest"
                      class="border-b border-ink-line align-middle last:border-b-0"
                    >
                      <td class="font-mono-num py-2 pr-3 text-[11px] text-ink-secondary">
                        {{ String(chapter.chapterIndex).padStart(2, "0") }}
                      </td>
                      <td class="max-w-[260px] py-2 pr-3">
                        <span
                          class="block truncate text-sm font-medium"
                          :title="chapter.chapterTitle || chapter.chapterUrl"
                        >
                          {{ chapter.chapterTitle || chapter.chapterUrl }}
                        </span>
                      </td>
                      <td class="py-2 pr-3">
                        <span class="inline-flex items-center gap-1.5 text-xs">
                          <span
                            class="inline-block h-1.5 w-1.5 shrink-0 rounded-full"
                            :class="statusMeta(chapter.status).dot"
                            aria-hidden="true"
                          ></span>
                          {{ statusMeta(chapter.status).label }}
                        </span>
                      </td>
                      <td class="py-2 pr-3 whitespace-nowrap">
                        <span class="font-mono-num text-[11px]">
                          {{ chapter.completedSegments }}/{{ chapter.totalSegments }}
                        </span>
                        <span class="font-mono-num ml-1 text-[11px] text-ink-tertiary">
                          {{ chapterPercent(chapter) }}%
                        </span>
                      </td>
                      <td class="py-2 pr-3">
                        <span
                          v-if="chapter.warnCount > 0"
                          class="font-mono-num rounded-full border border-ink-line px-1.5 py-0.5 text-[10px] text-ink-warn"
                        >
                          {{ chapter.warnCount }}
                        </span>
                        <span v-else class="text-xs text-ink-tertiary">—</span>
                      </td>
                      <td class="py-2">
                        <div class="flex flex-wrap items-center justify-end gap-1.5">
                          <button
                            v-if="chapter.status === 'ready'"
                            type="button"
                            class="ink-btn px-2 py-1 text-xs"
                            @click="openProofing(book, chapter)"
                          >
                            精修台
                          </button>
                          <button
                            type="button"
                            class="ink-btn px-2 py-1 text-xs"
                            :disabled="
                              busyAction === `retry:${chapter.contentDigest}`
                            "
                            @click="retryChapter(book, chapter)"
                          >
                            重试
                          </button>
                          <button
                            type="button"
                            class="ink-btn px-2 py-1 text-xs"
                            :disabled="
                              busyAction ===
                              `delete-pack:${chapter.contentDigest}`
                            "
                            @click="deletePack(book, chapter)"
                          >
                            删除包
                          </button>
                        </div>
                      </td>
                    </tr>
                  </tbody>
                </table>
              </div>
            </div>
          </div>
        </article>
      </div>
    </div>

    <div
      v-if="exportTarget"
      class="studio-modal-backdrop fixed inset-0 z-50 flex items-center justify-center p-4"
      role="dialog"
      aria-modal="true"
      aria-labelledby="export-dialog-title"
      @click.self="closeExportDialog"
    >
      <div
        class="studio-modal-card flex max-h-[calc(100vh-2rem)] w-full max-w-2xl flex-col overflow-hidden rounded-2xl"
      >
        <header
          class="flex items-start justify-between gap-3 border-b border-ink-line px-5 py-4"
        >
          <div class="min-w-0">
            <h2
              id="export-dialog-title"
              class="flex items-center gap-2 text-base font-semibold"
            >
              <Download
                :size="16"
                :stroke-width="1.75"
                aria-hidden="true"
              />
              导出音频
            </h2>
            <p
              class="mt-1 truncate text-[11px] text-ink-tertiary"
              :title="exportTarget.bookTitle || exportTarget.bookUrl"
            >
              {{ exportTarget.bookTitle || exportTarget.bookUrl }}
            </p>
          </div>
          <button
            type="button"
            class="ink-btn shrink-0 px-2 py-1 text-xs"
            aria-label="关闭导出设置"
            :disabled="exportBusy"
            @click="closeExportDialog"
          >
            <X :size="14" :stroke-width="1.75" aria-hidden="true" />
          </button>
        </header>

        <div
          class="flex min-h-0 flex-1 flex-col gap-4 overflow-y-auto px-5 py-4"
        >
          <div class="flex flex-wrap items-center gap-2">
            <span class="text-xs font-medium text-ink-secondary">
              导出格式
            </span>
            <div
              class="inline-flex items-center gap-0.5 rounded-lg border border-ink-line bg-ink-surface-subtle p-0.5"
            >
              <button
                v-for="item in EXPORT_FORMATS"
                :key="item.value"
                type="button"
                class="rounded-md px-3 py-1 text-xs transition-colors"
                :class="
                  exportForm.format === item.value
                    ? 'bg-ink-surface font-medium text-ink-text shadow-sm'
                    : 'text-ink-secondary hover:text-ink-text'
                "
                :aria-pressed="exportForm.format === item.value"
                @click="exportForm.format = item.value"
              >
                {{ item.label }}
              </button>
            </div>
          </div>

          <div class="grid gap-3 sm:grid-cols-2">
            <label class="flex flex-col gap-1">
              <span class="text-xs font-medium text-ink-secondary">书名</span>
              <input
                v-model="exportForm.title"
                type="text"
                class="ink-input py-1.5 text-xs"
                placeholder="默认使用当前书名"
              />
            </label>
            <label class="flex flex-col gap-1">
              <span class="text-xs font-medium text-ink-secondary">作者</span>
              <input
                v-model="exportForm.author"
                type="text"
                class="ink-input py-1.5 text-xs"
                placeholder="可选，默认留空"
              />
            </label>
          </div>

          <div class="flex flex-col gap-1">
            <span class="text-xs font-medium text-ink-secondary">
              封面图路径
            </span>
            <div class="flex items-center gap-1.5">
              <input
                v-model="exportForm.coverPath"
                type="text"
                class="ink-input py-1.5 text-xs"
                placeholder="可选择 PNG / JPG 封面"
              />
              <button
                type="button"
                class="ink-btn shrink-0 px-2.5 py-1.5 text-xs"
                @click="pickCoverImage"
              >
                <Image
                  :size="13"
                  :stroke-width="1.75"
                  aria-hidden="true"
                />
                选择图片
              </button>
            </div>
          </div>

          <StudioSlider
            v-model="exportForm.chapterGapMs"
            label="章间停顿"
            unit="ms"
            :min="0"
            :max="5000"
            :step="100"
          />

          <div class="flex flex-col gap-2">
            <div class="flex flex-wrap items-center justify-between gap-2">
              <span class="text-xs font-medium text-ink-secondary">
                导出章节
                <span class="font-mono-num ml-1 text-ink-tertiary">
                  {{ exportSelected.length }} / {{ exportChapters.length }}
                </span>
              </span>
              <div class="flex items-center gap-1.5">
                <button
                  type="button"
                  class="ink-btn px-2 py-0.5 text-[11px]"
                  :disabled="!exportChapters.length"
                  @click="selectAllChapters"
                >
                  <ListChecks
                    :size="12"
                    :stroke-width="1.75"
                    aria-hidden="true"
                  />
                  全选
                </button>
                <button
                  type="button"
                  class="ink-btn px-2 py-0.5 text-[11px]"
                  :disabled="!exportSelected.length"
                  @click="clearChapterSelection"
                >
                  清空
                </button>
              </div>
            </div>

            <p
              v-if="exportChaptersLoading"
              class="py-6 text-center text-xs text-ink-secondary"
            >
              正在读取章节…
            </p>
            <p
              v-else-if="exportChaptersError"
              class="py-6 text-center text-xs text-ink-err"
            >
              {{ exportChaptersError }}
            </p>
            <p
              v-else-if="!exportChapters.length"
              class="py-6 text-center text-xs text-ink-secondary"
            >
              这本书还没有已就绪的章节。
            </p>
            <div
              v-else
              class="max-h-[220px] overflow-y-auto rounded-xl border border-ink-line"
            >
              <label
                v-for="chapter in exportChapters"
                :key="chapter.contentDigest"
                class="flex cursor-pointer items-center gap-2 border-b border-ink-line px-3 py-2 last:border-b-0"
              >
                <input
                  type="checkbox"
                  class="h-3.5 w-3.5 shrink-0 accent-[var(--studio-accent)]"
                  :checked="isChapterSelected(chapter.contentDigest)"
                  @change="toggleChapterSelection(chapter.contentDigest)"
                />
                <span
                  class="font-mono-num shrink-0 text-[11px] text-ink-tertiary"
                >
                  {{ String(chapter.chapterIndex).padStart(2, "0") }}
                </span>
                <span class="min-w-0 flex-1 truncate text-xs font-medium">
                  {{ chapter.chapterTitle || chapter.chapterUrl }}
                </span>
                <span
                  class="font-mono-num shrink-0 text-[10px] text-ink-tertiary"
                >
                  {{ chapter.totalSegments }} 段
                </span>
              </label>
            </div>
          </div>
        </div>

        <footer
          class="flex flex-wrap items-center justify-end gap-2 border-t border-ink-line px-5 py-3"
        >
          <button
            type="button"
            class="ink-btn px-2.5 py-1 text-xs"
            :disabled="exportBusy"
            @click="closeExportDialog"
          >
            取消
          </button>
          <button
            type="button"
            class="ink-btn ink-btn-solid px-2.5 py-1 text-xs"
            :disabled="
              exportBusy || exportChaptersLoading || !exportSelected.length
            "
            @click="confirmExport"
          >
            <LoaderCircle
              v-if="exportBusy"
              class="icon-spin"
              :size="13"
              :stroke-width="1.75"
              aria-hidden="true"
            />
            <Download
              v-else
              :size="13"
              :stroke-width="1.75"
              aria-hidden="true"
            />
            {{ exportBusy ? "提交中…" : "确认导出" }}
          </button>
        </footer>
      </div>
    </div>

    <div
      v-if="castPicker"
      class="studio-modal-backdrop fixed inset-0 z-50 flex items-center justify-center p-4"
      role="dialog"
      aria-modal="true"
      aria-labelledby="cast-picker-title"
      @click.self="closeCastPicker"
    >
      <div class="studio-modal-card w-full max-w-md rounded-2xl p-5">
        <div class="flex items-start justify-between gap-3">
          <div class="min-w-0">
            <h2 id="cast-picker-title" class="text-base font-semibold">
              快速换声
            </h2>
            <p
              class="mt-0.5 truncate text-[11px] text-ink-secondary"
              :title="castPicker.book.bookTitle || castPicker.book.bookUrl"
            >
              {{ castPicker.book.bookTitle || castPicker.book.bookUrl }}
            </p>
          </div>
          <button
            type="button"
            class="ink-btn shrink-0 px-2 py-1 text-xs"
            aria-label="关闭快速换声"
            @click="closeCastPicker"
          >
            <X :size="14" :stroke-width="1.75" aria-hidden="true" />
          </button>
        </div>

        <p
          v-if="castPicker.loading"
          class="flex items-center justify-center gap-2 py-8 text-xs text-ink-secondary"
        >
          <LoaderCircle
            class="icon-spin"
            :size="14"
            :stroke-width="1.75"
            aria-hidden="true"
          />
          正在读取本书卡司…
        </p>
        <p
          v-else-if="castPicker.error"
          class="py-8 text-center text-xs text-ink-err"
        >
          {{ castPicker.error }}
        </p>
        <p
          v-else-if="!castPicker.entries.length"
          class="py-8 text-center text-xs leading-relaxed text-ink-secondary"
        >
          本书暂无卡司记录。先生成章节或在卡司词典中补充角色后再试。
        </p>
        <div
          v-else
          class="mt-3 max-h-[320px] overflow-y-auto rounded-xl border border-ink-line"
        >
          <div
            v-for="entry in castPicker.entries"
            :key="entry.name"
            class="flex items-center gap-2 border-b border-ink-line px-3 py-2 last:border-b-0"
          >
            <div class="min-w-0 flex-1">
              <p class="truncate text-xs font-medium">{{ entry.name }}</p>
              <p class="mt-0.5 truncate text-[10px] text-ink-tertiary">
                {{ entry.voiceName || entry.voice_id || "沿用默认" }}
              </p>
            </div>
            <span
              class="font-mono-num shrink-0 text-[10px] text-ink-tertiary"
              :title="`全书 ${entry.lineCount} 句`"
            >
              {{ entry.lineCount }} 句
            </span>
            <button
              type="button"
              class="ink-btn shrink-0 px-2.5 py-1 text-xs"
              @click="pickCastCharacter(entry)"
            >
              换声
            </button>
          </div>
        </div>

        <div class="mt-4 flex items-center justify-end">
          <button
            type="button"
            class="ink-btn px-2.5 py-1 text-xs"
            @click="closeCastPicker"
          >
            关闭
          </button>
        </div>
      </div>
    </div>

    <div
      v-if="deleteTarget"
      class="studio-modal-backdrop fixed inset-0 z-50 flex items-center justify-center p-4"
      role="dialog"
      aria-modal="true"
      aria-labelledby="delete-book-title"
      @click.self="closeDeleteModal"
    >
      <div class="studio-modal-card w-full max-w-sm rounded-2xl p-5">
        <div class="flex items-start justify-between gap-3">
          <h2 id="delete-book-title" class="text-base font-semibold">
            删除整本
          </h2>
          <button
            type="button"
            class="ink-btn shrink-0 px-2 py-1 text-xs"
            aria-label="关闭删除确认"
            :disabled="
              busyAction === `delete-book:${deleteTarget.bookHash}`
            "
            @click="closeDeleteModal"
          >
            <X :size="14" :stroke-width="1.75" aria-hidden="true" />
          </button>
        </div>
        <p class="mt-2 text-xs leading-relaxed text-ink-secondary">
          将删除
          <span class="font-medium text-ink-text">{{
            deleteTarget.bookTitle || deleteTarget.bookUrl
          }}</span>
          的全部章节音频与缓存，释放
          <span class="font-mono-num text-ink-text">{{
            formatBytes(deleteTarget.diskBytes)
          }}</span>。
        </p>

        <label
          class="mt-3 flex items-start gap-2 border border-ink-line bg-ink-subtle px-2.5 py-2 text-[11px] leading-relaxed text-ink-secondary"
        >
          <input
            v-model="deleteCast"
            type="checkbox"
            class="mt-0.5 shrink-0 accent-[var(--ink-text)]"
          />
          <span>
            同时清理本书角色卡司表（保留多音字外的配音绑定将一并移除）
          </span>
        </label>

        <div
          v-if="
            conflictNotice &&
            conflictBookHash === deleteTarget.bookHash &&
            !conflictContentDigest
          "
          class="mt-3 flex flex-wrap items-center gap-2 border border-ink-warn bg-ink-surface px-2.5 py-2 text-[11px] text-ink-warn"
        >
          <span class="min-w-0 flex-1 leading-relaxed">
            {{ conflictNotice }}
          </span>
          <button
            type="button"
            class="ink-btn shrink-0 px-2 py-0.5 text-[11px]"
            :disabled="pausingQueue"
            @click="pauseQueueForConflict"
          >
            {{ pausingQueue ? "暂停中…" : "一键暂停队列" }}
          </button>
        </div>

        <p
          v-if="deleteError"
          class="mt-3 whitespace-pre-wrap break-all text-xs text-ink-err"
        >
          {{ deleteError }}
        </p>

        <div class="mt-4 flex items-center justify-end gap-2">
          <button
            type="button"
            class="ink-btn px-2.5 py-1 text-xs"
            :disabled="busyAction === `delete-book:${deleteTarget.bookHash}`"
            @click="closeDeleteModal"
          >
            取消
          </button>
          <button
            type="button"
            class="ink-btn ink-btn-solid px-2.5 py-1 text-xs"
            :disabled="busyAction === `delete-book:${deleteTarget.bookHash}`"
            @click="confirmDeleteBook"
          >
            {{
              busyAction === `delete-book:${deleteTarget.bookHash}`
                ? "删除中…"
                : "确认删除"
            }}
          </button>
        </div>
      </div>
    </div>

    <CastVoiceDrawer
      :open="castDrawer.open"
      :book-hash="castDrawer.bookHash"
      :character-name="castDrawer.characterName"
      content-digest=""
      :voices="voices"
      @close="closeCastDrawer"
      @applied="onCastApplied"
    />
  </section>
</template>

<style scoped>
.studio-modal-backdrop {
  background: color-mix(in srgb, var(--ink-text) 35%, transparent);
}

.icon-spin {
  animation: export-spin 900ms linear infinite;
}

@keyframes export-spin {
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
