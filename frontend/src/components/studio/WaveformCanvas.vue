<script setup lang="ts">
import { computed, onBeforeUnmount, onMounted, ref, watch } from "vue";

const props = withDefaults(
  defineProps<{
    peaks: number[];
    progress: number;
    pauseTailRatio?: number;
    height?: number;
    interactive?: boolean;
    activeColor?: string;
  }>(),
  {
    pauseTailRatio: 0,
    height: 36,
    interactive: true,
    activeColor: "",
  },
);

const emit = defineEmits<{
  seek: [ratio: number];
}>();

interface WaveBar {
  x: number;
  y: number;
  width: number;
  height: number;
  radius: number;
}

const canvasRef = ref<HTMLCanvasElement | null>(null);

const canvasHeight = computed(() => {
  const value = Number.isFinite(props.height) ? props.height : 36;
  return Math.max(8, value);
});

const canvasStyle = computed(() => ({
  height: `${canvasHeight.value}px`,
}));

let resizeObserver: ResizeObserver | null = null;
let themeObserver: MutationObserver | null = null;
let dragging = false;

function clamp01(value: number): number {
  if (!Number.isFinite(value)) {
    return 0;
  }
  return Math.min(1, Math.max(0, value));
}

function readToken(name: string, fallback: string): string {
  if (typeof window === "undefined") {
    return fallback;
  }
  const target =
    canvasRef.value ??
    (typeof document !== "undefined" ? document.documentElement : null);
  if (!target) {
    return fallback;
  }
  const value = getComputedStyle(target).getPropertyValue(name).trim();
  return value || fallback;
}

function resolveColor(value: string, fallback: string): string {
  const text = (value ?? "").trim();
  if (!text) {
    return fallback;
  }
  if (text.startsWith("--")) {
    return readToken(text, fallback);
  }
  const tokenMatch = /^var\(\s*(--[\w-]+)\s*(?:,\s*(.+))?\)$/.exec(text);
  if (tokenMatch) {
    return readToken(tokenMatch[1], tokenMatch[2]?.trim() || fallback);
  }
  return text;
}

function traceRoundedRect(
  ctx: CanvasRenderingContext2D,
  x: number,
  y: number,
  width: number,
  height: number,
  radius: number,
): void {
  const safeRadius = Math.max(
    0,
    Math.min(radius, width / 2, height / 2),
  );
  ctx.beginPath();
  ctx.moveTo(x + safeRadius, y);
  ctx.lineTo(x + width - safeRadius, y);
  ctx.quadraticCurveTo(x + width, y, x + width, y + safeRadius);
  ctx.lineTo(x + width, y + height - safeRadius);
  ctx.quadraticCurveTo(
    x + width,
    y + height,
    x + width - safeRadius,
    y + height,
  );
  ctx.lineTo(x + safeRadius, y + height);
  ctx.quadraticCurveTo(x, y + height, x, y + height - safeRadius);
  ctx.lineTo(x, y + safeRadius);
  ctx.quadraticCurveTo(x, y, x + safeRadius, y);
  ctx.closePath();
}

function fillBars(
  ctx: CanvasRenderingContext2D,
  bars: WaveBar[],
  color: string,
): void {
  ctx.fillStyle = color;
  for (const bar of bars) {
    traceRoundedRect(
      ctx,
      bar.x,
      bar.y,
      bar.width,
      bar.height,
      bar.radius,
    );
    ctx.fill();
  }
}

function draw(): void {
  const canvas = canvasRef.value;
  if (!canvas || typeof window === "undefined") {
    return;
  }
  const cssWidth = canvas.clientWidth;
  if (cssWidth <= 0) {
    return;
  }

  const dpr = Math.max(1, window.devicePixelRatio || 1);
  const pixelWidth = Math.max(1, Math.round(cssWidth * dpr));
  const pixelHeight = Math.max(1, Math.round(canvasHeight.value * dpr));
  if (canvas.width !== pixelWidth) {
    canvas.width = pixelWidth;
  }
  if (canvas.height !== pixelHeight) {
    canvas.height = pixelHeight;
  }

  const ctx = canvas.getContext("2d");
  if (!ctx) {
    return;
  }
  ctx.setTransform(dpr, 0, 0, dpr, 0, 0);
  ctx.clearRect(0, 0, cssWidth, canvasHeight.value);

  const width = cssWidth;
  const height = canvasHeight.value;
  const activeColor = resolveColor(
    props.activeColor,
    readToken("--studio-accent", "#2563EB"),
  );
  const idleColor = readToken("--ink-text-tertiary", "#94A3B8");
  const tailColor = readToken("--ink-line", "#E5E7EB");

  const tailRatio = clamp01(props.pauseTailRatio);
  if (tailRatio > 0) {
    const tailWidth = Math.max(2, width * tailRatio);
    ctx.save();
    ctx.globalAlpha = 0.6;
    traceRoundedRect(
      ctx,
      width - tailWidth,
      1,
      Math.max(1, tailWidth - 1),
      Math.max(1, height - 2),
      6,
    );
    ctx.fillStyle = tailColor;
    ctx.fill();
    ctx.restore();
  }

  const sourcePeaks = Array.isArray(props.peaks) ? props.peaks : [];
  const count = sourcePeaks.length;
  if (count === 0) {
    return;
  }

  const gap = width < 120 ? 1.5 : 2;
  const barWidth = Math.max(
    1,
    (width - gap * Math.max(0, count - 1)) / count,
  );
  const radius = Math.min(barWidth / 2, 3);
  const centerY = height / 2;
  const maxBarHeight = Math.max(2, height - 4);

  const bars: WaveBar[] = sourcePeaks.map((raw, index) => {
    const peak = clamp01(Number.isFinite(raw) ? raw : 0);
    const barHeight = Math.max(2, peak * maxBarHeight);
    return {
      x: index * (barWidth + gap),
      y: centerY - barHeight / 2,
      width: barWidth,
      height: barHeight,
      radius,
    };
  });

  fillBars(ctx, bars, idleColor);

  const progressWidth = clamp01(props.progress) * width;
  if (progressWidth > 0) {
    ctx.save();
    ctx.beginPath();
    ctx.rect(0, 0, progressWidth, height);
    ctx.clip();
    fillBars(ctx, bars, activeColor);
    ctx.restore();
  }
}

function ratioFromEvent(event: PointerEvent): number {
  const canvas = canvasRef.value;
  if (!canvas) {
    return 0;
  }
  const rect = canvas.getBoundingClientRect();
  if (rect.width <= 0) {
    return 0;
  }
  return clamp01((event.clientX - rect.left) / rect.width);
}

function onPointerDown(event: PointerEvent): void {
  if (!props.interactive || event.button !== 0) {
    return;
  }
  const canvas = canvasRef.value;
  if (!canvas) {
    return;
  }
  dragging = true;
  try {
    canvas.setPointerCapture(event.pointerId);
  } catch {
    // Pointer capture is best effort.
  }
  event.preventDefault();
  emit("seek", ratioFromEvent(event));
}

function onPointerMove(event: PointerEvent): void {
  if (!dragging || !props.interactive) {
    return;
  }
  emit("seek", ratioFromEvent(event));
}

function onPointerUp(event: PointerEvent): void {
  if (!dragging) {
    return;
  }
  dragging = false;
  const canvas = canvasRef.value;
  if (canvas) {
    try {
      if (canvas.hasPointerCapture(event.pointerId)) {
        canvas.releasePointerCapture(event.pointerId);
      }
    } catch {
      // Releasing an already-lost capture is harmless.
    }
  }
  emit("seek", ratioFromEvent(event));
}

function onPointerCancel(): void {
  dragging = false;
}

watch(
  () => [
    props.peaks,
    props.progress,
    props.pauseTailRatio,
    props.height,
    props.activeColor,
  ] as const,
  () => draw(),
  { deep: true },
);

onMounted(() => {
  draw();
  if (typeof ResizeObserver !== "undefined" && canvasRef.value) {
    resizeObserver = new ResizeObserver(() => draw());
    resizeObserver.observe(canvasRef.value);
  }
  if (typeof MutationObserver !== "undefined" && typeof document !== "undefined") {
    themeObserver = new MutationObserver(() => draw());
    themeObserver.observe(document.documentElement, {
      attributes: true,
      attributeFilter: ["data-theme", "class"],
    });
  }
});

onBeforeUnmount(() => {
  dragging = false;
  resizeObserver?.disconnect();
  resizeObserver = null;
  themeObserver?.disconnect();
  themeObserver = null;
});
</script>

<template>
  <canvas
    ref="canvasRef"
    class="waveform-canvas"
    :class="{ 'is-interactive': interactive }"
    :style="canvasStyle"
    role="img"
    aria-label="音频波形"
    @pointerdown="onPointerDown"
    @pointermove="onPointerMove"
    @pointerup="onPointerUp"
    @pointercancel="onPointerCancel"
  ></canvas>
</template>

<style scoped>
.waveform-canvas {
  display: block;
  width: 100%;
  touch-action: none;
  user-select: none;
}

.waveform-canvas.is-interactive {
  cursor: pointer;
}
</style>
