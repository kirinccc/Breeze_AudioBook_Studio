<script setup lang="ts">
import { Keyboard, SlidersHorizontal, X } from "lucide-vue-next";
import { onBeforeUnmount, watch, type Component } from "vue";

interface ShortcutItem {
  keys: string[];
  label: string;
}

interface ShortcutGroup {
  title: string;
  icon: Component;
  items: ShortcutItem[];
}

const props = defineProps<{
  open: boolean;
}>();

const emit = defineEmits<{
  close: [];
}>();

const groups: ShortcutGroup[] = [
  {
    title: "全局",
    icon: Keyboard,
    items: [
      { keys: ["?"], label: "打开/关闭快捷键速查面板" },
      { keys: ["Esc"], label: "关闭当前浮层或面板" },
    ],
  },
  {
    title: "剧本精修台",
    icon: SlidersHorizontal,
    items: [
      { keys: ["Space"], label: "播放/暂停当前句" },
      { keys: ["↑", "↓"], label: "切换上一句/下一句" },
      { keys: ["Enter"], label: "播放选中句" },
    ],
  },
];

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
    class="shortcuts-backdrop fixed inset-0 z-[55] flex items-center justify-center p-4"
    @click.self="close"
  >
    <div
      role="dialog"
      aria-modal="true"
      aria-labelledby="shortcuts-modal-title"
      class="studio-modal-card max-h-[calc(100vh-2rem)] w-full max-w-md overflow-y-auto rounded-2xl p-5"
    >
      <header class="flex items-start justify-between gap-3">
        <div class="flex min-w-0 items-start gap-2.5">
          <Keyboard
            :size="18"
            :stroke-width="1.75"
            class="mt-0.5 shrink-0 text-ink-secondary"
            aria-hidden="true"
          />
          <div class="min-w-0">
            <h2
              id="shortcuts-modal-title"
              class="text-base font-semibold text-ink-text"
            >
              快捷键速查
            </h2>
            <p class="mt-1 text-xs leading-relaxed text-ink-secondary">
              纯键盘操作，按 Esc 或点击遮罩即可关闭。
            </p>
          </div>
        </div>
        <button
          type="button"
          class="flex h-7 w-7 shrink-0 items-center justify-center rounded-[10px] border border-transparent text-ink-tertiary transition-colors hover:border-ink-line hover:bg-ink-subtle hover:text-ink-text"
          aria-label="关闭快捷键速查"
          title="关闭"
          @click="close"
        >
          <X :size="16" :stroke-width="1.75" aria-hidden="true" />
        </button>
      </header>

      <div class="mt-5 space-y-4">
        <section v-for="group in groups" :key="group.title">
          <h3
            class="flex items-center gap-1.5 text-[11px] font-medium text-ink-tertiary"
          >
            <component
              :is="group.icon"
              :size="13"
              :stroke-width="1.75"
              aria-hidden="true"
            />
            {{ group.title }}
          </h3>
          <ul
            class="mt-1.5 divide-y divide-ink-line overflow-hidden rounded-xl border border-ink-line"
          >
            <li
              v-for="item in group.items"
              :key="item.label"
              class="flex items-center justify-between gap-3 px-3 py-2"
            >
              <span class="min-w-0 text-xs text-ink-text">
                {{ item.label }}
              </span>
              <span class="flex shrink-0 items-center gap-1">
                <template v-for="(key, index) in item.keys" :key="key">
                  <span
                    v-if="index > 0"
                    class="text-[10px] text-ink-tertiary"
                    aria-hidden="true"
                  >
                    /
                  </span>
                  <kbd class="shortcut-key">{{ key }}</kbd>
                </template>
              </span>
            </li>
          </ul>
        </section>
      </div>
    </div>
  </div>
</template>

<style scoped>
.shortcuts-backdrop {
  background: color-mix(in srgb, var(--ink-text) 35%, transparent);
}

.shortcut-key {
  display: inline-flex;
  min-width: 22px;
  height: 22px;
  align-items: center;
  justify-content: center;
  padding: 0 6px;
  border: 1px solid var(--ink-line);
  border-bottom-width: 2px;
  border-radius: 6px;
  background: var(--ink-surface-subtle);
  color: var(--ink-text);
  font-family: "JetBrains Mono", "Cascadia Mono", Consolas, monospace;
  font-size: 11px;
  line-height: 1;
}
</style>
