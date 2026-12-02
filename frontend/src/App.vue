<script setup lang="ts">
import { computed, onBeforeUnmount, onMounted, ref } from "vue";

import { api } from "./api/client";
import FirstRunWizard from "./components/FirstRunWizard.vue";
import LocalImportDrawer from "./components/LocalImportDrawer.vue";
import LogDrawer from "./components/LogDrawer.vue";
import PairModal from "./components/PairModal.vue";
import TaskPopover from "./components/TaskPopover.vue";
import {
  appStore,
  bootstrap,
  dismissToast,
  pushToast,
  refreshEngineStatus,
  setActiveTab,
  setTheme,
  stopPolling,
  type AppTab,
  type ThemeMode,
  type ToastTone,
} from "./stores/appStore";
import CastDictView from "./views/CastDictView.vue";
import LibraryQueueView from "./views/LibraryQueueView.vue";
import ProofingView from "./views/ProofingView.vue";
import SettingsView from "./views/SettingsView.vue";
import VoiceWorkshopView from "./views/VoiceWorkshopView.vue";

interface NavItem {
  key: AppTab;
  label: string;
}

const NAV_ITEMS: NavItem[] = [
  { key: "library", label: "1. 书库与队列" },
  { key: "proofing", label: "2. 剧本精修台" },
  { key: "cast", label: "3. 卡司与词典" },
  { key: "voices", label: "4. 音色工坊" },
  { key: "settings", label: "5. 系统设置" },
];

const THEME_LABELS: Record<ThemeMode, string> = {
  paper: "素纸",
  "ink-night": "墨夜",
  system: "跟随",
};

const THEME_ORDER: ThemeMode[] = ["paper", "ink-night", "system"];

const TOAST_DOTS: Record<ToastTone, string> = {
  info: "bg-ink-tertiary",
  ok: "bg-ink-ok",
  warn: "bg-ink-warn",
  err: "bg-ink-err",
};

const engineBusy = ref(false);
const engineError = ref("");
const showImportDrawer = ref(false);
const lastImportedBookHash = ref("");
const libraryRefreshTick = ref(0);

const engineState = computed(() =>
  String(appStore.engineStatus?.state ?? "stopped").toLowerCase(),
);

const engineSlots = computed(() => {
  const slots = Number(appStore.engineStatus?.parallel_slots);
  if (Number.isFinite(slots) && slots > 0) {
    return slots;
  }
  const configured = Number(appStore.configData?.config.tts_parallel_slots);
  return Number.isFinite(configured) && configured > 0 ? configured : 1;
});

const engineLabel = computed(() => {
  switch (engineState.value) {
    case "ready":
      return `本地引擎 · ${engineSlots.value} slots`;
    case "starting":
      return "预热中…";
    case "external":
      return "外部复用";
    case "remote":
      return "远端模式";
    case "error":
      return "引擎异常";
    default:
      return "已停止";
  }
});

const engineDot = computed(() => {
  switch (engineState.value) {
    case "ready":
    case "external":
      return "bg-ink-ok";
    case "starting":
      return "bg-ink-warn";
    case "error":
      return "bg-ink-err";
    default:
      return "bg-ink-tertiary";
  }
});

const engineRunning = computed(
  () => engineState.value === "ready" || engineState.value === "external",
);

const needsVoicesRestart = computed(() =>
  Boolean(appStore.engineStatus?.needs_restart_for_voices),
);

const queueActive = computed(() => {
  const metrics = appStore.metrics;
  return Boolean(
    metrics &&
      (Number(metrics.active_slots) > 0 ||
        Boolean(metrics.active_chapter) ||
        Number(metrics.speed_x) > 0),
  );
});

const port = computed(() => {
  const value = Number(appStore.configData?.config.port);
  return Number.isFinite(value) && value > 0 ? value : 8081;
});

const queuePaused = computed(() => Boolean(appStore.metrics?.paused));

const themeLabel = computed(() => THEME_LABELS[appStore.theme] ?? "跟随");

function formatEtaShort(seconds: number): string {
  const total = Math.max(0, Math.round(seconds));
  if (total < 60) {
    return `剩 ${total}s`;
  }
  return `剩 ${Math.round(total / 60)}m`;
}

const queueSummary = computed(() => {
  const metrics = appStore.metrics;
  if (!metrics) {
    return "";
  }
  const speed = Number(metrics.speed_x) || 0;
  const rate =
    speed > 0
      ? `速率: ${speed.toFixed(1)}x`
      : `速率: ${(Number(metrics.chars_per_sec) || 0).toFixed(1)} 字/秒`;
  const activeSlots = Number(metrics.active_slots) || 0;
  const maxSlots = Number(metrics.max_slots) || 0;
  const etaRaw = metrics.eta_sec === null ? null : Number(metrics.eta_sec);
  const eta =
    etaRaw !== null && Number.isFinite(etaRaw)
      ? formatEtaShort(etaRaw)
      : "";
  return [rate, `${activeSlots}/${maxSlots} slots`, eta]
    .filter((part) => part !== "")
    .join(" · ");
});

function cycleTheme(): void {
  const index = THEME_ORDER.indexOf(appStore.theme);
  const next = THEME_ORDER[(index + 1) % THEME_ORDER.length] ?? "paper";
  setTheme(next);
}

async function runEngineAction(
  action: "start" | "stop" | "restart",
): Promise<void> {
  if (engineBusy.value) {
    return;
  }
  engineBusy.value = true;
  engineError.value = "";
  const label =
    action === "start" ? "启动" : action === "stop" ? "停止" : "重启";
  try {
    await api.desktop.engineAction(action);
    await refreshEngineStatus();
    pushToast(`已${label}本地引擎`, "ok");
  } catch (error) {
    const message = error instanceof Error ? error.message : String(error);
    engineError.value = message;
    pushToast(`${label}引擎失败：${message}`, "err");
  } finally {
    engineBusy.value = false;
  }
}

function handleOpenImport(): void {
  showImportDrawer.value = true;
}

function handleBookImported(bookHash: string): void {
  lastImportedBookHash.value = bookHash;
  libraryRefreshTick.value += 1;
  appStore.activeTab = "library";
}

onMounted(() => {
  void bootstrap();
});

onBeforeUnmount(() => {
  stopPolling();
});
</script>

<template>
  <div
    class="flex h-screen w-screen select-none flex-col overflow-hidden bg-ink-bg text-ink-text"
  >
    <!-- 44px topbar -->
    <header
      class="flex h-11 shrink-0 items-center justify-between gap-3 border-b border-ink-line bg-ink-surface px-4"
    >
      <div class="flex min-w-0 items-center gap-2.5">
        <span class="font-serif-book shrink-0 text-sm font-semibold">
          InkPaper Studio
        </span>

        <span
          class="flex min-w-0 items-center gap-1.5 rounded-full border border-ink-line bg-ink-surface px-2 py-0.5"
          :title="appStore.engineStatus?.last_error || engineLabel"
        >
          <span
            class="h-1.5 w-1.5 shrink-0 rounded-full"
            :class="engineDot"
            aria-hidden="true"
          ></span>
          <span class="truncate text-[11px] text-ink-secondary">
            {{ engineLabel }}
          </span>
        </span>

        <div class="flex shrink-0 items-center gap-1">
          <button
            v-if="engineRunning"
            type="button"
            class="ink-btn px-2 py-0.5 text-[11px]"
            :disabled="engineBusy"
            title="停止本地推理引擎"
            @click="runEngineAction('stop')"
          >
            停止
          </button>
          <button
            v-else
            type="button"
            class="ink-btn px-2 py-0.5 text-[11px]"
            :disabled="engineBusy || engineState === 'remote'"
            title="启动本地推理引擎"
            @click="runEngineAction('start')"
          >
            启动
          </button>
          <button
            type="button"
            class="ink-btn px-2 py-0.5 text-[11px]"
            :disabled="engineBusy || engineState === 'remote'"
            title="重启本地推理引擎"
            @click="runEngineAction('restart')"
          >
            重启
          </button>
        </div>
      </div>

      <div class="flex min-w-0 flex-1 items-center justify-center gap-2">
        <div
          v-if="needsVoicesRestart"
          class="flex min-w-0 items-center gap-2 rounded border border-ink-line bg-ink-subtle px-2 py-0.5 text-[11px] text-ink-warn"
        >
          <span
            class="h-1.5 w-1.5 shrink-0 rounded-full bg-ink-warn"
            aria-hidden="true"
          ></span>
          <span class="truncate">新音色已写入，点击重启引擎生效</span>
          <button
            type="button"
            class="shrink-0 border-b border-ink-warn leading-none text-ink-warn"
            :disabled="engineBusy"
            @click="runEngineAction('restart')"
          >
            重启
          </button>
        </div>
        <p
          v-if="queueActive && queueSummary"
          class="font-mono-num truncate text-[11px] text-ink-secondary"
          title="当前队列速度、并行槽位与预计剩余时间"
        >
          {{ queueSummary }}
        </p>
      </div>

      <div class="flex shrink-0 items-center gap-1.5">
        <TaskPopover />
        <button
          type="button"
          class="ink-btn px-2 py-0.5 text-[11px]"
          @click="appStore.showPairModal = true"
        >
          配对
        </button>
        <button
          type="button"
          class="ink-btn px-2 py-0.5 text-[11px]"
          :title="`切换主题（当前：${themeLabel}）`"
          @click="cycleTheme"
        >
          {{ themeLabel }}
        </button>
        <button
          type="button"
          class="ink-btn px-2 py-0.5 text-[11px]"
          :class="{ 'bg-ink-chip': appStore.showLogDrawer }"
          :aria-pressed="appStore.showLogDrawer"
          @click="appStore.showLogDrawer = !appStore.showLogDrawer"
        >
          日志
        </button>
      </div>
    </header>

    <div class="flex min-h-0 flex-1 overflow-hidden">
      <!-- Left sidebar -->
      <aside
        class="flex w-[180px] shrink-0 flex-col justify-between border-r border-ink-line bg-ink-bg p-2.5"
      >
        <nav class="flex flex-col gap-1" aria-label="工作区导航">
          <button
            v-for="item in NAV_ITEMS"
            :key="item.key"
            type="button"
            class="flex items-center rounded border px-2.5 py-1.5 text-left text-xs transition-colors"
            :class="
              appStore.activeTab === item.key
                ? 'border-ink-line bg-ink-surface font-medium text-ink-text'
                : 'border-transparent text-ink-secondary hover:text-ink-text'
            "
            :aria-current="appStore.activeTab === item.key ? 'page' : undefined"
            @click="setActiveTab(item.key)"
          >
            {{ item.label }}
          </button>
        </nav>

        <div class="border-t border-ink-line pt-2.5">
          <p class="font-mono-num text-[10px] text-ink-tertiary">
            [端口 :{{ port }}]
          </p>
          <p class="mt-1 flex items-center gap-1.5 text-[10px] text-ink-secondary">
            <span
              class="h-1.5 w-1.5 rounded-full"
              :class="queuePaused ? 'bg-ink-warn' : 'bg-ink-ok'"
              aria-hidden="true"
            ></span>
            {{ queuePaused ? "队列已暂停" : "队列运行中" }}
          </p>
          <p
            v-if="engineError"
            class="mt-1.5 truncate text-[10px] text-ink-err"
            :title="engineError"
          >
            {{ engineError }}
          </p>
        </div>
      </aside>

      <!-- Active workspace -->
      <main class="flex min-h-0 min-w-0 flex-1 flex-col overflow-hidden select-text">
        <LibraryQueueView
          v-if="appStore.activeTab === 'library'"
          :refresh-tick="libraryRefreshTick"
          :last-imported-book-hash="lastImportedBookHash"
          @open-import="handleOpenImport"
        />
        <ProofingView v-else-if="appStore.activeTab === 'proofing'" />
        <CastDictView v-else-if="appStore.activeTab === 'cast'" />
        <VoiceWorkshopView v-else-if="appStore.activeTab === 'voices'" />
        <SettingsView v-else />
      </main>
    </div>

    <LogDrawer
      :open="appStore.showLogDrawer"
      @close="appStore.showLogDrawer = false"
    />

    <PairModal
      :open="appStore.showPairModal"
      @close="appStore.showPairModal = false"
    />
    <FirstRunWizard
      :open="appStore.showFirstRunWizard"
      @close="appStore.showFirstRunWizard = false"
    />
    <LocalImportDrawer
      :open="showImportDrawer"
      @close="showImportDrawer = false"
      @imported="handleBookImported"
    />

    <!-- Toasts -->
    <div
      class="pointer-events-none fixed bottom-4 right-4 z-[60] flex w-[320px] flex-col gap-2"
      aria-live="polite"
    >
      <div
        v-for="toast in appStore.toasts"
        :key="toast.id"
        class="pointer-events-auto flex items-start gap-2 rounded-md border border-ink-line bg-ink-surface px-3 py-2 text-xs text-ink-text"
        role="status"
      >
        <span
          class="mt-1 h-1.5 w-1.5 shrink-0 rounded-full"
          :class="TOAST_DOTS[toast.tone]"
          aria-hidden="true"
        ></span>
        <span class="min-w-0 flex-1 leading-relaxed">{{ toast.text }}</span>
        <button
          type="button"
          class="ink-btn shrink-0 border-transparent px-1 py-0 text-[11px] text-ink-secondary"
          aria-label="关闭提示"
          @click="dismissToast(toast.id)"
        >
          ×
        </button>
      </div>
    </div>
  </div>
</template>
