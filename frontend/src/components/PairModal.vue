<script setup lang="ts">
import { computed, onBeforeUnmount, ref, watch } from "vue";

import { api, type PairInfo } from "../api/client";
import { pushToast } from "../stores/appStore";

const props = defineProps<{
  open: boolean;
}>();

const emit = defineEmits<{
  close: [];
}>();

const pairInfo = ref<PairInfo | null>(null);
const selectedIp = ref("");
const loading = ref(false);
const error = ref("");
let requestSeq = 0;

const ipOptions = computed(() => {
  const ips = pairInfo.value?.lanIps ?? [];
  const current = selectedIp.value;
  return current && !ips.includes(current) ? [current, ...ips] : ips;
});

async function loadPairInfo(ip?: string): Promise<void> {
  const seq = ++requestSeq;
  loading.value = true;
  error.value = "";
  try {
    const info = await api.desktop.pairInfo(ip || undefined);
    if (seq !== requestSeq) {
      return;
    }
    pairInfo.value = info;
    selectedIp.value = info.selectedIp;
  } catch (err) {
    if (seq !== requestSeq) {
      return;
    }
    error.value = err instanceof Error ? err.message : "无法获取配对信息";
    pairInfo.value = null;
  } finally {
    if (seq === requestSeq) {
      loading.value = false;
    }
  }
}

function onIpChange(): void {
  void loadPairInfo(selectedIp.value);
}

async function copyValue(value: string, label: string): Promise<void> {
  if (!value) {
    return;
  }
  try {
    await navigator.clipboard.writeText(value);
    pushToast(`${label}已复制`, "ok");
  } catch {
    pushToast("复制失败，请手动复制", "err");
  }
}

function copyStudioUrl(): void {
  const info = pairInfo.value;
  if (info) {
    void copyValue(info.studioUrl, "局域网地址");
  }
}

function copyToken(): void {
  const info = pairInfo.value;
  if (info?.token) {
    void copyValue(info.token, "Token");
  }
}

function close(): void {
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
      window.addEventListener("keydown", onKeydown);
      pairInfo.value = null;
      selectedIp.value = "";
      error.value = "";
      void loadPairInfo();
    } else {
      window.removeEventListener("keydown", onKeydown);
      requestSeq += 1;
      loading.value = false;
    }
  },
  { immediate: true },
);

onBeforeUnmount(() => {
  window.removeEventListener("keydown", onKeydown);
  requestSeq += 1;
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
      aria-labelledby="pair-modal-title"
      class="ink-card ink-modal-card w-full max-w-md p-5"
    >
      <div class="flex items-start justify-between gap-3">
        <div>
          <h2 id="pair-modal-title" class="font-serif-book text-base text-ink-text">
            连接 Android 设备
          </h2>
          <p class="mt-1 text-xs text-ink-secondary">
            在同一局域网内配对 InkPaper。
          </p>
        </div>
        <button
          type="button"
          class="ink-close-btn"
          aria-label="关闭"
          title="关闭"
          @click="close"
        >
          <svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.6" stroke-linecap="round">
            <path d="M6 6l12 12M18 6L6 18" />
          </svg>
        </button>
      </div>

      <div
        v-if="loading && !pairInfo"
        class="mt-6 flex items-center gap-2 text-xs text-ink-secondary"
      >
        <span class="ink-spinner" aria-hidden="true" />
        正在获取配对信息…
      </div>

      <div v-else-if="error" class="mt-5">
        <p class="ink-seal">{{ error }}</p>
        <button
          type="button"
          class="ink-btn mt-3"
          @click="loadPairInfo(selectedIp || undefined)"
        >
          重试
        </button>
      </div>

      <template v-else-if="pairInfo">
        <label class="mt-5 block">
          <span class="text-xs text-ink-secondary">局域网 IP</span>
          <select
            v-model="selectedIp"
            class="ink-input mt-1"
            :disabled="loading"
            @change="onIpChange"
          >
            <option v-for="ip in ipOptions" :key="ip" :value="ip">
              {{ ip }}
            </option>
          </select>
        </label>

        <div class="mt-4">
          <div class="text-xs text-ink-secondary">Studio 地址</div>
          <div class="mt-1 flex items-center gap-2">
            <code
              class="ink-url font-mono-num min-w-0 flex-1 truncate rounded border border-ink-line bg-ink-subtle px-2 py-1.5 text-[13px] text-ink-text"
            >
              {{ pairInfo.studioUrl }}
            </code>
            <button
              type="button"
              class="ink-btn ink-btn-solid shrink-0"
              @click="copyStudioUrl"
            >
              复制局域网地址
            </button>
          </div>
        </div>

        <div
          class="mt-3 flex items-center justify-between gap-2 rounded border border-ink-line px-2.5 py-2"
        >
          <template v-if="pairInfo.hasToken">
            <span class="flex min-w-0 items-center gap-2 text-xs text-ink-secondary">
              <span class="ink-dot-ok" aria-hidden="true" />
              <span class="font-mono-num tracking-widest">••••••••</span>
              <span class="truncate">访问 Token 已启用</span>
            </span>
            <button type="button" class="ink-btn shrink-0" @click="copyToken">
              复制 Token
            </button>
          </template>
          <span v-else class="text-xs text-ink-secondary">
            当前未设置访问 Token
          </span>
        </div>

        <div class="mt-4 flex justify-center">
          <div
            class="ink-qr-box rounded p-2"
            aria-label="配对二维码"
            v-html="pairInfo.qrSvg"
          ></div>
        </div>

        <p class="mt-4 text-xs leading-relaxed text-ink-secondary">
          在 InkPaper Android 中打开「PC 有声书工作台」，扫描上方二维码即可连接；也可手动输入 Studio 地址，并在设置访问 Token 后填写对应 Token。
        </p>
      </template>
    </div>
  </div>
</template>

<style scoped>
.ink-modal-backdrop {
  background: rgb(20 20 19 / 35%);
}

.ink-modal-card {
  max-height: calc(100vh - 2rem);
  overflow-y: auto;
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
  border-radius: 6px;
  background: transparent;
  color: var(--ink-text-secondary);
  cursor: pointer;
}

.ink-close-btn:hover {
  border-color: var(--ink-line);
  background: var(--ink-chip);
  color: var(--ink-text);
}

.ink-close-btn:focus-visible {
  outline: 1px solid var(--ink-text-secondary);
  outline-offset: 2px;
}

.ink-close-btn svg {
  display: block;
  width: 14px;
  height: 14px;
}

.ink-dot-ok {
  display: inline-block;
  flex: none;
  width: 6px;
  height: 6px;
  border-radius: 50%;
  background: var(--ink-semantic-ok);
}

.ink-qr-box {
  width: 11rem;
  background: #FFFFFF;
  border: 1px solid var(--ink-line);
}

.ink-qr-box :deep(svg) {
  display: block;
  width: 100%;
  height: auto;
}

.ink-seal {
  display: inline-block;
  padding: 0.25rem 0.5rem;
  border: 1px solid var(--ink-line);
  border-radius: 4px;
  color: var(--ink-semantic-err);
  font-size: 0.75rem;
  line-height: 1.4;
}

.ink-spinner {
  display: inline-block;
  width: 10px;
  height: 10px;
  border: 1px solid var(--ink-line);
  border-top-color: var(--ink-text);
  border-radius: 50%;
  animation: ink-spin 700ms linear infinite;
}

@keyframes ink-spin {
  to {
    transform: rotate(360deg);
  }
}
</style>
