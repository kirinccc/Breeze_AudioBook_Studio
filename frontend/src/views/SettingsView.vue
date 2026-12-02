<script setup lang="ts">
import { computed, onMounted, reactive, ref } from "vue";

import {
  api,
  bridge,
  type DesktopConfigValues,
  type LlmTestRequest,
} from "../api/client";
import InkSwitch from "../components/InkSwitch.vue";
import {
  appStore,
  pushToast,
  refreshConfig,
  refreshEngineStatus,
  setTheme,
  type ThemeMode,
} from "../stores/appStore";

type PathField =
  | "breeze_server_bin"
  | "breeze_model_path"
  | "voices_dir"
  | "data_dir"
  | "ffmpeg_bin";

interface SettingsForm {
  tts_provider: string;
  auto_start_engine: boolean;
  breeze_server_bin: string;
  breeze_model_path: string;
  voices_dir: string;
  data_dir: string;
  ffmpeg_bin: string;
  breeze_server_url: string;
  breeze_ws_port: number;
  compat_tts_base_url: string;
  compat_tts_model: string;
  compat_tts_format: string;
  llm_base_url: string;
  llm_model: string;
  llm_timeout_sec: number;
  tts_parallel_slots: number;
  director_prefetch_chapters: number;
  max_segment_chars: number;
  max_quality_retries: number;
  asr_check_mode: string;
  port: number;
  minimize_to_tray: boolean;
}

const PROVIDERS = [
  { value: "breeze-cpp", label: "本地引擎 (breeze-cpp)" },
  { value: "openai-compat", label: "远端 / 兼容接口 (openai-compat)" },
];

const THEMES: { value: ThemeMode; label: string }[] = [
  { value: "paper", label: "素纸" },
  { value: "ink-night", label: "墨夜" },
  { value: "system", label: "跟随系统" },
];

const ASR_MODES = [
  { value: "off", label: "off 关闭" },
  { value: "selective", label: "selective 抽查" },
  { value: "all", label: "all 全检" },
];

const COMPAT_FORMATS = ["wav", "mp3", "pcm"];

const form = reactive<SettingsForm>({
  tts_provider: "breeze-cpp",
  auto_start_engine: true,
  breeze_server_bin: "",
  breeze_model_path: "",
  voices_dir: "",
  data_dir: "",
  ffmpeg_bin: "",
  breeze_server_url: "http://127.0.0.1:8080",
  breeze_ws_port: 8090,
  compat_tts_base_url: "",
  compat_tts_model: "tts-1",
  compat_tts_format: "wav",
  llm_base_url: "",
  llm_model: "",
  llm_timeout_sec: 75,
  tts_parallel_slots: 1,
  director_prefetch_chapters: 1,
  max_segment_chars: 150,
  max_quality_retries: 3,
  asr_check_mode: "off",
  port: 8081,
  minimize_to_tray: true,
});

const loading = ref(true);
const loadError = ref("");
const saving = ref(false);
const configPath = ref("");

const llmApiKey = ref("");
const compatApiKey = ref("");
const studioToken = ref("");
const clearLlmKey = ref(false);
const clearCompatKey = ref(false);
const clearStudioToken = ref(false);
const hasLlmKey = ref(false);
const hasCompatKey = ref(false);
const hasStudioToken = ref(false);
const llmKeyMask = ref("");
const compatKeyMask = ref("");
const studioTokenMask = ref("");

const autostart = ref(false);
const autostartBusy = ref(false);
const autostartSupported = ref(false);

const testingLlm = ref(false);
const llmTestResult = ref<{ ok: boolean; text: string } | null>(null);

const needsEngineRestart = ref(false);
const needsAppRestart = ref(false);
const restartingEngine = ref(false);

const isCompat = computed(() => form.tts_provider === "openai-compat");
const tokenStatus = computed(() => {
  if (clearStudioToken.value) {
    return "访问 Token 已清除，保存后生效";
  }
  return hasStudioToken.value || studioToken.value
    ? "访问 Token 已设置"
    : "未设置访问 Token，局域网内免密访问";
});

function errorText(error: unknown): string {
  return error instanceof Error ? error.message : String(error);
}

function toNumber(value: unknown, fallback: number): number {
  if (value === null || value === undefined) {
    return fallback;
  }
  if (typeof value === "string" && !value.trim()) {
    return fallback;
  }
  const parsed = Number(value);
  return Number.isFinite(parsed) ? parsed : fallback;
}

function clampInt(
  value: unknown,
  min: number,
  max: number,
  fallback: number,
): number {
  if (value === null || value === undefined) {
    return fallback;
  }
  if (typeof value === "string" && !value.trim()) {
    return fallback;
  }
  const parsed = Number(value);
  if (!Number.isFinite(parsed)) {
    return fallback;
  }
  return Math.min(max, Math.max(min, Math.round(parsed)));
}

function applyConfig(config: DesktopConfigValues): void {
  form.tts_provider = String(config.tts_provider ?? "breeze-cpp");
  if (form.tts_provider !== "openai-compat") {
    form.tts_provider = "breeze-cpp";
  }
  form.auto_start_engine = config.auto_start_engine !== false;
  form.breeze_server_bin = String(config.breeze_server_bin ?? "");
  form.breeze_model_path = String(config.breeze_model_path ?? "");
  form.voices_dir = String(config.voices_dir ?? "");
  form.data_dir = String(config.data_dir ?? "");
  form.ffmpeg_bin = String(config.ffmpeg_bin ?? "");
  form.breeze_server_url = String(config.breeze_server_url ?? "");
  form.breeze_ws_port = clampInt(config.breeze_ws_port, 1, 65535, 8090);
  form.compat_tts_base_url = String(config.compat_tts_base_url ?? "");
  form.compat_tts_model = String(config.compat_tts_model ?? "tts-1");
  form.compat_tts_format =
    String(config.compat_tts_format ?? "wav") || "wav";
  form.llm_base_url = String(config.llm_base_url ?? "");
  form.llm_model = String(config.llm_model ?? "");
  form.llm_timeout_sec = toNumber(config.llm_timeout_sec, 75);
  form.tts_parallel_slots = clampInt(config.tts_parallel_slots, 1, 4, 1);
  form.director_prefetch_chapters = clampInt(
    config.director_prefetch_chapters,
    0,
    3,
    1,
  );
  form.max_segment_chars = clampInt(config.max_segment_chars, 20, 2000, 150);
  form.max_quality_retries = clampInt(config.max_quality_retries, 0, 10, 3);
  form.asr_check_mode = ["off", "selective", "all"].includes(
    String(config.asr_check_mode ?? ""),
  )
    ? String(config.asr_check_mode)
    : "off";
  form.port = clampInt(config.port, 1, 65535, 8081);
  form.minimize_to_tray = config.minimize_to_tray !== false;

  hasLlmKey.value = Boolean(config.has_llm_api_key);
  hasCompatKey.value = Boolean(config.has_compat_tts_api_key);
  hasStudioToken.value = Boolean(config.has_studio_token);
  llmKeyMask.value = String(config.llm_api_key_masked ?? "");
  compatKeyMask.value = String(config.compat_tts_api_key_masked ?? "");
  studioTokenMask.value = String(config.studio_token_masked ?? "");
  llmApiKey.value = "";
  compatApiKey.value = "";
  studioToken.value = "";
  clearLlmKey.value = false;
  clearCompatKey.value = false;
  clearStudioToken.value = false;
  llmTestResult.value = null;
}

async function loadConfig(): Promise<void> {
  loading.value = true;
  loadError.value = "";
  try {
    const response = await api.desktop.getConfig();
    appStore.configData = response;
    configPath.value = response.configPath;
    applyConfig(response.config);
  } catch (error) {
    loadError.value = errorText(error);
    pushToast(`读取设置失败：${loadError.value}`, "err");
  } finally {
    loading.value = false;
  }
}

async function loadAutostart(): Promise<void> {
  autostartSupported.value = bridge.isAvailable();
  if (!autostartSupported.value) {
    return;
  }
  autostart.value = Boolean(await bridge.getAutostart());
}

async function choosePath(
  field: PathField,
  mode: "file" | "dir",
  title: string,
  fileTypes?: string[],
): Promise<void> {
  if (!bridge.isAvailable()) {
    pushToast("文件选择仅在桌面客户端内可用", "info");
    return;
  }
  const picked =
    mode === "file"
      ? await bridge.pickFile(title, fileTypes)
      : await bridge.pickDirectory(title);
  if (picked) {
    form[field] = picked;
  }
}

function toggleClearLlmKey(): void {
  clearLlmKey.value = !clearLlmKey.value;
  llmApiKey.value = "";
}

function toggleClearCompatKey(): void {
  clearCompatKey.value = !clearCompatKey.value;
  compatApiKey.value = "";
}

function generateStudioToken(): void {
  const alphabet =
    "ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789-_";
  const bytes = new Uint8Array(24);
  crypto.getRandomValues(bytes);
  studioToken.value = Array.from(
    bytes,
    (byte) => alphabet[byte % alphabet.length],
  ).join("");
  clearStudioToken.value = false;
}

function clearStudioTokenField(): void {
  studioToken.value = "";
  clearStudioToken.value = true;
}

async function testLlmConnection(): Promise<void> {
  if (testingLlm.value) {
    return;
  }
  testingLlm.value = true;
  llmTestResult.value = null;
  try {
    const payload: LlmTestRequest = {
      llm_base_url: form.llm_base_url.trim(),
      llm_model: form.llm_model.trim(),
      llm_timeout_sec: Math.max(1, toNumber(form.llm_timeout_sec, 75)),
    };
    if (llmApiKey.value.trim()) {
      payload.llm_api_key = llmApiKey.value.trim();
    }
    const result = await api.desktop.testLlm(payload);
    llmTestResult.value = result.ok
      ? {
          ok: true,
          text: `连通正常 · ${result.latencyMs} ms${
            result.model ? ` · ${result.model}` : ""
          }`,
        }
      : { ok: false, text: result.error || "连通失败" };
  } catch (error) {
    llmTestResult.value = { ok: false, text: errorText(error) };
  } finally {
    testingLlm.value = false;
  }
}

function buildPatch(): Record<string, unknown> {
  const patch: Record<string, unknown> = {
    tts_provider: form.tts_provider,
    auto_start_engine: form.auto_start_engine,
    breeze_server_bin: form.breeze_server_bin.trim(),
    breeze_model_path: form.breeze_model_path.trim(),
    voices_dir: form.voices_dir.trim(),
    data_dir: form.data_dir.trim(),
    ffmpeg_bin: form.ffmpeg_bin.trim(),
    breeze_server_url: form.breeze_server_url.trim(),
    breeze_ws_port: clampInt(form.breeze_ws_port, 1, 65535, 8090),
    compat_tts_base_url: form.compat_tts_base_url.trim(),
    compat_tts_model: form.compat_tts_model.trim(),
    compat_tts_format: form.compat_tts_format,
    llm_base_url: form.llm_base_url.trim(),
    llm_model: form.llm_model.trim(),
    llm_timeout_sec: Math.max(1, toNumber(form.llm_timeout_sec, 75)),
    tts_parallel_slots: clampInt(form.tts_parallel_slots, 1, 4, 1),
    director_prefetch_chapters: clampInt(
      form.director_prefetch_chapters,
      0,
      3,
      1,
    ),
    max_segment_chars: clampInt(form.max_segment_chars, 20, 2000, 150),
    max_quality_retries: clampInt(form.max_quality_retries, 0, 10, 3),
    asr_check_mode: form.asr_check_mode,
    port: clampInt(form.port, 1, 65535, 8081),
    theme: appStore.theme,
    minimize_to_tray: form.minimize_to_tray,
  };
  if (clearLlmKey.value) {
    patch.clear_llm_api_key = true;
  } else if (llmApiKey.value.trim()) {
    patch.llm_api_key = llmApiKey.value.trim();
  }
  if (clearCompatKey.value) {
    patch.clear_compat_tts_api_key = true;
  } else if (compatApiKey.value.trim()) {
    patch.compat_tts_api_key = compatApiKey.value.trim();
  }
  if (clearStudioToken.value) {
    patch.clear_studio_token = true;
  } else if (studioToken.value.trim()) {
    patch.studio_token = studioToken.value.trim();
  }
  return patch;
}

async function save(): Promise<void> {
  if (saving.value || loading.value) {
    return;
  }
  saving.value = true;
  needsEngineRestart.value = false;
  needsAppRestart.value = false;
  try {
    const result = await api.desktop.saveConfig(buildPatch());
    applyConfig(result.config);
    await refreshConfig();
    needsEngineRestart.value = result.needs_engine_restart;
    needsAppRestart.value = result.needs_app_restart;
    pushToast("设置已保存", "ok");
  } catch (error) {
    pushToast(`保存失败：${errorText(error)}`, "err");
  } finally {
    saving.value = false;
  }
}

async function restartEngine(): Promise<void> {
  if (restartingEngine.value) {
    return;
  }
  restartingEngine.value = true;
  try {
    await api.desktop.engineAction("restart");
    await Promise.all([refreshEngineStatus(), refreshConfig()]);
    needsEngineRestart.value = false;
    pushToast("本地引擎已重启", "ok");
  } catch (error) {
    pushToast(`重启引擎失败：${errorText(error)}`, "err");
  } finally {
    restartingEngine.value = false;
  }
}

async function onAutostartChange(enabled: boolean): Promise<void> {
  if (autostartBusy.value) {
    return;
  }
  if (!autostartSupported.value) {
    pushToast("开机自启仅在桌面客户端内可设置", "info");
    return;
  }
  autostartBusy.value = true;
  try {
    const result = await bridge.setAutostart(enabled);
    autostart.value = result;
    const applied = result === enabled;
    pushToast(
      applied
        ? enabled
          ? "已开启 Windows 开机自启"
          : "已关闭 Windows 开机自启"
        : "开机自启状态未能更新",
      applied ? "ok" : "warn",
    );
  } finally {
    autostartBusy.value = false;
  }
}

onMounted(() => {
  void Promise.all([loadConfig(), loadAutostart()]);
});
</script>

<template>
  <section class="flex h-full min-h-0 flex-col bg-ink-bg text-ink-text">
    <header
      class="sticky top-0 z-10 shrink-0 border-b border-ink-line bg-ink-surface px-4 py-2.5"
    >
      <div class="flex flex-wrap items-center gap-2">
        <div class="min-w-0">
          <h2 class="font-serif-book text-base">系统设置</h2>
          <p
            class="font-mono-num mt-0.5 max-w-[520px] truncate text-[11px] text-ink-secondary"
            :title="configPath"
          >
            {{ configPath || "config.yaml" }}
          </p>
        </div>
        <div class="ml-auto flex items-center gap-2">
          <span v-if="saving" class="text-[11px] text-ink-secondary">
            正在保存…
          </span>
          <button
            type="button"
            class="ink-btn ink-btn-solid px-3 py-1.5 text-xs"
            :disabled="loading || saving || Boolean(loadError)"
            @click="save"
          >
            保存设置
          </button>
        </div>
      </div>
    </header>

    <div class="min-h-0 flex-1 overflow-y-auto px-4 py-3.5">
      <p
        v-if="loading"
        class="font-serif-book py-16 text-center text-sm text-ink-secondary"
      >
        正在读取设置…
      </p>

      <div
        v-else-if="loadError"
        class="ink-card flex flex-wrap items-center gap-3 p-4"
      >
        <p class="min-w-0 flex-1 text-xs text-ink-err">
          读取设置失败：{{ loadError }}
        </p>
        <button
          type="button"
          class="ink-btn px-2.5 py-1 text-xs"
          @click="loadConfig"
        >
          重试
        </button>
      </div>

      <div v-else class="mx-auto flex max-w-4xl flex-col gap-3.5">
        <div
          v-if="needsEngineRestart"
          class="flex flex-wrap items-center gap-2 rounded border border-ink-line bg-ink-subtle px-3 py-2 text-[11px] text-ink-warn"
        >
          <span class="h-1.5 w-1.5 rounded-full bg-ink-warn" aria-hidden="true"></span>
          <span class="min-w-0 flex-1">部分设置需重启引擎后生效。</span>
          <button
            type="button"
            class="ink-btn px-2 py-0.5 text-[11px] text-ink-text"
            :disabled="restartingEngine"
            @click="restartEngine"
          >
            {{ restartingEngine ? "正在重启…" : "立即重启引擎" }}
          </button>
        </div>
        <div
          v-if="needsAppRestart"
          class="flex flex-wrap items-center gap-2 rounded border border-ink-line bg-ink-subtle px-3 py-2 text-[11px] text-ink-warn"
        >
          <span class="h-1.5 w-1.5 rounded-full bg-ink-warn" aria-hidden="true"></span>
          <span class="min-w-0 flex-1">
            配置已保存，部分设置需重启桌面端生效。
          </span>
        </div>

        <!-- 1. 引擎与路径 -->
        <section class="ink-card">
          <header
            class="flex flex-wrap items-center gap-2 border-b border-ink-line px-4 py-2.5"
          >
            <h3 class="font-serif-book text-sm">引擎与路径</h3>
            <p class="text-[11px] text-ink-secondary">
              TTS 推理后端与本地资源位置
            </p>
          </header>
          <div class="grid gap-4 p-4 lg:grid-cols-2">
            <div class="field lg:col-span-2">
              <div class="field-head">
                <span class="field-label">推理引擎模式</span>
                <span class="tier-pill">需重启客户端</span>
              </div>
              <div class="segmented" role="group" aria-label="推理引擎模式">
                <button
                  v-for="provider in PROVIDERS"
                  :key="provider.value"
                  type="button"
                  class="segment"
                  :class="{ 'is-active': form.tts_provider === provider.value }"
                  :aria-pressed="form.tts_provider === provider.value"
                  @click="form.tts_provider = provider.value"
                >
                  {{ provider.label }}
                </button>
              </div>
              <p class="helper">
                本地引擎走 breeze-cpp；远端模式走 OpenAI 兼容的 TTS 接口。
              </p>
            </div>

            <div
              class="flex items-center justify-between gap-3 rounded border border-ink-line px-3 py-2 lg:col-span-2"
            >
              <div class="min-w-0">
                <p class="text-xs text-ink-text">
                  启动客户端时自动拉起本地推理引擎
                </p>
                <p class="helper mt-0.5">
                  关闭后 0 显存轻量运行，按需在顶栏手动启停
                </p>
              </div>
              <div class="flex shrink-0 items-center gap-2">
                <span class="tier-pill">即时生效</span>
                <InkSwitch
                  v-model="form.auto_start_engine"
                  aria-label="启动客户端时自动拉起本地推理引擎"
                />
              </div>
            </div>

            <div class="field lg:col-span-2">
              <div class="field-head">
                <span class="field-label">breeze-server 可执行文件</span>
                <span class="tier-pill">需重启引擎</span>
              </div>
              <div class="flex items-center gap-1.5">
                <input
                  v-model="form.breeze_server_bin"
                  type="text"
                  class="ink-input font-mono-num min-w-0 flex-1 text-[12px]"
                  spellcheck="false"
                  placeholder="C:\path\to\breeze-server.exe"
                />
                <button
                  type="button"
                  class="ink-btn shrink-0 px-2.5 py-1.5 text-xs"
                  @click="
                    choosePath('breeze_server_bin', 'file', '选择 breeze-server.exe', [
                      'Executable (*.exe)',
                      'All files (*.*)',
                    ])
                  "
                >
                  选择
                </button>
              </div>
            </div>

            <div class="field lg:col-span-2">
              <div class="field-head">
                <span class="field-label">GGUF 模型文件</span>
                <span class="tier-pill">需重启引擎</span>
              </div>
              <div class="flex items-center gap-1.5">
                <input
                  v-model="form.breeze_model_path"
                  type="text"
                  class="ink-input font-mono-num min-w-0 flex-1 text-[12px]"
                  spellcheck="false"
                  placeholder="C:\path\to\model.gguf"
                />
                <button
                  type="button"
                  class="ink-btn shrink-0 px-2.5 py-1.5 text-xs"
                  @click="
                    choosePath('breeze_model_path', 'file', '选择 GGUF 模型文件', [
                      'GGUF model (*.gguf)',
                      'All files (*.*)',
                    ])
                  "
                >
                  选择
                </button>
              </div>
            </div>

            <div class="field lg:col-span-2">
              <div class="field-head">
                <span class="field-label">音色目录</span>
                <span class="tier-pill">需重启引擎</span>
              </div>
              <div class="flex items-center gap-1.5">
                <input
                  v-model="form.voices_dir"
                  type="text"
                  class="ink-input font-mono-num min-w-0 flex-1 text-[12px]"
                  spellcheck="false"
                  placeholder="留空则使用默认音色目录"
                />
                <button
                  type="button"
                  class="ink-btn shrink-0 px-2.5 py-1.5 text-xs"
                  @click="choosePath('voices_dir', 'dir', '选择音色目录')"
                >
                  选择
                </button>
              </div>
            </div>

            <div class="field lg:col-span-2">
              <div class="field-head">
                <span class="field-label">数据目录</span>
                <span class="tier-pill">需重启客户端</span>
              </div>
              <div class="flex items-center gap-1.5">
                <input
                  v-model="form.data_dir"
                  type="text"
                  class="ink-input font-mono-num min-w-0 flex-1 text-[12px]"
                  spellcheck="false"
                  placeholder="留空则使用默认数据目录"
                />
                <button
                  type="button"
                  class="ink-btn shrink-0 px-2.5 py-1.5 text-xs"
                  @click="choosePath('data_dir', 'dir', '选择数据目录')"
                >
                  选择
                </button>
              </div>
            </div>

            <div class="field lg:col-span-2">
              <div class="field-head">
                <span class="field-label">ffmpeg 可执行文件</span>
                <span class="tier-pill">即时生效</span>
              </div>
              <div class="flex items-center gap-1.5">
                <input
                  v-model="form.ffmpeg_bin"
                  type="text"
                  class="ink-input font-mono-num min-w-0 flex-1 text-[12px]"
                  spellcheck="false"
                  placeholder="留空则自动探测 PATH / imageio-ffmpeg"
                />
                <button
                  type="button"
                  class="ink-btn shrink-0 px-2.5 py-1.5 text-xs"
                  @click="
                    choosePath('ffmpeg_bin', 'file', '选择 ffmpeg 可执行文件', [
                      'Executable (*.exe)',
                      'All files (*.*)',
                    ])
                  "
                >
                  选择
                </button>
              </div>
            </div>

            <div class="field">
              <div class="field-head">
                <span class="field-label">本地引擎地址</span>
                <span class="tier-pill">需重启客户端</span>
              </div>
              <input
                v-model="form.breeze_server_url"
                type="text"
                class="ink-input font-mono-num text-[12px]"
                spellcheck="false"
                placeholder="http://127.0.0.1:8080"
              />
            </div>

            <div class="field">
              <div class="field-head">
                <span class="field-label">WebSocket 端口</span>
                <span class="tier-pill">需重启引擎</span>
              </div>
              <input
                v-model.number="form.breeze_ws_port"
                type="number"
                min="1"
                max="65535"
                class="ink-input font-mono-num text-[12px]"
              />
            </div>

            <template v-if="isCompat">
              <div class="field lg:col-span-2">
                <div class="field-head">
                  <span class="field-label">兼容接口 Base URL</span>
                  <span class="tier-pill">需重启客户端</span>
                </div>
                <input
                  v-model="form.compat_tts_base_url"
                  type="text"
                  class="ink-input font-mono-num text-[12px]"
                  spellcheck="false"
                  placeholder="https://api.example.com/v1"
                />
              </div>

              <div class="field lg:col-span-2">
                <div class="field-head">
                  <span class="field-label">兼容接口 API Key</span>
                  <span class="tier-pill">需重启客户端</span>
                </div>
                <div class="flex items-center gap-1.5">
                  <input
                    v-model="compatApiKey"
                    type="password"
                    autocomplete="new-password"
                    class="ink-input font-mono-num min-w-0 flex-1 text-[12px]"
                    :placeholder="
                      clearCompatKey
                        ? '保存后清除已存 Key'
                        : hasCompatKey
                          ? compatKeyMask || '••••••••'
                          : '未设置 API Key'
                    "
                    @input="clearCompatKey = false"
                  />
                  <button
                    type="button"
                    class="ink-btn shrink-0 px-2.5 py-1.5 text-xs"
                    :disabled="!hasCompatKey && !clearCompatKey"
                    @click="toggleClearCompatKey"
                  >
                    {{ clearCompatKey ? "撤销清除" : "清除" }}
                  </button>
                </div>
              </div>

              <div class="field">
                <div class="field-head">
                  <span class="field-label">兼容接口模型</span>
                  <span class="tier-pill">需重启客户端</span>
                </div>
                <input
                  v-model="form.compat_tts_model"
                  type="text"
                  class="ink-input font-mono-num text-[12px]"
                  spellcheck="false"
                  placeholder="tts-1"
                />
              </div>

              <div class="field">
                <div class="field-head">
                  <span class="field-label">响应音频格式</span>
                  <span class="tier-pill">需重启客户端</span>
                </div>
                <select
                  v-model="form.compat_tts_format"
                  class="ink-input font-mono-num text-[12px]"
                >
                  <option
                    v-for="format in COMPAT_FORMATS"
                    :key="format"
                    :value="format"
                  >
                    {{ format }}
                  </option>
                </select>
              </div>
            </template>
          </div>
        </section>

        <!-- 2. LLM 导演 -->
        <section class="ink-card">
          <header
            class="flex flex-wrap items-center gap-2 border-b border-ink-line px-4 py-2.5"
          >
            <h3 class="font-serif-book text-sm">LLM 导演</h3>
            <p class="text-[11px] text-ink-secondary">
              留空则使用纯规则导演，不发起网络请求
            </p>
          </header>
          <div class="grid gap-4 p-4 lg:grid-cols-2">
            <div class="field lg:col-span-2">
              <div class="field-head">
                <span class="field-label">LLM Base URL</span>
                <span class="tier-pill">即时生效</span>
              </div>
              <input
                v-model="form.llm_base_url"
                type="text"
                class="ink-input font-mono-num text-[12px]"
                spellcheck="false"
                placeholder="https://api.example.com/v1"
              />
            </div>

            <div class="field">
              <div class="field-head">
                <span class="field-label">LLM 模型</span>
                <span class="tier-pill">即时生效</span>
              </div>
              <input
                v-model="form.llm_model"
                type="text"
                class="ink-input font-mono-num text-[12px]"
                spellcheck="false"
                placeholder="qwen2.5-72b-instruct"
              />
            </div>

            <div class="field">
              <div class="field-head">
                <span class="field-label">超时（秒）</span>
                <span class="tier-pill">即时生效</span>
              </div>
              <input
                v-model.number="form.llm_timeout_sec"
                type="number"
                min="1"
                max="600"
                step="1"
                class="ink-input font-mono-num text-[12px]"
              />
            </div>

            <div class="field lg:col-span-2">
              <div class="field-head">
                <span class="field-label">LLM API Key</span>
                <span class="tier-pill">即时生效</span>
              </div>
              <div class="flex items-center gap-1.5">
                <input
                  v-model="llmApiKey"
                  type="password"
                  autocomplete="new-password"
                  class="ink-input font-mono-num min-w-0 flex-1 text-[12px]"
                  :placeholder="
                    clearLlmKey
                      ? '保存后清除已存 Key'
                      : hasLlmKey
                        ? llmKeyMask || '••••••••'
                        : '未设置 API Key'
                  "
                  @input="clearLlmKey = false"
                />
                <button
                  type="button"
                  class="ink-btn shrink-0 px-2.5 py-1.5 text-xs"
                  :disabled="!hasLlmKey && !clearLlmKey"
                  @click="toggleClearLlmKey"
                >
                  {{ clearLlmKey ? "撤销清除" : "清除" }}
                </button>
              </div>
            </div>

            <div class="flex flex-wrap items-center gap-2 lg:col-span-2">
              <button
                type="button"
                class="ink-btn px-2.5 py-1.5 text-xs"
                :disabled="testingLlm"
                @click="testLlmConnection"
              >
                {{ testingLlm ? "正在测试…" : "测试连通性" }}
              </button>
              <span
                v-if="llmTestResult"
                class="inline-flex min-w-0 items-center gap-1.5 rounded-full border border-ink-line bg-ink-surface px-2 py-0.5 text-[11px]"
                :class="llmTestResult.ok ? 'text-ink-secondary' : 'text-ink-err'"
              >
                <span
                  class="h-1.5 w-1.5 shrink-0 rounded-full"
                  :class="llmTestResult.ok ? 'bg-ink-ok' : 'bg-ink-err'"
                  aria-hidden="true"
                ></span>
                <span class="truncate">{{ llmTestResult.text }}</span>
              </span>
            </div>
          </div>
        </section>

        <!-- 3. 合成性能与质检 -->
        <section class="ink-card">
          <header
            class="flex flex-wrap items-center gap-2 border-b border-ink-line px-4 py-2.5"
          >
            <h3 class="font-serif-book text-sm">合成性能与质检</h3>
            <p class="text-[11px] text-ink-secondary">
              队列吞吐与质量门槛
            </p>
          </header>
          <div class="grid gap-4 p-4 lg:grid-cols-2">
            <div class="field lg:col-span-2">
              <div class="field-head">
                <span class="field-label">并行合成槽位</span>
                <span class="tier-pill">需重启引擎</span>
              </div>
              <div class="segmented" role="group" aria-label="并行合成槽位">
                <button
                  v-for="slot in 4"
                  :key="slot"
                  type="button"
                  class="segment font-mono-num"
                  :class="{ 'is-active': form.tts_parallel_slots === slot }"
                  :aria-pressed="form.tts_parallel_slots === slot"
                  @click="form.tts_parallel_slots = slot"
                >
                  {{ slot }}
                </button>
              </div>
              <p class="helper">RTX 4060 8GB 建议 2–4</p>
            </div>

            <div class="field">
              <div class="field-head">
                <span class="field-label">分段最大字符数</span>
                <span class="tier-pill">即时生效</span>
              </div>
              <input
                v-model.number="form.max_segment_chars"
                type="number"
                min="20"
                max="2000"
                step="10"
                class="ink-input font-mono-num text-[12px]"
              />
            </div>

            <div class="field">
              <div class="field-head">
                <span class="field-label">质量重试次数</span>
                <span class="tier-pill">即时生效</span>
              </div>
              <input
                v-model.number="form.max_quality_retries"
                type="number"
                min="0"
                max="10"
                step="1"
                class="ink-input font-mono-num text-[12px]"
              />
            </div>

            <div class="field lg:col-span-2">
              <div class="field-head">
                <span class="field-label">导演预取章节</span>
                <span class="tier-pill">即时生效</span>
              </div>
              <div class="segmented" role="group" aria-label="导演预取章节">
                <button
                  v-for="count in 4"
                  :key="count"
                  type="button"
                  class="segment font-mono-num"
                  :class="{
                    'is-active': form.director_prefetch_chapters === count - 1,
                  }"
                  :aria-pressed="form.director_prefetch_chapters === count - 1"
                  @click="form.director_prefetch_chapters = count - 1"
                >
                  {{ count - 1 }}
                </button>
              </div>
            </div>

            <div class="field lg:col-span-2">
              <div class="field-head">
                <span class="field-label">ASR 质检模式</span>
                <span class="tier-pill">即时生效</span>
              </div>
              <div class="segmented" role="group" aria-label="ASR 质检模式">
                <button
                  v-for="mode in ASR_MODES"
                  :key="mode.value"
                  type="button"
                  class="segment"
                  :class="{ 'is-active': form.asr_check_mode === mode.value }"
                  :aria-pressed="form.asr_check_mode === mode.value"
                  @click="form.asr_check_mode = mode.value"
                >
                  {{ mode.label }}
                </button>
              </div>
              <p class="helper">强制锁定 CPU int8，不占显存</p>
            </div>
          </div>
        </section>

        <!-- 4. 局域网与桌面行为 -->
        <section class="ink-card">
          <header
            class="flex flex-wrap items-center gap-2 border-b border-ink-line px-4 py-2.5"
          >
            <h3 class="font-serif-book text-sm">局域网与桌面行为</h3>
            <p class="text-[11px] text-ink-secondary">
              配对端口、访问 Token 与客户端偏好
            </p>
          </header>
          <div class="grid gap-4 p-4 lg:grid-cols-2">
            <div class="field lg:col-span-2">
              <div class="field-head">
                <span class="field-label">局域网端口</span>
                <span class="tier-pill">需重启客户端</span>
              </div>
              <input
                v-model.number="form.port"
                type="number"
                min="1"
                max="65535"
                class="ink-input font-mono-num w-40 text-[12px]"
              />
            </div>

            <div class="field lg:col-span-2">
              <div class="field-head">
                <span class="field-label">Studio 访问 Token</span>
                <span class="tier-pill">需重启客户端</span>
              </div>
              <div class="flex items-center gap-1.5">
                <input
                  v-model="studioToken"
                  type="password"
                  autocomplete="new-password"
                  class="ink-input font-mono-num min-w-0 flex-1 text-[12px]"
                  :placeholder="
                    clearStudioToken
                      ? '保存后清除已存 Token'
                      : hasStudioToken
                        ? studioTokenMask || '••••••••'
                        : '未设置访问 Token'
                  "
                  @input="clearStudioToken = false"
                />
                <button
                  type="button"
                  class="ink-btn shrink-0 px-2.5 py-1.5 text-xs"
                  @click="generateStudioToken"
                >
                  随机生成
                </button>
                <button
                  type="button"
                  class="ink-btn shrink-0 px-2.5 py-1.5 text-xs"
                  :disabled="!hasStudioToken && !studioToken && !clearStudioToken"
                  @click="clearStudioTokenField"
                >
                  清除
                </button>
              </div>
              <p class="helper">{{ tokenStatus }}</p>
            </div>

            <div class="field lg:col-span-2">
              <div class="field-head">
                <span class="field-label">界面主题</span>
                <span class="tier-pill">即时生效</span>
              </div>
              <div class="segmented" role="group" aria-label="界面主题">
                <button
                  v-for="theme in THEMES"
                  :key="theme.value"
                  type="button"
                  class="segment"
                  :class="{ 'is-active': appStore.theme === theme.value }"
                  :aria-pressed="appStore.theme === theme.value"
                  @click="setTheme(theme.value)"
                >
                  {{ theme.label }}
                </button>
              </div>
            </div>

            <div
              class="flex items-center justify-between gap-3 rounded border border-ink-line px-3 py-2 lg:col-span-2"
            >
              <div class="min-w-0">
                <p class="text-xs text-ink-text">关闭窗口时最小化到托盘</p>
                <p class="helper mt-0.5">后台继续处理合成队列</p>
              </div>
              <div class="flex shrink-0 items-center gap-2">
                <span class="tier-pill">即时生效</span>
                <InkSwitch
                  v-model="form.minimize_to_tray"
                  aria-label="关闭窗口时最小化到托盘"
                />
              </div>
            </div>

            <div
              class="flex items-center justify-between gap-3 rounded border border-ink-line px-3 py-2 lg:col-span-2"
            >
              <div class="min-w-0">
                <p class="text-xs text-ink-text">Windows 开机自启</p>
                <p class="helper mt-0.5">
                  {{
                    autostartSupported
                      ? "立即写入当前用户启动项，无需保存设置"
                      : "仅在桌面客户端内可用"
                  }}
                </p>
              </div>
              <div class="flex shrink-0 items-center gap-2">
                <span class="tier-pill">即时生效</span>
                <InkSwitch
                  :model-value="autostart"
                  :disabled="!autostartSupported || autostartBusy"
                  aria-label="Windows 开机自启"
                  @update:model-value="onAutostartChange"
                />
              </div>
            </div>
          </div>
        </section>
      </div>
    </div>
  </section>
</template>

<style scoped>
.field {
  display: flex;
  min-width: 0;
  flex-direction: column;
  gap: 4px;
}

.field-head {
  display: flex;
  align-items: center;
  gap: 6px;
  min-height: 20px;
}

.field-label {
  min-width: 0;
  color: var(--ink-text);
  font-size: 12px;
  line-height: 1.5;
}

.field-head .tier-pill {
  margin-left: auto;
}

.helper {
  color: var(--ink-text-secondary);
  font-size: 11px;
  line-height: 1.5;
}

.tier-pill {
  display: inline-flex;
  flex: none;
  align-items: center;
  padding: 1px 6px;
  border: 1px solid var(--ink-line);
  border-radius: 999px;
  color: var(--ink-text-secondary);
  font-size: 10px;
  line-height: 1.5;
  white-space: nowrap;
}

.segmented {
  display: flex;
  gap: 2px;
  min-width: 0;
  padding: 2px;
  border: 1px solid var(--ink-line);
  border-radius: 6px;
  background: var(--ink-surface-subtle);
}

.segment {
  flex: 1 1 auto;
  min-width: 0;
  overflow: hidden;
  padding: 4px 8px;
  border: 1px solid transparent;
  border-radius: 4px;
  background: transparent;
  color: var(--ink-text-secondary);
  font: inherit;
  font-size: 12px;
  line-height: 1.4;
  text-overflow: ellipsis;
  white-space: nowrap;
  cursor: pointer;
  transition:
    background-color 120ms ease,
    border-color 120ms ease,
    color 120ms ease;
}

.segment:hover {
  color: var(--ink-text);
}

.segment:focus-visible {
  outline: 1px solid var(--ink-text-secondary);
  outline-offset: 1px;
}

.segment.is-active {
  border-color: var(--ink-line);
  background: var(--ink-surface);
  color: var(--ink-text);
  font-weight: 500;
}
</style>
