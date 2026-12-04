<script setup lang="ts">
import { FileBox, FileCog, FolderOpen, X } from "lucide-vue-next";
import { onBeforeUnmount, ref, watch } from "vue";

import { api, bridge } from "../api/client";
import { appStore, pushToast, refreshConfig } from "../stores/appStore";
import InkSwitch from "./InkSwitch.vue";

const props = defineProps<{
  open: boolean;
}>();

const emit = defineEmits<{
  close: [];
}>();

const breezeServerBin = ref("");
const breezeModelPath = ref("");
const voicesDir = ref("");
const autoStartEngine = ref(true);
const saving = ref(false);
const error = ref("");

function applyConfig(): void {
  const config = appStore.configData?.config;
  if (!config) {
    return;
  }
  breezeServerBin.value = String(config.breeze_server_bin ?? "");
  breezeModelPath.value = String(config.breeze_model_path ?? "");
  voicesDir.value = String(config.voices_dir ?? "");
  autoStartEngine.value = config.auto_start_engine !== false;
}

async function hydrate(): Promise<void> {
  if (appStore.configData) {
    applyConfig();
    return;
  }
  await refreshConfig();
  applyConfig();
}

async function chooseBinary(): Promise<void> {
  const picked = await bridge.pickFile("选择 breeze-server.exe", [
    "Executable (*.exe)",
    "All files (*.*)",
  ]);
  if (picked) {
    breezeServerBin.value = picked;
  }
}

async function chooseModel(): Promise<void> {
  const picked = await bridge.pickFile("选择 GGUF 模型文件", [
    "GGUF model (*.gguf)",
    "All files (*.*)",
  ]);
  if (picked) {
    breezeModelPath.value = picked;
  }
}

async function chooseVoicesDir(): Promise<void> {
  const picked = await bridge.pickDirectory("选择音色目录");
  if (picked) {
    voicesDir.value = picked;
  }
}

async function save(): Promise<void> {
  if (saving.value) {
    return;
  }
  saving.value = true;
  error.value = "";
  try {
    const payload: Record<string, unknown> = {
      breeze_server_bin: breezeServerBin.value.trim(),
      breeze_model_path: breezeModelPath.value.trim(),
      auto_start_engine: autoStartEngine.value,
    };
    const voices = voicesDir.value.trim();
    if (voices) {
      payload.voices_dir = voices;
    }
    await api.desktop.saveConfig(payload);
    await refreshConfig();
    if (autoStartEngine.value) {
      await api.desktop.engineAction("start");
    }
    pushToast("引擎配置已保存", "ok");
    emit("close");
  } catch (err) {
    const message = err instanceof Error ? err.message : "保存失败";
    error.value = message;
    pushToast(`保存失败：${message}`, "err");
  } finally {
    saving.value = false;
  }
}

function close(): void {
  if (saving.value) {
    return;
  }
  emit("close");
}

function onKeydown(event: KeyboardEvent): void {
  if (event.key === "Escape") {
    close();
  }
}

watch(
  () => props.open,
  (open) => {
    if (open) {
      error.value = "";
      window.addEventListener("keydown", onKeydown);
      void hydrate();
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
  <div
    v-if="open"
    class="ink-modal-backdrop fixed inset-0 z-50 flex items-center justify-center p-4"
    @click.self="close"
  >
    <div
      role="dialog"
      aria-modal="true"
      aria-labelledby="first-run-title"
      class="studio-modal-card w-full max-w-lg rounded-2xl p-6"
    >
      <div class="flex items-start justify-between gap-3">
        <div>
          <h2 id="first-run-title" class="text-base font-semibold text-ink-text">
            首次配置本地引擎
          </h2>
          <p class="mt-1 text-xs text-ink-secondary">
            选择 breeze-server 与 GGUF 模型，稍后也可在设置中修改。
          </p>
        </div>
        <button
          type="button"
          class="ink-close-btn rounded-xl"
          aria-label="关闭"
          title="关闭"
          :disabled="saving"
          @click="close"
        >
          <X :size="16" :stroke-width="1.75" aria-hidden="true" />
        </button>
      </div>

      <div class="mt-5 space-y-4">
        <label class="block">
          <span class="text-xs text-ink-secondary">breeze-server.exe 路径</span>
          <div class="mt-1 flex items-center gap-2">
            <input
              v-model="breezeServerBin"
              class="ink-input font-mono-num min-w-0 flex-1 text-[13px]"
              type="text"
              spellcheck="false"
              placeholder="C:\path\to\breeze-server.exe"
            />
            <button
              type="button"
              class="ink-btn shrink-0 rounded-xl"
              :disabled="saving"
              @click="chooseBinary"
            >
              <FileCog :size="15" :stroke-width="1.75" aria-hidden="true" />
              选择文件
            </button>
          </div>
        </label>

        <label class="block">
          <span class="text-xs text-ink-secondary">GGUF 模型路径</span>
          <div class="mt-1 flex items-center gap-2">
            <input
              v-model="breezeModelPath"
              class="ink-input font-mono-num min-w-0 flex-1 text-[13px]"
              type="text"
              spellcheck="false"
              placeholder="C:\path\to\model.gguf"
            />
            <button
              type="button"
              class="ink-btn shrink-0 rounded-xl"
              :disabled="saving"
              @click="chooseModel"
            >
              <FileBox :size="15" :stroke-width="1.75" aria-hidden="true" />
              选择文件
            </button>
          </div>
        </label>

        <label class="block">
          <span class="text-xs text-ink-secondary">音色目录（可选）</span>
          <div class="mt-1 flex items-center gap-2">
            <input
              v-model="voicesDir"
              class="ink-input font-mono-num min-w-0 flex-1 text-[13px]"
              type="text"
              spellcheck="false"
              placeholder="留空则使用默认音色目录"
            />
            <button
              type="button"
              class="ink-btn shrink-0 rounded-xl"
              :disabled="saving"
              @click="chooseVoicesDir"
            >
              <FolderOpen :size="15" :stroke-width="1.75" aria-hidden="true" />
              选择目录
            </button>
          </div>
        </label>

        <div class="flex items-center justify-between gap-3 rounded-xl border border-ink-line px-4 py-3">
          <div>
            <p class="text-sm text-ink-text">保存后自动启动引擎</p>
            <p class="mt-0.5 text-xs text-ink-secondary">
              启动后即可开始合成语音。
            </p>
          </div>
          <InkSwitch v-model="autoStartEngine" aria-label="保存后自动启动引擎" />
        </div>

        <p v-if="error" class="ink-seal">{{ error }}</p>
      </div>

      <div class="mt-6 flex items-center justify-end gap-2">
        <button
          type="button"
          class="ink-btn rounded-xl"
          :disabled="saving"
          @click="close"
        >
          稍后配置
        </button>
        <button
          type="button"
          class="ink-btn ink-btn-solid rounded-xl"
          :disabled="saving"
          @click="save"
        >
          {{ saving ? "正在保存…" : "保存并启动引擎" }}
        </button>
      </div>
    </div>
  </div>
</template>

<style scoped>
.ink-modal-backdrop {
  background: rgb(20 20 19 / 35%);
}

.ink-close-btn {
  display: inline-flex;
  flex: none;
  align-items: center;
  justify-content: center;
  width: 26px;
  height: 26px;
  padding: 0;
  border: 1px solid transparent;
  border-radius: 10px;
  background: transparent;
  color: var(--ink-text-secondary);
  cursor: pointer;
}

.ink-close-btn:hover:not(:disabled) {
  border-color: var(--ink-line);
  background: var(--ink-chip);
  color: var(--ink-text);
}

.ink-close-btn:focus-visible {
  outline: 1px solid var(--ink-text-secondary);
  outline-offset: 2px;
}

.ink-close-btn:disabled {
  cursor: not-allowed;
  opacity: 0.5;
}

.ink-close-btn svg {
  display: block;
  width: 14px;
  height: 14px;
}

.ink-seal {
  display: inline-block;
  padding: 0.25rem 0.6rem;
  border: 1px solid var(--ink-line);
  border-radius: 10px;
  color: var(--ink-semantic-err);
  font-size: 0.75rem;
  line-height: 1.4;
}
</style>
