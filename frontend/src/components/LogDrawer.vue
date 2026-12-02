<script setup lang="ts">
import { computed, nextTick, onBeforeUnmount, reactive, ref, watch } from "vue";

import { api, type LogEntry } from "../api/client";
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
const logBody = ref<HTMLElement | null>(null);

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
    class="h-[200px] shrink-0 border-t border-ink-line bg-ink-surface flex flex-col"
    aria-label="运行日志"
  >
    <div
      class="h-8 border-b border-ink-line px-3 flex items-center justify-between gap-2 text-xs"
    >
      <div class="flex shrink-0 items-center gap-1" role="tablist">
        <button
          v-for="channel in CHANNELS"
          :key="channel.key"
          type="button"
          role="tab"
          class="h-6 rounded border px-2 text-[11px] leading-none transition-colors"
          :class="
            activeChannel === channel.key
              ? 'border-ink-line bg-ink-chip font-medium text-ink-text'
              : 'border-transparent text-ink-secondary hover:text-ink-text'
          "
          :aria-selected="activeChannel === channel.key"
          @click="activeChannel = channel.key"
        >
          {{ channel.label }}
        </button>
      </div>

      <div class="flex min-w-0 items-center gap-1.5">
        <input
          v-model="keyword"
          type="search"
          class="ink-input h-6 w-[150px] py-0 text-[11px]"
          placeholder="筛选日志"
          aria-label="筛选日志"
        />
        <button
          type="button"
          class="ink-btn h-6 px-2 py-0 text-[11px]"
          :class="{ 'bg-ink-chip': autoScroll }"
          :aria-pressed="autoScroll"
          title="有新日志时自动滚动到底部"
          @click="autoScroll = !autoScroll"
        >
          自动滚动
        </button>
        <button
          type="button"
          class="ink-btn h-6 px-2 py-0 text-[11px]"
          @click="copyVisible"
        >
          复制
        </button>
        <button
          type="button"
          class="ink-btn h-6 px-2 py-0 text-[11px]"
          @click="clearLogs"
        >
          清空
        </button>
        <button
          type="button"
          class="ink-btn h-6 px-2 py-0 text-[11px]"
          @click="emit('close')"
        >
          收起
        </button>
      </div>
    </div>

    <div
      ref="logBody"
      class="min-h-0 flex-1 overflow-y-auto px-3 py-1"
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
          class="ml-2 inline-block rounded border px-1 text-[10px] leading-tight"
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
