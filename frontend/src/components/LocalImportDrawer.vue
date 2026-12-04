<script setup lang="ts">
import { FolderOpen, ListPlus, RefreshCw, X } from "lucide-vue-next";
import { computed, onBeforeUnmount, ref, watch } from "vue";

import {
  api,
  bridge,
  type ImportEnqueueRequest,
  type ParsedLocalBook,
  type ParsedLocalChapter,
} from "../api/client";
import { pushToast } from "../stores/appStore";

const props = defineProps<{
  open: boolean;
}>();

const emit = defineEmits<{
  close: [];
  imported: [bookHash: string];
}>();

const parsed = ref<ParsedLocalBook | null>(null);
const bookTitle = ref("");
const chapterRegex = ref("");
const selectedPath = ref("");
const selectedFile = ref<File | null>(null);
const selectedIndexes = ref<Set<number>>(new Set());
const rangeStart = ref(1);
const rangeEnd = ref(1);
const skipReady = ref(true);
const loading = ref(false);
const importing = ref(false);
const dragActive = ref(false);
const error = ref("");
const fileInput = ref<HTMLInputElement | null>(null);

const chapters = computed<ParsedLocalChapter[]>(
  () => parsed.value?.chapters ?? [],
);

const isTxt = computed(
  () => String(parsed.value?.format ?? "").toLowerCase() === "txt",
);

const formatLabel = computed(() => {
  const book = parsed.value;
  if (!book) {
    return "";
  }
  if (isTxt.value) {
    const encoding = String(book.encoding ?? "").trim().toUpperCase();
    return encoding ? `TXT · ${encoding}` : "TXT";
  }
  return String(book.format ?? "").toUpperCase() || "EPUB";
});

const selectedCount = computed(
  () =>
    chapters.value.filter((chapter) =>
      selectedIndexes.value.has(chapter.chapterIndex),
    ).length,
);

const selectedChapters = computed(() =>
  chapters.value.filter((chapter) =>
    selectedIndexes.value.has(chapter.chapterIndex),
  ),
);

const canEnqueue = computed(
  () =>
    Boolean(parsed.value) &&
    selectedCount.value > 0 &&
    !importing.value &&
    !loading.value,
);

function isSelected(chapterIndex: number): boolean {
  return selectedIndexes.value.has(chapterIndex);
}

function hasSupportedExtension(name: string): boolean {
  return /\.(txt|epub)$/i.test(name);
}

function resetDrawer(): void {
  parsed.value = null;
  bookTitle.value = "";
  chapterRegex.value = "";
  selectedPath.value = "";
  selectedFile.value = null;
  selectedIndexes.value = new Set();
  rangeStart.value = 1;
  rangeEnd.value = 1;
  skipReady.value = true;
  loading.value = false;
  importing.value = false;
  dragActive.value = false;
  error.value = "";
  if (fileInput.value) {
    fileInput.value.value = "";
  }
}

function close(): void {
  if (importing.value) {
    return;
  }
  emit("close");
}

function onKeydown(event: KeyboardEvent): void {
  if (event.key === "Escape") {
    close();
  }
}

async function chooseFile(): Promise<void> {
  if (loading.value || importing.value) {
    return;
  }
  error.value = "";
  const picked = await bridge.pickFile("选择小说文件", [
    "小说文件 (*.txt;*.epub)",
  ]);
  if (picked) {
    selectedPath.value = picked;
    selectedFile.value = null;
    await parseSelection();
    return;
  }
  fileInput.value?.click();
}

function onFileInput(event: Event): void {
  const input = event.target as HTMLInputElement;
  const file = input.files?.[0];
  input.value = "";
  if (file) {
    acceptFile(file);
  }
}

function acceptFile(file: File): void {
  if (!hasSupportedExtension(file.name)) {
    pushToast("仅支持 .txt 或 .epub 文件", "warn");
    return;
  }
  selectedFile.value = file;
  selectedPath.value = "";
  void parseSelection();
}

function onDragOver(): void {
  dragActive.value = true;
}

function onDragLeave(): void {
  dragActive.value = false;
}

function onDrop(event: DragEvent): void {
  dragActive.value = false;
  const file = event.dataTransfer?.files?.[0];
  if (file) {
    acceptFile(file);
  }
}

async function parseSelection(regex?: string): Promise<void> {
  if (loading.value) {
    return;
  }
  if (!selectedPath.value && !selectedFile.value) {
    return;
  }
  loading.value = true;
  error.value = "";
  try {
    const pattern = (regex ?? chapterRegex.value).trim();
    const book = selectedPath.value
      ? await api.desktop.parseLocalBook({
          filePath: selectedPath.value,
          chapterRegex: pattern || undefined,
        })
      : await api.desktop.parseLocalBookFile(
          selectedFile.value as File,
          pattern || undefined,
        );
    parsed.value = book;
    bookTitle.value = book.bookTitle || "";
    const list = book.chapters ?? [];
    selectedIndexes.value = new Set(list.map((chapter) => chapter.chapterIndex));
    rangeStart.value = list.length ? 1 : 0;
    rangeEnd.value = list.length;
    if (!list.length) {
      pushToast("未解析到章节", "warn");
    }
  } catch (err) {
    parsed.value = null;
    const message = err instanceof Error ? err.message : String(err);
    error.value = message;
    pushToast(`解析失败：${message}`, "err");
  } finally {
    loading.value = false;
  }
}

function reparse(): void {
  void parseSelection(chapterRegex.value);
}

function toggleChapter(chapterIndex: number): void {
  const next = new Set(selectedIndexes.value);
  if (next.has(chapterIndex)) {
    next.delete(chapterIndex);
  } else {
    next.add(chapterIndex);
  }
  selectedIndexes.value = next;
}

function selectAll(): void {
  selectedIndexes.value = new Set(
    chapters.value.map((chapter) => chapter.chapterIndex),
  );
}

function clearSelection(): void {
  selectedIndexes.value = new Set();
}

function selectUnready(): void {
  selectedIndexes.value = new Set(
    chapters.value
      .filter((chapter) => chapter.existingStatus !== "ready")
      .map((chapter) => chapter.chapterIndex),
  );
}

function applyRange(): void {
  const list = chapters.value;
  if (!list.length) {
    return;
  }
  const total = list.length;
  const start = Math.min(
    Math.max(1, Math.trunc(Number(rangeStart.value) || 1)),
    total,
  );
  const end = Math.min(
    Math.max(start, Math.trunc(Number(rangeEnd.value) || total)),
    total,
  );
  rangeStart.value = start;
  rangeEnd.value = end;
  const next = new Set<number>();
  list.forEach((chapter, position) => {
    const ordinal = position + 1;
    if (ordinal >= start && ordinal <= end) {
      next.add(chapter.chapterIndex);
    }
  });
  selectedIndexes.value = next;
}

async function enqueue(): Promise<void> {
  const book = parsed.value;
  if (!book || importing.value || !selectedCount.value) {
    return;
  }
  importing.value = true;
  try {
    const payload: ImportEnqueueRequest = {
      bookUrl: book.bookUrl,
      bookTitle: bookTitle.value.trim() || book.bookTitle,
      bookHash: book.bookHash,
      chapters: selectedChapters.value.map((chapter) => ({
        chapterUrl: chapter.chapterUrl,
        chapterIndex: chapter.chapterIndex,
        chapterTitle: chapter.chapterTitle,
        paragraphs: chapter.paragraphs,
        contentDigest: chapter.contentDigest,
        includesTitle: chapter.includesTitle,
      })),
      skipReady: skipReady.value,
    };
    const result = await api.desktop.importEnqueue(payload);
    pushToast(
      `已入队 ${result.enqueued} 章，跳过已合成 ${result.skippedReady} 章`,
      "ok",
    );
    emit("imported", result.bookHash);
    emit("close");
  } catch (err) {
    const message = err instanceof Error ? err.message : String(err);
    pushToast(`加入合成队列失败：${message}`, "err");
  } finally {
    importing.value = false;
  }
}

watch(
  () => props.open,
  (open) => {
    if (open) {
      resetDrawer();
      window.addEventListener("keydown", onKeydown);
    } else {
      window.removeEventListener("keydown", onKeydown);
    }
  },
  { immediate: true },
);

onBeforeUnmount(() => {
  window.removeEventListener("keydown", onKeydown);
});
</script>

<template>
  <div v-if="open" class="fixed inset-0 z-40 flex justify-end">
    <div
      class="ink-import-backdrop absolute inset-0"
      aria-hidden="true"
      @click="close"
    ></div>

    <aside
      class="ink-import-panel relative flex h-full w-[480px] max-w-full flex-col rounded-l-2xl border-l border-ink-line bg-ink-surface text-ink-text"
      role="dialog"
      aria-modal="true"
      aria-labelledby="local-import-title"
    >
      <header
        class="flex h-11 shrink-0 items-center justify-between gap-2 border-b border-ink-line px-4"
      >
        <div>
          <h2 id="local-import-title" class="text-sm font-semibold">
            导入本地小说
          </h2>
          <p class="font-mono-num mt-0.5 text-[10px] text-ink-secondary">
            TXT · EPUB · 本地解析
          </p>
        </div>
        <button
          type="button"
          class="ink-btn gap-1 rounded-xl px-2.5 py-1 text-[11px]"
          :disabled="importing"
          @click="close"
        >
          <X :size="14" :stroke-width="1.75" aria-hidden="true" />
          关闭
        </button>
      </header>

      <section class="shrink-0 border-b border-ink-line p-3">
        <div
          class="flex flex-col items-center justify-center gap-1 rounded border border-dashed px-3 py-4 text-center transition-colors"
          :class="
            dragActive
              ? 'border-ink-text bg-ink-chip'
              : 'border-ink-line bg-ink-surface'
          "
          @dragover.prevent="onDragOver"
          @dragleave="onDragLeave"
          @drop.prevent="onDrop"
        >
          <p class="text-xs text-ink-secondary">
            拖拽 .txt / .epub 文件到此处
          </p>
          <p
            class="font-mono-num w-full truncate text-[10px] text-ink-tertiary"
            :title="selectedPath || selectedFile?.name || ''"
          >
            {{ selectedPath || selectedFile?.name || "尚未选择文件" }}
          </p>
        </div>

        <div class="mt-2 flex items-center gap-2">
          <button
            type="button"
            class="ink-btn rounded-xl px-2.5 py-1 text-xs"
            :disabled="loading || importing"
            @click="chooseFile"
          >
            <FolderOpen :size="14" :stroke-width="1.75" aria-hidden="true" />
            {{ loading ? "解析中…" : "选择本地文件" }}
          </button>
          <span
            v-if="parsed"
            class="font-mono-num ml-auto text-[10px] text-ink-secondary"
          >
            共 {{ parsed.totalChapters }} 章
          </span>
        </div>

        <input
          ref="fileInput"
          type="file"
          class="hidden"
          accept=".txt,.epub"
          @change="onFileInput"
        />
      </section>

      <section
        v-if="parsed"
        class="shrink-0 border-b border-ink-line px-3 py-2.5"
      >
        <div class="flex items-center gap-2">
          <input
            v-model="bookTitle"
            type="text"
            class="ink-input h-7 min-w-0 flex-1 py-0 text-xs"
            aria-label="书名"
            placeholder="书名"
          />
          <span
            class="font-mono-num shrink-0 rounded-full border border-ink-line bg-ink-chip px-2 py-0.5 text-[10px] text-ink-secondary"
          >
            {{ formatLabel }}
          </span>
        </div>

        <div class="mt-1.5 flex items-center gap-2 text-[10px] text-ink-secondary">
          <span class="font-mono-num shrink-0">
            {{ parsed.totalChapters }} 章
          </span>
          <span
            class="font-mono-num min-w-0 flex-1 truncate text-ink-tertiary"
            :title="parsed.bookUrl"
          >
            {{ parsed.bookUrl }}
          </span>
        </div>

        <div v-if="isTxt" class="mt-2 flex items-center gap-1.5">
          <input
            v-model="chapterRegex"
            type="text"
            class="ink-input font-mono-num h-7 min-w-0 flex-1 py-0 text-[11px]"
            placeholder="留空使用默认中文章节正则"
            aria-label="章节正则"
            @keyup.enter="reparse"
          />
          <button
            type="button"
            class="ink-btn shrink-0 rounded-xl px-2 py-1 text-[11px]"
            :disabled="loading"
            @click="reparse"
          >
            <RefreshCw :size="13" :stroke-width="1.75" aria-hidden="true" />
            重新解析
          </button>
        </div>
      </section>

      <section
        v-if="parsed"
        class="shrink-0 border-b border-ink-line px-3 py-2"
      >
        <div class="flex flex-wrap items-center gap-1.5">
          <button
            type="button"
            class="ink-btn px-2 py-0.5 text-[11px]"
            @click="selectAll"
          >
            全选
          </button>
          <button
            type="button"
            class="ink-btn px-2 py-0.5 text-[11px]"
            @click="clearSelection"
          >
            清空
          </button>
          <button
            type="button"
            class="ink-btn px-2 py-0.5 text-[11px]"
            @click="selectUnready"
          >
            仅选未合成
          </button>
          <label
            class="ml-auto flex items-center gap-1 text-[11px] text-ink-secondary"
          >
            <input
              v-model="skipReady"
              type="checkbox"
              class="accent-[var(--ink-text)]"
            />
            跳过已合成章节
          </label>
        </div>

        <div class="mt-1.5 flex flex-wrap items-center gap-1.5 text-[11px]">
          <span class="text-ink-secondary">第</span>
          <input
            v-model.number="rangeStart"
            type="number"
            min="1"
            :max="chapters.length"
            class="ink-input font-mono-num h-6 w-14 px-1 py-0 text-center text-[11px]"
            aria-label="起始章节"
          />
          <span class="text-ink-secondary">至</span>
          <input
            v-model.number="rangeEnd"
            type="number"
            min="1"
            :max="chapters.length"
            class="ink-input font-mono-num h-6 w-14 px-1 py-0 text-center text-[11px]"
            aria-label="结束章节"
          />
          <span class="text-ink-secondary">章</span>
          <button
            type="button"
            class="ink-btn px-2 py-0.5 text-[11px]"
            @click="applyRange"
          >
            应用范围
          </button>
        </div>
      </section>

      <div v-if="parsed" class="min-h-0 flex-1 overflow-y-auto">
        <p
          v-if="loading"
          class="font-mono-num px-3 py-2 text-[10px] text-ink-secondary"
        >
          正在重新解析…
        </p>
        <p
          v-if="!chapters.length"
          class="px-3 py-8 text-center text-xs font-medium text-ink-secondary"
        >
          未解析到章节，请调整章节正则后重试。
        </p>
        <ul v-else class="divide-y divide-ink-line">
          <li
            v-for="chapter in chapters"
            :key="chapter.chapterIndex"
            class="flex items-start gap-2 px-3 py-1.5"
          >
            <input
              type="checkbox"
              class="mt-0.5 shrink-0 accent-[var(--ink-text)]"
              :checked="isSelected(chapter.chapterIndex)"
              :aria-label="`选择章节 ${chapter.chapterTitle}`"
              @change="toggleChapter(chapter.chapterIndex)"
            />
            <span
              class="font-mono-num w-8 shrink-0 pt-0.5 text-[10px] text-ink-tertiary"
            >
              #{{ chapter.chapterIndex }}
            </span>
            <div class="min-w-0 flex-1">
              <p
                class="truncate text-xs font-medium leading-relaxed"
                :title="chapter.chapterTitle || chapter.chapterUrl"
              >
                {{ chapter.chapterTitle || chapter.chapterUrl }}
              </p>
              <p class="font-mono-num mt-0.5 text-[10px] text-ink-secondary">
                {{ chapter.charCount }} 字
              </p>
            </div>
            <span
              v-if="chapter.existingStatus === 'ready'"
              class="shrink-0 rounded-full border border-ink-line px-1.5 py-0.5 text-[10px] leading-tight text-ink-ok"
            >
              已合成
            </span>
          </li>
        </ul>
      </div>

      <div
        v-else
        class="flex min-h-0 flex-1 flex-col items-center justify-center px-6 text-center"
      >
        <p class="text-sm font-medium text-ink-secondary">
          {{ loading ? "正在解析…" : "选择或拖入本地小说文件" }}
        </p>
        <p
          v-if="error"
          class="mt-2 whitespace-pre-wrap break-all text-xs text-ink-err"
        >
          {{ error }}
        </p>
      </div>

      <footer
        class="flex shrink-0 items-center justify-between gap-2 border-t border-ink-line px-3 py-2.5"
      >
        <span class="font-mono-num text-[11px] text-ink-secondary">
          已选 {{ selectedCount }} / {{ parsed?.totalChapters ?? 0 }} 章
        </span>
        <div class="flex items-center gap-2">
          <button
            type="button"
            class="ink-btn rounded-xl px-2.5 py-1 text-xs"
            :disabled="importing"
            @click="close"
          >
            <X :size="14" :stroke-width="1.75" aria-hidden="true" />
            取消
          </button>
          <button
            type="button"
            class="ink-btn ink-btn-solid rounded-xl px-2.5 py-1 text-xs"
            :disabled="!canEnqueue"
            @click="enqueue"
          >
            <ListPlus :size="14" :stroke-width="1.75" aria-hidden="true" />
            {{ importing ? "入队中…" : "加入合成队列" }}
          </button>
        </div>
      </footer>
    </aside>
  </div>
</template>

<style scoped>
.ink-import-backdrop {
  background: rgb(20 20 19 / 35%);
}

.ink-import-panel {
  box-shadow: var(--studio-shadow-md);
}
</style>
