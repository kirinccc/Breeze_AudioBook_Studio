<script setup lang="ts">
import {
  computed,
  onBeforeUnmount,
  onMounted,
  ref,
  watch,
  type Component,
} from "vue";
import {
  Activity,
  AudioLines,
  BookOpen,
  Gauge,
  Keyboard,
  MicVocal as Mic2,
  Monitor,
  Moon,
  PanelLeftClose,
  PanelLeftOpen,
  Play,
  Plug,
  RotateCw,
  Settings,
  SlidersHorizontal,
  Smartphone,
  Square,
  Sun,
  Terminal,
  Users,
  X,
} from "lucide-vue-next";

import { api } from "./api/client";
import FirstRunWizard from "./components/FirstRunWizard.vue";
import LocalImportDrawer from "./components/LocalImportDrawer.vue";
import LogDrawer from "./components/LogDrawer.vue";
import PairModal from "./components/PairModal.vue";
import ResizeHandle from "./components/studio/ResizeHandle.vue";
import ShortcutsModal from "./components/studio/ShortcutsModal.vue";
import TaskPopover from "./components/TaskPopover.vue";
import { useResizablePane } from "./composables/useResizablePane";
import { hasActiveOverlay } from "./composables/useOverlayStack";
import {
  appStore,
  bootstrap,
  dismissToast,
  pushToast,
  refreshBooks,
  refreshEngineStatus,
  setActiveTab,
  setSidebarCollapsed,
  setTheme,
  stopPolling,
  type AppTab,
  type ThemeMode,
  type ToastTone,
} from "./stores/appStore";
import CastDictView from "./views/CastDictView.vue";
import LibraryQueueView from "./views/LibraryQueueView.vue";
import PlaygroundView from "./views/PlaygroundView.vue";
import ProofingView from "./views/ProofingView.vue";
import SettingsView from "./views/SettingsView.vue";
import VoiceWorkshopView from "./views/VoiceWorkshopView.vue";

interface NavItem {
  key: AppTab;
  label: string;
  icon: Component;
}

interface NavGroup {
  title: string;
  items: NavItem[];
}

const NAV_GROUPS: NavGroup[] = [
  {
    title: "创作区",
    items: [
      { key: "playground", label: "演播室", icon: Mic2 },
      { key: "library", label: "书架与队列", icon: BookOpen },
      { key: "proofing", label: "剧本精修台", icon: SlidersHorizontal },
    ],
  },
  {
    title: "资产区",
    items: [
      { key: "voices", label: "音色库", icon: AudioLines },
      { key: "cast", label: "卡司与词典", icon: Users },
    ],
  },
];

const SETTINGS_ITEM: NavItem = {
  key: "settings",
  label: "系统设置",
  icon: Settings,
};

const THEME_LABELS: Record<ThemeMode, string> = {
  light: "浅色",
  dark: "深色",
  system: "自动",
};

const THEME_ORDER: ThemeMode[] = ["light", "dark", "system"];

const TOAST_DOTS: Record<ToastTone, string> = {
  info: "bg-ink-tertiary",
  ok: "bg-ink-ok",
  warn: "bg-ink-warn",
  err: "bg-ink-err",
};

const engineBusy = ref(false);
const engineError = ref("");
const gracefulPending = ref(false);
const showShortcutsModal = ref(false);
const showImportDrawer = ref(false);
const lastImportedBookHash = ref("");
const libraryRefreshTick = ref(0);

const sidebarCollapsed = computed(() => appStore.sidebarCollapsed);

const sidebarPane = useResizablePane({
  storageKey: "app.sidebar",
  defaultSize: 216,
  minSize: 168,
  maxSize: 320,
  axis: "x",
  edge: "right",
});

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

const needsEngineOrVoicesRestart = computed(
  () =>
    Boolean(appStore.engineStatus?.needs_restart_for_voices) ||
    appStore.needsEngineRestart,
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

const themeLabel = computed(() => THEME_LABELS[appStore.theme] ?? "自动");

const themeIcon = computed<Component>(() => {
  switch (appStore.theme) {
    case "light":
      return Sun;
    case "dark":
      return Moon;
    default:
      return Monitor;
  }
});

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
  const next = THEME_ORDER[(index + 1) % THEME_ORDER.length] ?? "light";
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
    if (action === "restart") {
      appStore.needsEngineRestart = false;
    }
    pushToast(`已${label}本地引擎`, "ok");
  } catch (error) {
    const message = error instanceof Error ? error.message : String(error);
    engineError.value = message;
    pushToast(`${label}引擎失败：${message}`, "err");
  } finally {
    engineBusy.value = false;
  }
}

async function runGracefulRestart(): Promise<void> {
  if (engineBusy.value) {
    return;
  }
  engineBusy.value = true;
  engineError.value = "";
  try {
    const result = await api.desktop.gracefulRestartEngine();
    if (result.scheduled) {
      gracefulPending.value = true;
      pushToast("已预约：当前句合成完成后将自动重启引擎", "info");
    } else if (result.restarted) {
      gracefulPending.value = false;
      appStore.needsEngineRestart = false;
      await refreshEngineStatus();
      pushToast("引擎已重启，新音色已生效", "ok");
    }
  } catch (error) {
    const message = error instanceof Error ? error.message : String(error);
    engineError.value = message;
    pushToast(`预约重启引擎失败：${message}`, "err");
  } finally {
    engineBusy.value = false;
  }
}

function isEditableTarget(target: EventTarget | null): boolean {
  if (!(target instanceof HTMLElement)) {
    return false;
  }
  const tag = target.tagName;
  return (
    tag === "INPUT" ||
    tag === "TEXTAREA" ||
    tag === "SELECT" ||
    target.isContentEditable
  );
}

function handleGlobalKeydown(event: KeyboardEvent): void {
  if (event.ctrlKey || event.metaKey || event.altKey || event.isComposing) {
    return;
  }
  if (isEditableTarget(event.target)) {
    return;
  }
  if (event.key === "?" || (event.key === "/" && event.shiftKey)) {
    if (hasActiveOverlay("modal") && !showShortcutsModal.value) {
      return;
    }
    event.preventDefault();
    showShortcutsModal.value = !showShortcutsModal.value;
    return;
  }
}

watch(
  () => appStore.engineStatus?.needs_restart_for_voices,
  (needsRestart) => {
    if (!needsRestart) {
      const wasPending = gracefulPending.value;
      gracefulPending.value = false;
      if (wasPending) {
        appStore.needsEngineRestart = false;
      }
    }
  },
);

interface ActiveViewProps {
  refreshTick?: number;
  lastImportedBookHash?: string;
  onOpenImport?: () => void;
}

function handleOpenImport(): void {
  showImportDrawer.value = true;
}

const activeViewComponent = computed<Component>(() => {
  switch (appStore.activeTab) {
    case "playground":
      return PlaygroundView;
    case "library":
      return LibraryQueueView;
    case "proofing":
      return ProofingView;
    case "cast":
      return CastDictView;
    case "voices":
      return VoiceWorkshopView;
    default:
      return SettingsView;
  }
});

const activeViewProps = computed<ActiveViewProps>(() =>
  appStore.activeTab === "library"
    ? {
        refreshTick: libraryRefreshTick.value,
        lastImportedBookHash: lastImportedBookHash.value,
        onOpenImport: handleOpenImport,
      }
    : {},
);

function handleBookImported(bookHash: string): void {
  lastImportedBookHash.value = bookHash;
  libraryRefreshTick.value += 1;
  void refreshBooks(true);
  setActiveTab("library");
}

onMounted(() => {
  window.addEventListener("keydown", handleGlobalKeydown);
  void bootstrap();
});

onBeforeUnmount(() => {
  window.removeEventListener("keydown", handleGlobalKeydown);
  stopPolling();
});
</script>

<template>
  <div
    class="flex h-screen w-screen select-none flex-col overflow-hidden bg-ink-bg text-ink-text"
  >
    <!-- 48px topbar -->
    <header
      class="flex h-12 shrink-0 items-center gap-3 border-b border-ink-line bg-ink-surface px-3"
    >
      <div class="flex min-w-0 items-center gap-2">
        <button
          type="button"
          class="flex h-8 w-8 shrink-0 items-center justify-center rounded-[10px] text-ink-secondary transition-colors hover:bg-ink-subtle hover:text-ink-text"
          :title="sidebarCollapsed ? '展开侧边栏' : '收起侧边栏'"
          :aria-label="sidebarCollapsed ? '展开侧边栏' : '收起侧边栏'"
          @click="setSidebarCollapsed(!appStore.sidebarCollapsed)"
        >
          <PanelLeftOpen
            v-if="sidebarCollapsed"
            :size="17"
            :stroke-width="1.75"
          />
          <PanelLeftClose v-else :size="17" :stroke-width="1.75" />
        </button>

        <span
          class="truncate whitespace-nowrap text-[13px] font-semibold tracking-tight text-ink-text"
        >
          InkPaper Studio
        </span>

        <span
          class="flex min-w-0 items-center gap-1.5 rounded-full border border-ink-line bg-ink-bg px-2.5 py-1 text-[11px] text-ink-secondary"
          :title="appStore.engineStatus?.last_error || engineLabel"
        >
          <span
            class="h-1.5 w-1.5 shrink-0 rounded-full"
            :class="engineDot"
            aria-hidden="true"
          ></span>
          <span class="truncate">{{ engineLabel }}</span>
        </span>

        <div class="flex shrink-0 items-center gap-0.5">
          <button
            v-if="engineRunning"
            type="button"
            class="flex h-7 w-7 items-center justify-center rounded-[10px] text-ink-secondary transition-colors hover:bg-ink-subtle hover:text-ink-text disabled:opacity-40"
            :disabled="engineBusy"
            title="停止本地推理引擎"
            aria-label="停止本地推理引擎"
            @click="runEngineAction('stop')"
          >
            <Square :size="14" :stroke-width="1.75" />
          </button>
          <button
            v-else
            type="button"
            class="flex h-7 w-7 items-center justify-center rounded-[10px] text-ink-secondary transition-colors hover:bg-ink-subtle hover:text-ink-text disabled:opacity-40"
            :disabled="engineBusy || engineState === 'remote'"
            title="启动本地推理引擎"
            aria-label="启动本地推理引擎"
            @click="runEngineAction('start')"
          >
            <Play :size="14" :stroke-width="1.75" />
          </button>
          <button
            type="button"
            class="flex h-7 w-7 items-center justify-center rounded-[10px] text-ink-secondary transition-colors hover:bg-ink-subtle hover:text-ink-text disabled:opacity-40"
            :disabled="engineBusy || engineState === 'remote'"
            title="重启本地推理引擎"
            aria-label="重启本地推理引擎"
            @click="runEngineAction('restart')"
          >
            <RotateCw :size="14" :stroke-width="1.75" />
          </button>
        </div>
      </div>

      <div class="flex min-w-0 flex-1 items-center justify-center gap-2 px-2">
        <div
          v-if="appStore.backendOffline"
          class="flex shrink-0 items-center gap-1.5 whitespace-nowrap rounded-full border border-ink-err/40 bg-ink-err/10 px-2 py-1 text-[11px] text-ink-err"
          role="status"
        >
          <Plug :size="12" :stroke-width="1.75" class="shrink-0" />
          本地服务未响应，正在重连…
        </div>
        <div
          v-else-if="appStore.needsAppRestart"
          class="flex shrink-0 items-center gap-1.5 whitespace-nowrap rounded-full border border-ink-line bg-ink-subtle px-2 py-1 text-[11px] text-ink-warn"
        >
          <Monitor :size="12" :stroke-width="1.75" class="shrink-0" />
          部分设置已保存，需重启桌面端生效
        </div>
        <div
          v-else-if="needsEngineOrVoicesRestart"
          class="flex shrink-0 items-center gap-1.5 whitespace-nowrap rounded-full border border-ink-line bg-ink-subtle px-2 py-1 text-[11px] text-ink-warn"
        >
          <RotateCw :size="12" :stroke-width="1.75" class="shrink-0" />
          <span class="whitespace-nowrap">
            {{
              gracefulPending
                ? "已预约重启，待本句完成"
                : "新音色/配置待重启生效"
            }}
          </span>
          <button
            type="button"
            class="shrink-0 rounded-full px-1.5 py-0.5 font-medium text-ink-warn transition-colors hover:bg-ink-chip disabled:opacity-50"
            :disabled="engineBusy"
            @click="runEngineAction('restart')"
          >
            立即重启
          </button>
          <button
            type="button"
            class="shrink-0 rounded-full px-1.5 py-0.5 font-medium text-ink-warn transition-colors hover:bg-ink-chip disabled:opacity-50"
            :disabled="engineBusy || gracefulPending"
            :title="
              gracefulPending
                ? '已预约：当前句合成完成后将自动重启引擎'
                : '等待当前句合成完成后再重启引擎'
            "
            @click="runGracefulRestart"
          >
            {{ gracefulPending ? "已预约" : "等本句完成" }}
          </button>
        </div>
        <p
          v-else-if="queueActive && queueSummary"
          class="font-mono-num truncate whitespace-nowrap text-[11px] text-ink-secondary"
          title="当前队列速度、并行槽位与预计剩余时间"
        >
          {{ queueSummary }}
        </p>
      </div>

      <div class="flex shrink-0 items-center gap-1">
        <button
          type="button"
          class="flex h-7 w-7 items-center justify-center rounded-full border border-ink-line transition-colors hover:bg-ink-subtle hover:text-ink-text"
          :class="
            showShortcutsModal ? 'bg-ink-chip text-ink-text' : 'text-ink-secondary'
          "
          :aria-pressed="showShortcutsModal"
          title="快捷键速查（?）"
          aria-label="快捷键速查"
          @click="showShortcutsModal = !showShortcutsModal"
        >
          <Keyboard :size="14" :stroke-width="1.75" />
        </button>

        <TaskPopover />

        <button
          type="button"
          class="flex h-7 items-center gap-1.5 rounded-full border border-ink-line px-2.5 text-[11px] text-ink-secondary transition-colors hover:bg-ink-subtle hover:text-ink-text"
          title="配对移动端"
          @click="appStore.showPairModal = true"
        >
          <Smartphone :size="14" :stroke-width="1.75" />
          <span>配对</span>
        </button>

        <button
          type="button"
          class="flex h-7 items-center gap-1.5 rounded-full border border-ink-line px-2.5 text-[11px] text-ink-secondary transition-colors hover:bg-ink-subtle hover:text-ink-text"
          :title="`切换主题（当前：${themeLabel}）`"
          @click="cycleTheme"
        >
          <component :is="themeIcon" :size="14" :stroke-width="1.75" />
          <span>{{ themeLabel }}</span>
        </button>

        <button
          type="button"
          class="flex h-7 items-center gap-1.5 rounded-full border border-ink-line px-2.5 text-[11px] transition-colors hover:bg-ink-subtle hover:text-ink-text"
          :class="
            appStore.showLogDrawer
              ? 'bg-ink-chip text-ink-text'
              : 'text-ink-secondary'
          "
          :aria-pressed="appStore.showLogDrawer"
          title="运行日志"
          @click="appStore.showLogDrawer = !appStore.showLogDrawer"
        >
          <Terminal :size="14" :stroke-width="1.75" />
          <span>日志</span>
        </button>
      </div>
    </header>

    <div class="flex min-h-0 flex-1 overflow-hidden">
      <!-- Left sidebar -->
      <aside
        class="flex shrink-0 flex-col justify-between overflow-hidden border-r border-ink-line bg-ink-surface"
        :class="
          sidebarPane.dragging.value ? '' : 'transition-[width] duration-150'
        "
        :style="{
          width: sidebarCollapsed ? '64px' : `${sidebarPane.size.value}px`,
        }"
      >
        <nav
          class="flex min-h-0 flex-1 flex-col gap-4 overflow-y-auto px-2 py-3"
          aria-label="工作区导航"
        >
          <div
            v-for="group in NAV_GROUPS"
            :key="group.title"
            class="flex flex-col gap-0.5"
          >
            <p
              v-if="!sidebarCollapsed"
              class="px-2.5 pb-1 text-[11px] font-medium text-ink-tertiary"
            >
              {{ group.title }}
            </p>
            <button
              v-for="item in group.items"
              :key="item.key"
              type="button"
              class="flex w-full items-center gap-2.5 rounded-[10px] py-2 text-[12px] transition-colors"
              :class="[
                appStore.activeTab === item.key
                  ? 'bg-[var(--studio-accent-soft)] font-medium text-[var(--studio-accent)]'
                  : 'text-ink-secondary hover:bg-ink-subtle hover:text-ink-text',
                sidebarCollapsed ? 'justify-center px-0' : 'px-2.5',
              ]"
              :title="item.label"
              :aria-current="
                appStore.activeTab === item.key ? 'page' : undefined
              "
              @click="setActiveTab(item.key)"
            >
              <component
                :is="item.icon"
                :size="17"
                :stroke-width="1.75"
                class="shrink-0"
              />
              <span v-if="!sidebarCollapsed" class="truncate">
                {{ item.label }}
              </span>
            </button>
          </div>
        </nav>

        <div class="shrink-0 border-t border-ink-line p-2">
          <button
            type="button"
            class="flex w-full items-center gap-2.5 rounded-[10px] py-2 text-[12px] transition-colors"
            :class="[
              appStore.activeTab === SETTINGS_ITEM.key
                ? 'bg-[var(--studio-accent-soft)] font-medium text-[var(--studio-accent)]'
                : 'text-ink-secondary hover:bg-ink-subtle hover:text-ink-text',
              sidebarCollapsed ? 'justify-center px-0' : 'px-2.5',
            ]"
            :title="SETTINGS_ITEM.label"
            :aria-current="
              appStore.activeTab === SETTINGS_ITEM.key ? 'page' : undefined
            "
            @click="setActiveTab(SETTINGS_ITEM.key)"
          >
            <component
              :is="SETTINGS_ITEM.icon"
              :size="17"
              :stroke-width="1.75"
              class="shrink-0"
            />
            <span v-if="!sidebarCollapsed" class="truncate">
              {{ SETTINGS_ITEM.label }}
            </span>
          </button>

          <div
            v-if="!sidebarCollapsed"
            class="mt-2 space-y-1.5 border-t border-ink-line px-1.5 pt-2"
          >
            <p class="font-mono-num text-[10px] text-ink-tertiary">
              端口 :{{ port }}
            </p>
            <p
              v-if="queueSummary"
              class="font-mono-num truncate text-[10px] text-ink-secondary"
              :title="queueSummary"
            >
              {{ queueSummary }}
            </p>
            <p
              v-if="engineError"
              class="truncate text-[10px] text-ink-err"
              :title="engineError"
            >
              {{ engineError }}
            </p>
          </div>

          <div
            v-else
            class="mt-2 flex flex-col items-center gap-1 border-t border-ink-line pt-2"
          >
            <div
              class="flex h-7 w-7 items-center justify-center rounded-[8px] text-ink-tertiary transition-colors hover:bg-ink-subtle hover:text-ink-text"
              :title="`端口 :${port}`"
            >
              <Plug :size="13" :stroke-width="1.75" />
            </div>
            <div
              class="relative flex h-7 w-7 items-center justify-center rounded-[8px] text-ink-secondary transition-colors hover:bg-ink-subtle hover:text-ink-text"
              :title="appStore.engineStatus?.last_error || engineLabel"
            >
              <Activity :size="13" :stroke-width="1.75" />
              <span
                class="absolute right-1 top-1 h-1.5 w-1.5 rounded-full"
                :class="engineDot"
                aria-hidden="true"
              ></span>
            </div>
            <div
              class="flex h-7 w-7 items-center justify-center rounded-[8px] transition-colors hover:bg-ink-subtle"
              :class="queuePaused ? 'text-ink-warn' : 'text-ink-tertiary'"
              :title="queueSummary || '队列空闲'"
            >
              <Gauge :size="13" :stroke-width="1.75" />
            </div>
          </div>
        </div>
      </aside>

      <ResizeHandle
        v-if="!sidebarCollapsed"
        axis="x"
        :dragging="sidebarPane.dragging.value"
        aria-label="调整左侧导航栏宽度，双击恢复默认"
        @pointerdown="sidebarPane.onPointerDown"
        @keydown="sidebarPane.onKeyDown"
        @dblclick="sidebarPane.resetSize"
      />

      <!-- Active workspace -->
      <main
        class="flex min-h-0 min-w-0 flex-1 flex-col overflow-hidden select-text"
      >
        <div
          v-if="!appStore.ready"
          class="flex min-h-0 flex-1 flex-col items-center justify-center gap-4 bg-ink-bg px-6 text-center"
          role="status"
          aria-live="polite"
        >
          <div
            class="h-10 w-10 animate-pulse rounded-full border border-ink-line bg-ink-surface"
            aria-hidden="true"
          ></div>
          <div class="space-y-1.5">
            <p class="text-sm font-medium text-ink-text">
              正在初始化本地工作区…
            </p>
            <p class="text-xs text-ink-tertiary">
              正在读取桌面密钥与运行状态，请稍候
            </p>
          </div>
          <div
            class="flex w-full max-w-sm flex-col gap-2"
            aria-hidden="true"
          >
            <div class="h-2 animate-pulse rounded-full bg-ink-surface"></div>
            <div
              class="h-2 w-2/3 animate-pulse rounded-full bg-ink-surface"
            ></div>
          </div>
        </div>

        <template v-else>
          <KeepAlive>
            <component :is="activeViewComponent" v-bind="activeViewProps" />
          </KeepAlive>
        </template>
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
    <ShortcutsModal
      :open="showShortcutsModal"
      @close="showShortcutsModal = false"
    />

    <!-- Toasts -->
    <div
      class="pointer-events-none fixed bottom-4 right-4 z-[65] flex w-[320px] flex-col gap-2"
      aria-live="polite"
    >
      <div
        v-for="toast in appStore.toasts"
        :key="toast.id"
        class="pointer-events-auto flex items-start gap-2 rounded-xl border border-ink-line bg-ink-surface px-3 py-2 text-xs text-ink-text shadow-studio-md"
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
          class="flex h-5 w-5 shrink-0 items-center justify-center rounded-full text-ink-tertiary transition-colors hover:bg-ink-chip hover:text-ink-text"
          aria-label="关闭提示"
          @click="dismissToast(toast.id)"
        >
          <X :size="13" :stroke-width="1.75" />
        </button>
      </div>
    </div>
  </div>
</template>
