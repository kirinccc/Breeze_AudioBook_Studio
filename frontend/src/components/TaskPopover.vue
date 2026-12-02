<script setup lang="ts">
import { computed, onBeforeUnmount, ref, watch } from "vue";

import { api, bridge, type DesktopTask } from "../api/client";
import { appStore, pushToast, refreshTasks } from "../stores/appStore";

const KIND_LABELS: Record<string, string> = {
  export_audio: "导出音频",
  bake_voices: "烘焙音色",
  batch_regen: "批量精修",
  cast_regen_all: "换角重跑",
};

const STATUS_LABELS: Record<string, string> = {
  queued: "排队中",
  running: "进行中",
  completed: "已完成",
  failed: "失败",
  cancelled: "已取消",
};

const open = ref(false);
const root = ref<HTMLElement | null>(null);
const cancellingId = ref("");

const activeTasks = computed<DesktopTask[]>(() =>
  appStore.tasks.filter(
    (task) => task.status === "queued" || task.status === "running",
  ),
);

const totalRecent = computed(() => appStore.tasks.length);

const primaryActive = computed<DesktopTask | null>(
  () => activeTasks.value[0] ?? null,
);

const triggerDot = computed(() =>
  primaryActive.value?.status === "running"
    ? "bg-ink-ok animate-pulse"
    : "bg-ink-warn",
);

function kindLabel(task: DesktopTask): string {
  return KIND_LABELS[String(task.kind ?? "")] ?? String(task.kind || "任务");
}

function statusLabel(task: DesktopTask): string {
  const status = String(task.status ?? "").toLowerCase();
  return STATUS_LABELS[status] ?? String(task.status || "未知");
}

function statusTone(task: DesktopTask): string {
  switch (String(task.status ?? "").toLowerCase()) {
    case "completed":
      return "text-ink-ok";
    case "failed":
      return "text-ink-err";
    case "cancelled":
      return "text-ink-tertiary";
    case "running":
      return "text-ink-text";
    default:
      return "text-ink-warn";
  }
}

function progressPercent(task: DesktopTask): number {
  const progress = Number(task.progress);
  if (!Number.isFinite(progress)) {
    return 0;
  }
  return Math.min(100, Math.max(0, Math.round(progress * 100)));
}

function progressWidth(task: DesktopTask): string {
  const progress = Number(task.progress);
  const percent = Number.isFinite(progress) ? progress * 100 : 0;
  return `${Math.min(100, Math.max(0, percent))}%`;
}

function formatBytes(bytes: number): string {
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
  return unit === 0
    ? `${Math.round(size)} ${units[unit]}`
    : `${size.toFixed(1)} ${units[unit]}`;
}

function taskResult(task: DesktopTask): Record<string, unknown> {
  const result = task.result;
  return result && typeof result === "object"
    ? (result as Record<string, unknown>)
    : {};
}

function exportPath(task: DesktopTask): string {
  const value = taskResult(task).outputPath;
  return typeof value === "string" ? value : "";
}

function exportSize(task: DesktopTask): number {
  const value = Number(taskResult(task).sizeBytes);
  return Number.isFinite(value) ? value : 0;
}

function isCancellable(task: DesktopTask): boolean {
  return task.status === "queued" || task.status === "running";
}

function toggle(): void {
  open.value = !open.value;
}

function onDocumentClick(event: MouseEvent): void {
  const element = root.value;
  if (element && !element.contains(event.target as Node)) {
    open.value = false;
  }
}

function onKeydown(event: KeyboardEvent): void {
  if (event.key === "Escape") {
    open.value = false;
  }
}

async function cancelTask(task: DesktopTask): Promise<void> {
  if (cancellingId.value) {
    return;
  }
  cancellingId.value = task.task_id;
  try {
    await api.desktop.cancelTask(task.task_id);
    await refreshTasks();
    pushToast(`已取消任务：${kindLabel(task)}`, "ok");
  } catch (error) {
    const message = error instanceof Error ? error.message : String(error);
    pushToast(`取消任务失败：${message}`, "err");
  } finally {
    cancellingId.value = "";
  }
}

async function openFolder(task: DesktopTask): Promise<void> {
  const path = exportPath(task);
  if (!path) {
    return;
  }
  const opened = await bridge.openInExplorer(String(path));
  if (!opened) {
    pushToast("无法打开所在文件夹", "err");
  }
}

watch(open, (value) => {
  if (value) {
    document.addEventListener("click", onDocumentClick);
    window.addEventListener("keydown", onKeydown);
  } else {
    document.removeEventListener("click", onDocumentClick);
    window.removeEventListener("keydown", onKeydown);
  }
});

onBeforeUnmount(() => {
  document.removeEventListener("click", onDocumentClick);
  window.removeEventListener("keydown", onKeydown);
});
</script>

<template>
  <div ref="root" class="relative">
    <button
      v-if="activeTasks.length"
      type="button"
      class="flex items-center gap-1.5 rounded-full border border-ink-line bg-ink-chip px-2 py-0.5 text-[11px] text-ink-text"
      :title="`${activeTasks.length} 项任务进行中`"
      :aria-expanded="open"
      @click="toggle"
    >
      <span
        class="h-1.5 w-1.5 shrink-0 rounded-full"
        :class="triggerDot"
        aria-hidden="true"
      ></span>
      <span class="max-w-[5.5rem] truncate">{{ kindLabel(activeTasks[0]) }}</span>
      <span class="font-mono-num shrink-0 text-ink-secondary">
        {{
          activeTasks.length === 1
            ? `${progressPercent(activeTasks[0])}%`
            : `${activeTasks.length} 项任务`
        }}
      </span>
    </button>

    <button
      v-else
      type="button"
      class="ink-btn px-2 py-0.5 text-[11px]"
      :title="totalRecent ? `最近 ${totalRecent} 项任务` : '任务'"
      :aria-expanded="open"
      @click="toggle"
    >
      任务
      <span v-if="totalRecent" class="font-mono-num text-[10px] text-ink-secondary">
        {{ totalRecent }}
      </span>
    </button>

    <div
      v-if="open"
      class="absolute right-0 top-full z-50 mt-1 w-[360px] max-h-[420px] overflow-y-auto bg-ink-surface border border-ink-line"
      role="dialog"
      aria-label="异步任务列表"
    >
      <div
        class="sticky top-0 flex items-center justify-between gap-2 border-b border-ink-line bg-ink-surface px-3 py-2 text-[11px]"
      >
        <span class="font-serif-book">异步任务</span>
        <span class="font-mono-num text-ink-secondary">最近 {{ totalRecent }} 项</span>
      </div>

      <p
        v-if="!appStore.tasks.length"
        class="px-3 py-6 text-center text-xs text-ink-secondary"
      >
        暂无任务
      </p>

      <ul v-else class="divide-y divide-ink-line">
        <li
          v-for="task in appStore.tasks"
          :key="task.task_id"
          class="px-3 py-2"
        >
          <div class="flex items-center justify-between gap-2">
            <span class="font-serif-book min-w-0 truncate text-xs">
              {{ kindLabel(task) }}
            </span>
            <span
              class="shrink-0 rounded-full border border-ink-line px-1.5 py-0.5 text-[10px] leading-tight"
              :class="statusTone(task)"
            >
              {{ statusLabel(task) }}
            </span>
          </div>

          <div class="mt-1.5 flex items-center gap-2">
            <div
              class="h-[2px] min-w-0 flex-1 overflow-hidden bg-ink-line"
              role="progressbar"
              :aria-valuenow="progressPercent(task)"
              aria-valuemin="0"
              aria-valuemax="100"
            >
              <div
                class="h-full bg-ink-text transition-[width] duration-300"
                :style="{ width: progressWidth(task) }"
              ></div>
            </div>
            <span
              class="font-mono-num shrink-0 text-[10px] tabular-nums text-ink-secondary"
            >
              {{ task.current }} / {{ task.total }}
            </span>
          </div>

          <p
            v-if="task.status === 'failed' && (task.error || task.message)"
            class="mt-1 whitespace-pre-wrap break-all text-[11px] leading-relaxed text-ink-err"
          >
            {{ task.error || task.message }}
          </p>
          <p
            v-else-if="task.message"
            class="mt-1 truncate text-[11px] leading-relaxed text-ink-secondary"
            :title="task.message"
          >
            {{ task.message }}
          </p>

          <div
            v-if="isCancellable(task)"
            class="mt-1.5 flex justify-end"
          >
            <button
              type="button"
              class="ink-btn px-2 py-0.5 text-[10px]"
              :disabled="Boolean(cancellingId)"
              @click="cancelTask(task)"
            >
              {{ cancellingId === task.task_id ? "取消中…" : "取消" }}
            </button>
          </div>

          <div
            v-else-if="
              task.status === 'completed' &&
              task.kind === 'export_audio' &&
              exportPath(task)
            "
            class="mt-1.5 flex items-center justify-between gap-2"
          >
            <span class="font-mono-num text-[10px] text-ink-secondary">
              {{ formatBytes(exportSize(task)) }}
            </span>
            <button
              type="button"
              class="ink-btn px-2 py-0.5 text-[10px]"
              @click="openFolder(task)"
            >
              打开所在文件夹
            </button>
          </div>
        </li>
      </ul>
    </div>
  </div>
</template>
