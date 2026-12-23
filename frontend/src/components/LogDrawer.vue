<script setup lang="ts">
import { computed, nextTick, onBeforeUnmount, reactive, ref, watch } from "vue";
import {
  ArrowDownToLine,
  Copy,
  RefreshCw,
  Terminal,
  Trash2,
  X,
} from "lucide-vue-next";

import { api, type LogEntry } from "../api/client";
import ResizeHandle from "./studio/ResizeHandle.vue";
import { useResizablePane } from "../composables/useResizablePane";
import { pushToast } from "../stores/appStore";

type LogChannel = "studio" | "engine";

interface ChannelState {
  entries: LogEntry[];
  nextSeq: number;
}

const POLL_INTERVAL_MS = 1500;
const MAX_ENTRIES = 2000;

const CHANNELS: { key: LogChannel; label: string }[] = [
  { key: "studio", label: "Studio 日志" },
  { key: "engine", label: "breeze-server 日志" },
];

const props = defineProps<{
  open: boolean;
}>();

const emit = defineEmits<{
  close: [];
}>();

const activeChannel = ref<LogChannel>("studio");
const keyword = ref("");
const autoScroll = ref(true);
const refreshing = ref(false);
const logBody = ref<HTMLElement | null>(null);

const logPane = useResizablePane({
  storageKey: "app.logDrawer",
  defaultSize: 200,
  minSize: 120,
  maxSize: () => Math.min(560, window.innerHeight * 0.65),
  axis: "y",
  edge: "top",
});

const channels = reactive<Record<LogChannel, ChannelState>>({
  studio: { entries: [], nextSeq: 0 },
  engine: { entries: [], nextSeq: 0 },
});

let timer: number | null = null;
let inFlight = false;
let disposed = false;

const current = computed<ChannelState>(() => channels[activeChannel.value]);

const visibleEntries = computed<LogEntry[]>(() => {
  const query = keyword.value.trim().toLowerCase();
  const entries = current.value.entries;
  if (!query) {
    return entries;
  }
  return entries.filter((entry) =>
    String(entry.message ?? "").toLowerCase().includes(query),
  );
});

function formatTime(ts: number): string {
  const date = new Date(Number(ts) * 1000);
  if (Number.isNaN(date.getTime())) {
    return "--:--:--";
  }
  return [date.getHours(), date.getMinutes(), date.getSeconds()]
    .map((value) => String(value).padStart(2, "0"))
    .join(":");
}

function levelLabel(level: string): string {
  return String(level ?? "").trim().toUpperCase() || "INFO";
}

function levelTone(level: string): string {
  const normalized = levelLabel(level);
  if (normalized === "ERROR" || normalized === "CRITICAL") {
    return "border-ink-err text-ink-err";
  }
  if (normalized === "WARN" || normalized === "WARNING") {
    return "border-ink-warn text-ink-warn";
  }
  return "border-ink-line text-ink-tertiary";
}

function scrollToBottom(): void {
  if (!autoScroll.value) {
    return;
  }
  void nextTick(() => {
    const element = logBody.value;
    if (element) {
      element.scrollTop = element.scrollHeight;
    }
  });
}

function stopPolling(): void {
  if (timer !== null) {
    window.clearInterval(timer);
    timer = null;
  }
}

async function poll(channel: LogChannel): Promise<void> {
  if (disposed || inFlight) {
    return;
  }
  inFlight = true;
  const state = channels[channel];
  const since = state.nextSeq;
  try {
    const response = await api.desktop.logs(channel, since);
    const entries = Array.isArray(response.entries) ? response.entries : [];
    if (entries.length) {
      state.entries.push(...entries);
      if (state.entries.length > MAX_ENTRIES) {
        state.entries.splice(0, state.entries.length - MAX_ENTRIES);
      }
    }
    const nextSeq = Number(response.next_seq);
    if (Number.isFinite(nextSeq)) {
      state.nextSeq = nextSeq;
    }
    if (channel === activeChannel.value && entries.length) {
      scrollToBottom();
    }
  } catch {
    // A transient polling failure keeps the previous buffer in place.
  } finally {
    inFlight = false;
  }
}

function startPolling(): void {
  stopPolling();
  if (!props.open) {
    return;
  }
  void poll(activeChannel.value);
  timer = window.setInterval(() => {
    void poll(activeChannel.value);
  }, POLL_INTERVAL_MS);
}

async function refreshNow(): Promise<void> {
  if (refreshing.value) {
    return;
  }
  refreshing.value = true;
  try {
    await poll(activeChannel.value);
    scrollToBottom();
  } finally {
    refreshing.value = false;
  }
}

function copyVisible(): void {
  const entries = visibleEntries.value;
  if (!entries.length) {
    pushToast("当前没有可复制的日志", "info");
    return;
  }
  const text = entries
    .map(
      (entry) =>
        `${formatTime(entry.ts)} ${levelLabel(entry.level)} ${entry.message}`,
    )
    .join("\n");
  if (!navigator.clipboard?.writeText) {
    pushToast("复制失败，请手动选择日志", "err");
    return;
  }
  navigator.clipboard
    .writeText(text)
    .then(() => {
      pushToast(`已复制 ${entries.length} 行日志`, "ok");
    })
    .catch(() => {
      pushToast("复制失败，请手动选择日志", "err");
    });
}

async function clearLogs(): Promise<void> {
  const channel = activeChannel.value;
  try {
    await api.desktop.clearLogs(channel);
    const state = channels[channel];
    state.entries.splice(0, state.entries.length);
    pushToast(
      channel === "studio" ? "Studio 日志已清空" : "breeze-server 日志已清空",
      "ok",
    );
  } catch (error) {
    const message = error instanceof Error ? error.message : String(error);
    pushToast(`清空日志失败：${message}`, "err");
  }
}

watch(
  () => [props.open, activeChannel.value] as const,
  ([open]) => {
    if (open) {
      startPolling();
    } else {
      stopPolling();
    }
  },
  { immediate: true },
);

watch(autoScroll, (enabled) => {
  if (enabled) {
    scrollToBottom();
  }
});

onBeforeUnmount(() => {
  disposed = true;
  stopPolling();
});
</script>

<template>
  <section
    v-if="open"
    class="relative flex shrink-0 flex-col border-t border-ink-line bg-ink-surface"
    :style="{ height: `${logPane.size.value}px` }"
    aria-label="运行日志"
  >
    <ResizeHandle
      axis="y"
      :dragging="logPane.dragging.value"
      class="absolute inset-x-0 -top-1 z-20"
      aria-label="调整日志抽屉高度，双击恢复默认"
      @pointerdown="logPane.onPointerDown"
      @keydown="logPane.onKeyDown"
      @dblclick="logPane.resetSize"
    />
    <div
      class="flex h-11 shrink-0 items-center justify-between gap-2 border-b border-ink-line px-3"
    >
      <div class="flex min-w-0 items-center gap-2.5">
        <span
          class="hidden shrink-0 items-center gap-1.5 text-[11px] font-medium text-ink-text sm:flex"
        >
          <Terminal :size="14" :stroke-width="1.75" class="text-ink-secondary" />
          运行日志
        </span>

        <div
          class="flex shrink-0 items-center gap-0.5 rounded-full bg-ink-bg p-0.5"
          role="tablist"
        >
          <button
            v-for="channel in CHANNELS"
            :key="channel.key"
            type="button"
            role="tab"
            class="h-6 rounded-full px-2.5 text-[11px] leading-none transition-colors"
            :class="
              activeChannel === channel.key
                ? 'bg-ink-surface font-medium text-ink-text shadow-studio-sm'
                : 'text-ink-secondary hover:text-ink-text'
            "
            :aria-selected="activeChannel === channel.key"
            @click="activeChannel = channel.key"
          >
            {{ channel.label }}
          </button>
        </div>
      </div>

      <div class="flex min-w-0 shrink-0 items-center gap-1">
        <input
          v-model="keyword"
          type="search"
          class="ink-input h-7 w-[140px] rounded-full py-0 pl-2.5 text-[11px]"
          placeholder="筛选日志"
          aria-label="筛选日志"
        />
        <button
          type="button"
          class="flex h-7 items-center gap-1 rounded-full border px-2 text-[11px] transition-colors"
          :class="
            autoScroll
              ? 'border-[var(--studio-accent)] bg-[var(--studio-accent-soft)] text-[var(--studio-accent)]'
              : 'border-ink-line text-ink-secondary hover:bg-ink-subtle hover:text-ink-text'
          "
          :aria-pressed="autoScroll"
          title="有新日志时自动滚动到底部"
          @click="autoScroll = !autoScroll"
        >
          <ArrowDownToLine :size="13" :stroke-width="1.75" />
          <span>自动滚动</span>
        </button>
        <button
          type="button"
          class="flex h-7 w-7 items-center justify-center rounded-full border border-ink-line text-ink-secondary transition-colors hover:bg-ink-subtle hover:text-ink-text disabled:opacity-50"
          :disabled="refreshing"
          title="立即刷新"
          aria-label="立即刷新日志"
          @click="refreshNow"
        >
          <RefreshCw
            :size="13"
            :stroke-width="1.75"
            :class="refreshing ? 'animate-spin' : ''"
          />
        </button>
        <button
          type="button"
          class="flex h-7 w-7 items-center justify-center rounded-full border border-ink-line text-ink-secondary transition-colors hover:bg-ink-subtle hover:text-ink-text"
          title="复制当前日志"
          aria-label="复制当前日志"
          @click="copyVisible"
        >
          <Copy :size="13" :stroke-width="1.75" />
        </button>
        <button
          type="button"
          class="flex h-7 w-7 items-center justify-center rounded-full border border-ink-line text-ink-secondary transition-colors hover:bg-ink-subtle hover:text-ink-err"
          title="清空当前频道日志"
          aria-label="清空当前频道日志"
          @click="clearLogs"
        >
          <Trash2 :size="13" :stroke-width="1.75" />
        </button>
        <button
          type="button"
          class="flex h-7 w-7 items-center justify-center rounded-full border border-ink-line text-ink-secondary transition-colors hover:bg-ink-subtle hover:text-ink-text"
          title="收起日志"
          aria-label="收起日志"
          @click="emit('close')"
        >
          <X :size="13" :stroke-width="1.75" />
        </button>
      </div>
    </div>

    <div
      ref="logBody"
      class="min-h-0 flex-1 overflow-y-auto px-3 py-1.5"
      role="log"
      aria-live="polite"
    >
      <p
        v-if="!visibleEntries.length"
        class="font-mono-num py-3 text-center text-[11px] text-ink-tertiary"
      >
        {{ keyword ? "没有匹配的日志" : "暂无日志" }}
      </p>
      <div
        v-for="entry in visibleEntries"
        :key="entry.seq"
        class="font-mono-num text-[11px] leading-relaxed"
      >
        <span class="text-ink-tertiary">{{ formatTime(entry.ts) }}</span>
        <span
          class="ml-2 inline-block rounded-full border px-1.5 text-[10px] leading-tight"
          :class="levelTone(entry.level)"
        >
          {{ levelLabel(entry.level) }}
        </span>
        <span class="ml-2 whitespace-pre-wrap break-all text-ink-text">{{
          entry.message
        }}</span>
      </div>
    </div>
  </section>
</template>
