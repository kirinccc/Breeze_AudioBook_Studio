<script setup lang="ts">
import { ArrowLeftRight } from "lucide-vue-next";
import { computed } from "vue";

import { getSpeakerColor } from "../../utils/speakerColor";

const props = withDefaults(
  defineProps<{
    speaker: string;
    isNarrator?: boolean;
    clickable?: boolean;
    title?: string;
  }>(),
  {
    isNarrator: false,
    clickable: false,
    title: "",
  },
);

const emit = defineEmits<{
  click: [event: MouseEvent];
}>();

const label = computed(() => {
  const name = (props.speaker ?? "").trim();
  if (name) {
    return name;
  }
  return props.isNarrator ? "旁白" : "未知";
});

const badgeTitle = computed(() => {
  const custom = String(props.title ?? "").trim();
  if (custom) {
    return custom;
  }
  return props.clickable ? `${label.value} · 点击更换角色音色` : label.value;
});

const badgeStyle = computed<Record<string, string>>(() => {
  if (props.isNarrator) {
    return {
      "--badge-dot": "var(--ink-text-secondary)",
      "--badge-bg": "var(--ink-chip)",
      "--badge-border": "var(--ink-line)",
      "--badge-text": "var(--ink-text-secondary)",
    };
  }
  const color = getSpeakerColor(props.speaker);
  return {
    "--badge-dot": color.dotColor,
    "--badge-bg": color.bgColor,
    "--badge-border": color.borderColor,
    "--badge-text": color.textColor,
  };
});
</script>

<template>
  <button
    v-if="clickable"
    type="button"
    class="speaker-badge is-clickable"
    :class="{ 'is-narrator': isNarrator }"
    :style="badgeStyle"
    :title="badgeTitle"
    @click="emit('click', $event)"
  >
    <span class="badge-dot" aria-hidden="true"></span>
    <span class="badge-label">{{ label }}</span>
    <ArrowLeftRight
      class="badge-swap-icon"
      :size="10"
      :stroke-width="2"
      aria-hidden="true"
    />
  </button>
  <span
    v-else
    class="speaker-badge"
    :class="{ 'is-narrator': isNarrator }"
    :style="badgeStyle"
    :title="badgeTitle"
  >
    <span class="badge-dot" aria-hidden="true"></span>
    <span class="badge-label">{{ label }}</span>
  </span>
</template>

<style scoped>
.speaker-badge {
  display: inline-flex;
  max-width: 100%;
  height: 22px;
  align-items: center;
  gap: 6px;
  padding: 0 9px 0 7px;
  border: 1px solid var(--badge-border);
  border-radius: 999px;
  background: var(--badge-bg);
  color: var(--badge-text);
  font: inherit;
  font-size: 11px;
  line-height: 1;
  white-space: nowrap;
  vertical-align: middle;
}

.badge-dot {
  width: 6px;
  height: 6px;
  flex: none;
  border-radius: 50%;
  background: var(--badge-dot);
}

.badge-label {
  overflow: hidden;
  white-space: nowrap;
  text-overflow: ellipsis;
}

.badge-swap-icon {
  flex: none;
  opacity: 0.4;
  transition:
    opacity 120ms ease,
    transform 120ms ease;
}

.speaker-badge.is-clickable {
  cursor: pointer;
  transition:
    border-color 120ms ease,
    transform 120ms ease,
    box-shadow 120ms ease;
}

.speaker-badge.is-clickable:hover {
  border-color: var(--badge-text);
  box-shadow: var(--studio-shadow-sm);
  transform: translateY(-1px);
}

.speaker-badge.is-clickable:hover .badge-swap-icon {
  opacity: 0.9;
  transform: rotate(180deg);
}

.speaker-badge.is-clickable:active {
  transform: translateY(0);
}

.speaker-badge.is-clickable:focus-visible {
  outline: 2px solid var(--studio-ring);
  outline-offset: 1px;
}

.speaker-badge.is-narrator {
  border-style: solid;
}

@media (prefers-reduced-motion: reduce) {
  .speaker-badge.is-clickable,
  .badge-swap-icon {
    transition: none;
  }

  .speaker-badge.is-clickable:hover,
  .speaker-badge.is-clickable:hover .badge-swap-icon {
    transform: none;
  }
}
</style>
