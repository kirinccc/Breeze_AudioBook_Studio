<script setup lang="ts">
withDefaults(
  defineProps<{
    axis?: "x" | "y";
    dragging?: boolean;
    ariaLabel?: string;
  }>(),
  {
    axis: "x",
    dragging: false,
    ariaLabel: "拖拽调整面板大小，双击恢复默认",
  },
);

const emit = defineEmits<{
  pointerdown: [event: PointerEvent];
  keydown: [event: KeyboardEvent];
  dblclick: [event: MouseEvent];
}>();
</script>

<template>
  <div
    role="separator"
    :aria-orientation="axis === 'x' ? 'vertical' : 'horizontal'"
    tabindex="0"
    :aria-label="ariaLabel"
    title="拖拽调整大小 · 双击恢复默认"
    class="group z-10 flex shrink-0 touch-none select-none items-center justify-center outline-none"
    :class="
      axis === 'x'
        ? '-mx-1 w-2 cursor-col-resize'
        : '-my-1 h-2 cursor-row-resize'
    "
    @pointerdown="emit('pointerdown', $event)"
    @keydown="emit('keydown', $event)"
    @dblclick="emit('dblclick', $event)"
  >
    <span
      class="pointer-events-none transition-colors"
      :class="[
        axis === 'x' ? 'h-full w-px' : 'h-px w-full',
        dragging
          ? 'bg-[var(--studio-accent,#6366f1)]'
          : 'bg-transparent group-hover:bg-[var(--studio-accent,#6366f1)] group-focus-visible:bg-[var(--studio-accent,#6366f1)]',
      ]"
    />
  </div>
</template>
