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
  background: var(--ink-surface-subtle);
  cursor: pointer;
  transition:
    background-color 180ms cubic-bezier(0.22, 1, 0.36, 1),
    border-color 180ms cubic-bezier(0.22, 1, 0.36, 1),
    box-shadow 180ms ease;
}

.ink-switch:hover:not(.is-disabled) {
  border-color: var(--ink-text-tertiary);
}

.ink-switch:focus-visible {
  outline: none;
  box-shadow: 0 0 0 3px var(--studio-ring);
}

.ink-switch.is-on {
  border-color: var(--studio-accent);
  background: var(--studio-accent);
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
  background: var(--ink-text-tertiary);
  transition:
    transform 180ms cubic-bezier(0.22, 1, 0.36, 1),
    background-color 180ms cubic-bezier(0.22, 1, 0.36, 1);
}

.ink-switch.is-on .ink-switch-thumb {
  background: var(--ink-on-solid);
  transform: translateX(16px);
}
</style>
