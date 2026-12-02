<script setup lang="ts">
const props = withDefaults(
  defineProps<{
    modelValue: boolean;
    disabled?: boolean;
    ariaLabel?: string;
  }>(),
  {
    disabled: false,
    ariaLabel: "",
  },
);

const emit = defineEmits<{
  "update:modelValue": [value: boolean];
}>();

function toggle(): void {
  if (props.disabled) {
    return;
  }
  emit("update:modelValue", !props.modelValue);
}
</script>

<template>
  <button
    type="button"
    role="switch"
    class="ink-switch"
    :class="{ 'is-on': modelValue, 'is-disabled': disabled }"
    :aria-checked="modelValue"
    :aria-label="ariaLabel || undefined"
    :disabled="disabled"
    @click="toggle"
  >
    <span class="ink-switch-thumb" aria-hidden="true" />
  </button>
</template>

<style scoped>
.ink-switch {
  position: relative;
  display: inline-flex;
  flex: none;
  width: 36px;
  height: 20px;
  padding: 0;
  border: 1px solid var(--ink-line);
  border-radius: 999px;
  background: var(--ink-surface);
  cursor: pointer;
  transition:
    background-color 140ms ease,
    border-color 140ms ease;
}

.ink-switch:hover:not(.is-disabled) {
  border-color: var(--ink-text-secondary);
}

.ink-switch:focus-visible {
  outline: 1px solid var(--ink-text-secondary);
  outline-offset: 2px;
}

.ink-switch.is-on {
  border-color: var(--ink-text);
  background: var(--ink-text);
}

.ink-switch.is-disabled {
  cursor: not-allowed;
  opacity: 0.5;
}

.ink-switch-thumb {
  position: absolute;
  top: 2px;
  left: 2px;
  width: 14px;
  height: 14px;
  border-radius: 50%;
  background: var(--ink-text);
  transition:
    transform 140ms ease,
    background-color 140ms ease;
}

.ink-switch.is-on .ink-switch-thumb {
  background: var(--ink-on-solid);
  transform: translateX(16px);
}
</style>
