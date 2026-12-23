import { reactive } from "vue";

import {
  ApiError,
  api,
  initDesktopSecret,
  type BookSummary,
  type DesktopConfigResponse,
  type DesktopConfigValues,
  type DesktopTask,
  type EngineStatus,
  type MetricsResponse,
  type VoiceProfile,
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
  ready: boolean;
  activeTab: AppTab;
  theme: ThemeMode;
  sidebarCollapsed: boolean;
  selectedBookHash: string;
  selectedContentDigest: string;
  engineStatus: EngineStatus | null;
  metrics: MetricsResponse | null;
  tasks: DesktopTask[];
  voices: VoiceProfile[];
  voiceNameById: Record<string, string>;
  books: BookSummary[];
  backendOffline: boolean;
  consecutivePollFailures: number;
  needsEngineRestart: boolean;
  needsAppRestart: boolean;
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
const HIDDEN_POLL_INTERVAL_MS = 15000;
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
  ready: false,
  activeTab: readStoredTab(),
  theme: readStoredTheme(),
  sidebarCollapsed: readStoredSidebarCollapsed(),
  selectedBookHash: "",
  selectedContentDigest: "",
  engineStatus: null,
  metrics: null,
  tasks: [],
  voices: [],
  voiceNameById: {},
  books: [],
  backendOffline: false,
  consecutivePollFailures: 0,
  needsEngineRestart: false,
  needsAppRestart: false,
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
let pollIntervalMs = POLL_INTERVAL_MS;
let pollGeneration = 0;
let activePollRound: Promise<void> | null = null;

let voicesInflight: Promise<VoiceProfile[]> | null = null;
let booksInflight: Promise<BookSummary[]> | null = null;
let voicesLoadedOnce = false;
let booksLoadedOnce = false;

interface PollOutcome {
  success: boolean;
  offline: boolean;
}

let enginePollOutcome: PollOutcome = { success: false, offline: false };
let metricsPollOutcome: PollOutcome = { success: false, offline: false };

/**
 * Distinguish a genuinely unreachable backend from an authenticated API error.
 * Auth/permission failures (401/403) and other 4xx responses mean the backend
 * is reachable, so they must never raise the offline banner.
 */
function isOfflineError(error: unknown): boolean {
  if (error instanceof ApiError) {
    return error.status === 0 || error.status >= 500;
  }
  return true;
}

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

/**
 * Resolve a human-readable voice name from the full catalogue (active and
 * archived), falling back to a persisted display name, then to the raw id.
 */
export function resolveVoiceDisplayName(
  voiceId: string | null | undefined,
  fallbackName?: string | null,
): string {
  const id = (voiceId ?? "").trim();
  if (id) {
    const catalogName = appStore.voiceNameById[id];
    if (catalogName && catalogName.trim()) {
      return catalogName.trim();
    }
  }
  const fallback = (fallbackName ?? "").trim();
  if (fallback && fallback !== id) {
    return fallback;
  }
  return id;
}

/**
 * Load the shared voice catalogue, deduplicating concurrent requests and
 * reusing the cached value unless `force` is set.
 *
 * The mapping keeps every voice (including archived ones) so cast rows bound
 * to old voices still show a Chinese name, while `appStore.voices` only lists
 * active voices so pickers stay unchanged.
 */
export async function refreshVoices(force = false): Promise<VoiceProfile[]> {
  if (voicesInflight) {
    return voicesInflight;
  }
  if (!force && voicesLoadedOnce && appStore.voices.length > 0) {
    return appStore.voices;
  }
  const pending = (async (): Promise<VoiceProfile[]> => {
    try {
      const response = await api.v1.listVoices({
        page_size: 500,
        include_archived: true,
      });
      const nameById: Record<string, string> = {};
      const active: VoiceProfile[] = [];
      for (const voice of response.voices) {
        const voiceId = String(voice.voice_id ?? "").trim();
        if (voiceId) {
          nameById[voiceId] = String(voice.name ?? "").trim() || voiceId;
        }
        if (!voice.archived) {
          active.push(voice);
        }
      }
      appStore.voiceNameById = nameById;
      appStore.voices = active;
      voicesLoadedOnce = true;
    } catch {
      // Keep the previous catalogue when a refresh fails.
    }
    return appStore.voices;
  })();
  voicesInflight = pending;
  try {
    return await pending;
  } finally {
    if (voicesInflight === pending) {
      voicesInflight = null;
    }
  }
}

/**
 * Load the shared book catalogue, deduplicating concurrent requests and
 * reusing the cached value unless `force` is set.
 */
export async function refreshBooks(force = false): Promise<BookSummary[]> {
  if (booksInflight) {
    return booksInflight;
  }
  if (!force && booksLoadedOnce && appStore.books.length > 0) {
    return appStore.books;
  }
  const pending = (async (): Promise<BookSummary[]> => {
    try {
      const response = await api.studio.listBooks();
      appStore.books = response.books;
      booksLoadedOnce = true;
    } catch {
      // Keep the previous catalogue when a refresh fails.
    }
    return appStore.books;
  })();
  booksInflight = pending;
  try {
    return await pending;
  } finally {
    if (booksInflight === pending) {
      booksInflight = null;
    }
  }
}

export async function refreshEngineStatus(): Promise<EngineStatus | null> {
  try {
    appStore.engineStatus = await api.desktop.engineStatus();
    enginePollOutcome = { success: true, offline: false };
  } catch (error) {
    enginePollOutcome = { success: false, offline: isOfflineError(error) };
  }
  return appStore.engineStatus;
}

export async function refreshMetrics(): Promise<MetricsResponse | null> {
  try {
    appStore.metrics = await api.desktop.metrics();
    metricsPollOutcome = { success: true, offline: false };
  } catch (error) {
    metricsPollOutcome = { success: false, offline: isOfflineError(error) };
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

function clearPollTimer(): void {
  if (pollTimer !== null) {
    window.clearTimeout(pollTimer);
    pollTimer = null;
  }
}

function schedulePoll(delayMs: number): void {
  clearPollTimer();
  pollTimer = window.setTimeout(() => {
    pollTimer = null;
    void runPollRound();
  }, delayMs);
}

/**
 * Run one polling round and only schedule the next one once every request has
 * settled, so slow responses can never pile up behind a fixed interval.
 */
function runPollRound(): Promise<void> {
  if (activePollRound) {
    return activePollRound;
  }
  const generation = pollGeneration;
  const round = (async (): Promise<void> => {
    try {
      await Promise.all([
        refreshEngineStatus(),
        refreshMetrics(),
        refreshTasks(),
      ]);
      if (generation !== pollGeneration) {
        return;
      }
      if (enginePollOutcome.success || metricsPollOutcome.success) {
        appStore.consecutivePollFailures = 0;
        appStore.backendOffline = false;
      } else if (enginePollOutcome.offline && metricsPollOutcome.offline) {
        appStore.consecutivePollFailures += 1;
        if (appStore.consecutivePollFailures >= 3) {
          appStore.backendOffline = true;
        }
      }
    } finally {
      activePollRound = null;
      if (generation === pollGeneration) {
        schedulePoll(pollIntervalMs);
      }
    }
  })();
  activePollRound = round;
  return round;
}

function handleVisibilityChange(): void {
  if (typeof document === "undefined") {
    return;
  }
  if (document.hidden) {
    pollIntervalMs = HIDDEN_POLL_INTERVAL_MS;
    schedulePoll(pollIntervalMs);
    return;
  }
  pollIntervalMs = POLL_INTERVAL_MS;
  clearPollTimer();
  void runPollRound();
}

export function stopPolling(): void {
  pollGeneration += 1;
  clearPollTimer();
  if (typeof document !== "undefined") {
    document.removeEventListener("visibilitychange", handleVisibilityChange);
  }
}

/** Start the single runtime poll, replacing any previous timer. */
export function startPolling(intervalMs: number = POLL_INTERVAL_MS): void {
  stopPolling();
  pollIntervalMs =
    typeof document !== "undefined" && document.hidden
      ? HIDDEN_POLL_INTERVAL_MS
      : intervalMs;
  if (typeof document !== "undefined") {
    document.addEventListener("visibilitychange", handleVisibilityChange);
  }
  schedulePoll(pollIntervalMs);
}

/**
 * Initialise the desktop shell: secret, config, runtime snapshot, first-run
 * detection and the shared polling loop.
 */
export async function bootstrap(): Promise<void> {
  try {
    applyTheme();
    await initDesktopSecret().catch(() => "");
    await refreshConfig();
    await Promise.all([refreshEngineStatus(), refreshMetrics(), refreshTasks()]);
    appStore.showFirstRunWizard = needsFirstRunWizard(
      appStore.configData?.config,
    );
    startPolling();
  } finally {
    appStore.ready = true;
  }
}
