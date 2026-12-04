import { reactive } from "vue";

import {
  api,
  initDesktopSecret,
  type DesktopConfigResponse,
  type DesktopConfigValues,
  type DesktopTask,
  type EngineStatus,
  type MetricsResponse,
} from "../api/client";

export type AppTab =
  | "playground"
  | "library"
  | "proofing"
  | "voices"
  | "cast"
  | "settings";
export type ThemeMode = "light" | "dark" | "system";
export type ToastTone = "info" | "ok" | "warn" | "err";

export interface AppToast {
  id: number;
  text: string;
  tone: ToastTone;
}

export interface AppState {
  activeTab: AppTab;
  theme: ThemeMode;
  sidebarCollapsed: boolean;
  selectedBookHash: string;
  selectedContentDigest: string;
  engineStatus: EngineStatus | null;
  metrics: MetricsResponse | null;
  tasks: DesktopTask[];
  configData: DesktopConfigResponse | null;
  toasts: AppToast[];
  showPairModal: boolean;
  showLogDrawer: boolean;
  showFirstRunWizard: boolean;
}

const THEME_STORAGE_KEY = "inkpaper.theme";
const ACTIVE_TAB_STORAGE_KEY = "studio.lastTab";
const SIDEBAR_STORAGE_KEY = "studio.sidebarCollapsed";
const DEFAULT_ACTIVE_TAB: AppTab = "playground";
const APP_TABS: readonly AppTab[] = [
  "playground",
  "library",
  "proofing",
  "voices",
  "cast",
  "settings",
];
const POLL_INTERVAL_MS = 3000;
const TOAST_DURATION_MS = 3200;

const prefersDark =
  typeof window !== "undefined" && typeof window.matchMedia === "function"
    ? window.matchMedia("(prefers-color-scheme: dark)")
    : null;

function persistTheme(theme: ThemeMode): void {
  try {
    localStorage.setItem(THEME_STORAGE_KEY, theme);
  } catch {
    // Persisting the preference is best effort.
  }
}

/** Read the stored theme, migrating the legacy paper / ink-night names. */
export function readStoredTheme(): ThemeMode {
  try {
    const value = localStorage.getItem(THEME_STORAGE_KEY);
    if (value === "light" || value === "dark" || value === "system") {
      return value;
    }
    if (value === "paper") {
      persistTheme("light");
      return "light";
    }
    if (value === "ink-night") {
      persistTheme("dark");
      return "dark";
    }
  } catch {
    // Storage can be unavailable in a private/frozen webview.
  }
  return "system";
}

function readStoredTab(): AppTab {
  try {
    const value = localStorage.getItem(ACTIVE_TAB_STORAGE_KEY);
    if (value !== null && (APP_TABS as readonly string[]).includes(value)) {
      return value as AppTab;
    }
  } catch {
    // Storage can be unavailable in a private/frozen webview.
  }
  return DEFAULT_ACTIVE_TAB;
}

function readStoredSidebarCollapsed(): boolean {
  try {
    return localStorage.getItem(SIDEBAR_STORAGE_KEY) === "true";
  } catch {
    return false;
  }
}

export const appStore = reactive<AppState>({
  activeTab: readStoredTab(),
  theme: readStoredTheme(),
  sidebarCollapsed: readStoredSidebarCollapsed(),
  selectedBookHash: "",
  selectedContentDigest: "",
  engineStatus: null,
  metrics: null,
  tasks: [],
  configData: null,
  toasts: [],
  showPairModal: false,
  showLogDrawer: false,
  showFirstRunWizard: false,
});

// ---------------------------------------------------------------------------
// Theme
// ---------------------------------------------------------------------------

/** Resolve light / dark from the mode and mirror it onto the document root. */
export function resolvedTheme(): "light" | "dark" {
  const resolved =
    appStore.theme === "system"
      ? prefersDark?.matches
        ? "dark"
        : "light"
      : appStore.theme;
  if (typeof document !== "undefined") {
    document.documentElement.dataset.theme = resolved;
  }
  return resolved;
}

/** Apply the resolved light / dark theme to the document root. */
export function applyTheme(): void {
  resolvedTheme();
}

export function setTheme(theme: ThemeMode): void {
  appStore.theme = theme;
  persistTheme(theme);
  applyTheme();
}

prefersDark?.addEventListener("change", applyTheme);

// ---------------------------------------------------------------------------
// Toasts
// ---------------------------------------------------------------------------

let nextToastId = 0;

export function dismissToast(id: number): void {
  const index = appStore.toasts.findIndex((toast) => toast.id === id);
  if (index >= 0) {
    appStore.toasts.splice(index, 1);
  }
}

export function pushToast(
  text: string,
  tone: ToastTone = "info",
): number {
  const id = ++nextToastId;
  appStore.toasts.push({ id, text, tone });
  window.setTimeout(() => dismissToast(id), TOAST_DURATION_MS);
  return id;
}

// ---------------------------------------------------------------------------
// Selection / navigation
// ---------------------------------------------------------------------------

export function setActiveTab(tab: AppTab): void {
  appStore.activeTab = tab;
  try {
    localStorage.setItem(ACTIVE_TAB_STORAGE_KEY, tab);
  } catch {
    // Persisting the tab is best effort.
  }
}

export function setSidebarCollapsed(collapsed: boolean): void {
  appStore.sidebarCollapsed = collapsed;
  try {
    localStorage.setItem(SIDEBAR_STORAGE_KEY, String(collapsed));
  } catch {
    // Persisting the sidebar state is best effort.
  }
}

export function jumpToProofing(
  bookHash: string,
  contentDigest: string,
): void {
  appStore.selectedBookHash = bookHash;
  appStore.selectedContentDigest = contentDigest;
  setActiveTab("proofing");
}

export function jumpToCast(bookHash: string): void {
  appStore.selectedBookHash = bookHash;
  appStore.selectedContentDigest = "";
  setActiveTab("cast");
}

// ---------------------------------------------------------------------------
// Bootstrap / polling
// ---------------------------------------------------------------------------

let pollTimer: number | null = null;

function isLocalEngineUrl(raw: unknown): boolean {
  const value = String(raw ?? "").trim();
  if (!value) {
    return true;
  }
  try {
    const host = new URL(value).hostname.toLowerCase();
    return host === "127.0.0.1" || host === "localhost" || host === "::1";
  } catch {
    return false;
  }
}

/** First-run wizard: local breeze-cpp mode missing its binary or model path. */
export function needsFirstRunWizard(
  config: DesktopConfigValues | null | undefined,
): boolean {
  if (!config) {
    return false;
  }
  const provider = String(config.tts_provider ?? "")
    .trim()
    .toLowerCase();
  if (provider !== "breeze-cpp" || !isLocalEngineUrl(config.breeze_server_url)) {
    return false;
  }
  const blank = (value: unknown): boolean => !String(value ?? "").trim();
  return blank(config.breeze_server_bin) || blank(config.breeze_model_path);
}

export async function refreshConfig(): Promise<DesktopConfigResponse | null> {
  try {
    appStore.configData = await api.desktop.getConfig();
  } catch {
    // The desktop API is unavailable in a plain browser; keep the last value.
  }
  return appStore.configData;
}

export async function refreshEngineStatus(): Promise<EngineStatus | null> {
  try {
    appStore.engineStatus = await api.desktop.engineStatus();
  } catch {
    // Polling failures leave the previous snapshot in place.
  }
  return appStore.engineStatus;
}

export async function refreshMetrics(): Promise<MetricsResponse | null> {
  try {
    appStore.metrics = await api.desktop.metrics();
  } catch {
    // Polling failures leave the previous snapshot in place.
  }
  return appStore.metrics;
}

export async function refreshTasks(): Promise<DesktopTask[]> {
  try {
    const response = await api.desktop.listTasks();
    appStore.tasks = response.tasks;
  } catch {
    // Polling failures leave the previous snapshot in place.
  }
  return appStore.tasks;
}

export function stopPolling(): void {
  if (pollTimer !== null) {
    window.clearInterval(pollTimer);
    pollTimer = null;
  }
}

/** Start the single 3-second runtime poll, replacing any previous timer. */
export function startPolling(intervalMs: number = POLL_INTERVAL_MS): void {
  stopPolling();
  pollTimer = window.setInterval(() => {
    void Promise.all([
      refreshEngineStatus(),
      refreshMetrics(),
      refreshTasks(),
    ]);
  }, intervalMs);
}

/**
 * Initialise the desktop shell: secret, config, runtime snapshot, first-run
 * detection and the shared polling loop.
 */
export async function bootstrap(): Promise<void> {
  applyTheme();
  try {
    await initDesktopSecret();
  } catch {
    // Running in a plain browser without pywebview is supported.
  }
  await refreshConfig();
  await Promise.all([refreshEngineStatus(), refreshMetrics(), refreshTasks()]);
  appStore.showFirstRunWizard = needsFirstRunWizard(
    appStore.configData?.config,
  );
  startPolling();
}
