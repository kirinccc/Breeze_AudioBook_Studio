<script setup lang="ts">
import { computed } from "vue";

interface SliderMark {
  value: number;
  label: string;
}

const props = withDefaults(
  defineProps<{
    modelValue: number;
    min: number;
    max: number;
    step: number;
    label?: string;
    unit?: string;
    marks?: SliderMark[];
    disabled?: boolean;
  }>(),
  {
    label: "",
    unit: "",
    disabled: false,
    marks: () => [],
  },
);

const emit = defineEmits<{
  "update:modelValue": [value: number];
}>();

const safeStep = computed(() => {
  if (!Number.isFinite(props.step) || props.step <= 0) {
    return 1;
  }
  return props.step;
});

const span = computed(() => {
  if (!Number.isFinite(props.min) || !Number.isFinite(props.max)) {
    return 0;
  }
  return Math.max(0, props.max - props.min);
});

const percent = computed(() => {
  if (span.value <= 0) {
    return 0;
  }
  return clamp(((props.modelValue - props.min) / span.value) * 100, 0, 100);
});

const decimals = computed(() => {
  const step = safeStep.value;
  if (step >= 1) {
    return 0;
  }
  const text = step.toFixed(6);
  const trimmed = text.replace(/0+$/, "").replace(/\.$/, "");
  const dot = trimmed.indexOf(".");
  return dot >= 0 ? Math.min(4, trimmed.length - dot - 1) : 0;
});

const displayValue = computed(() => {
  const value = Number.isFinite(props.modelValue) ? props.modelValue : props.min;
  const text = value.toFixed(decimals.value);
  return decimals.value > 0 ? text.replace(/0+$/, "").replace(/\.$/, "") : text;
});

const fillStyle = computed(() => ({ width: `${percent.value}%` }));
const thumbStyle = computed(() => ({ left: `${percent.value}%` }));
const valueText = computed(() =>
  props.unit ? `${displayValue.value} ${props.unit}` : displayValue.value,
);

function clamp(value: number, low: number, high: number): number {
  return Math.min(high, Math.max(low, value));
}

function snap(value: number): number {
  if (!Number.isFinite(value)) {
    return props.min;
  }
  const step = safeStep.value;
  const steps = Math.round((value - props.min) / step);
  const snapped = props.min + steps * step;
  const rounded = Math.round(snapped * 1e6) / 1e6;
  return clamp(rounded, Math.min(props.min, props.max), props.max);
}

function emitValue(value: number): void {
  if (props.disabled) {
    return;
  }
  emit("update:modelValue", snap(value));
}

function onInput(event: Event): void {
  emitValue(Number((event.target as HTMLInputElement).value));
}

function markStyle(value: number): Record<string, string> {
  const ratio = span.value > 0 ? ((value - props.min) / span.value) * 100 : 0;
  return { left: `${clamp(ratio, 0, 100)}%` };
}

function isActiveMark(value: number): boolean {
  const tolerance = safeStep.value / 2;
  return Math.abs(props.modelValue - value) <= tolerance;
}
</script>

<template>
  <div class="studio-slider" :class="{ 'is-disabled': disabled }">
    <div class="slider-head">
      <span v-if="label" class="slider-label">{{ label }}</span>
      <span class="slider-value font-mono-num">
        {{ displayValue
        }}<span v-if="unit" class="slider-unit">{{ unit }}</span>
      </span>
    </div>

    <div class="slider-track-wrap">
      <div class="slider-track" aria-hidden="true">
        <div class="slider-fill" :style="fillStyle"></div>
      </div>
      <input
        class="slider-input"
        type="range"
        :min="min"
        :max="max"
        :step="safeStep"
        :value="modelValue"
        :disabled="disabled"
        :aria-label="label || '数值'"
        :aria-valuetext="valueText"
        @input="onInput"
      />
      <div class="slider-thumb" :style="thumbStyle" aria-hidden="true"></div>
    </div>

    <div v-if="marks.length > 0" class="slider-marks">
      <button
        v-for="mark in marks"
        :key="mark.value"
        type="button"
        class="slider-mark"
        :class="{ 'is-active': isActiveMark(mark.value) }"
        :style="markStyle(mark.value)"
        :disabled="disabled"
        :title="`跳转到 ${mark.label}`"
        @click="emitValue(mark.value)"
      >
        {{ mark.label }}
      </button>
    </div>
  </div>
</template>

<style scoped>
.studio-slider {
  display: flex;
  width: 100%;
  flex-direction: column;
  gap: 6px;
}

.slider-head {
  display: flex;
  align-items: baseline;
  justify-content: space-between;
  gap: 8px;
  min-height: 18px;
}

.slider-label {
  color: var(--ink-text-secondary);
  font-size: 12px;
  line-height: 1.3;
}

.slider-value {
  margin-left: auto;
  color: var(--ink-text);
  font-size: 12.5px;
  font-variant-numeric: tabular-nums;
  line-height: 1.3;
}

.slider-unit {
  margin-left: 2px;
  color: var(--ink-text-tertiary);
  font-size: 11px;
}

.slider-track-wrap {
  position: relative;
  height: 22px;
  display: flex;
  align-items: center;
}

.slider-track {
  position: absolute;
  inset: 50% 0 auto;
  height: 6px;
  overflow: hidden;
  border-radius: 999px;
  background: var(--ink-line);
  transform: translateY(-50%);
}

.slider-fill {
  height: 100%;
  border-radius: 999px;
  background: var(--studio-accent);
}

.slider-thumb {
  position: absolute;
  top: 50%;
  width: 14px;
  height: 14px;
  border: 2px solid var(--studio-accent);
  border-radius: 50%;
  background: var(--ink-surface);
  box-shadow: var(--studio-shadow-sm);
  transform: translate(-50%, -50%);
  pointer-events: none;
}

.slider-input {
  position: absolute;
  inset: 0;
  width: 100%;
  height: 100%;
  margin: 0;
  padding: 0;
  opacity: 0;
  cursor: pointer;
  -webkit-appearance: none;
  appearance: none;
}

.slider-input:focus-visible {
  outline: none;
}

.slider-input:focus-visible + .slider-thumb {
  outline: 2px solid var(--studio-accent);
  outline-offset: 2px;
}

.slider-input:disabled {
  cursor: not-allowed;
}

.slider-marks {
  position: relative;
  height: 16px;
  margin: 0 7px;
}

.slider-mark {
  position: absolute;
  top: 0;
  padding: 0 3px;
  border: 0;
  border-radius: 4px;
  background: transparent;
  color: var(--ink-text-tertiary);
  font: inherit;
  font-size: 10.5px;
  line-height: 16px;
  white-space: nowrap;
  cursor: pointer;
  transform: translateX(-50%);
  transition: color 100ms ease;
}

.slider-mark:hover:not(:disabled) {
  color: var(--ink-text);
}

.slider-mark.is-active {
  color: var(--studio-accent);
}

.slider-mark:focus-visible {
  outline: 1px solid var(--studio-accent);
  outline-offset: 1px;
}

.slider-mark:disabled {
  cursor: not-allowed;
}

.studio-slider.is-disabled {
  opacity: 0.55;
}

@media (prefers-reduced-motion: reduce) {
  .slider-mark {
    transition: none;
  }
}
</style>
