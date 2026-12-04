<script setup lang="ts">
import { LoaderCircle } from "lucide-vue-next";
import { onBeforeUnmount, watch } from "vue";

const props = withDefaults(
  defineProps<{
    open: boolean;
    title: string;
    message: string;
    confirmLabel?: string;
    cancelLabel?: string;
    danger?: boolean;
    busy?: boolean;
  }>(),
  {
    confirmLabel: "确认",
    cancelLabel: "取消",
    danger: false,
    busy: false,
  },
);

const emit = defineEmits<{
  confirm: [];
  cancel: [];
}>();

function cancel(): void {
  if (props.busy) {
    return;
  }
  emit("cancel");
}

function confirm(): void {
  if (props.busy) {
    return;
  }
  emit("confirm");
}

function onKeydown(event: KeyboardEvent): void {
  if (event.key === "Escape" && !props.busy) {
    event.preventDefault();
    emit("cancel");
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
  <Teleport to="body">
    <div
      v-if="open"
      class="fixed inset-0 z-[70] flex items-center justify-center bg-black/30 p-4"
      @click.self="cancel"
    >
      <div
        role="dialog"
        aria-modal="true"
        aria-labelledby="confirm-modal-title"
        aria-describedby="confirm-modal-message"
        class="studio-modal-card w-full max-w-sm rounded-2xl p-5 select-text"
      >
        <h2
          id="confirm-modal-title"
          class="text-sm font-semibold text-ink-text"
        >
          {{ title }}
        </h2>
        <p
          id="confirm-modal-message"
          class="mt-2 whitespace-pre-line text-xs leading-relaxed text-ink-secondary"
        >
          {{ message }}
        </p>

        <div class="mt-5 flex items-center justify-end gap-2">
          <button
            type="button"
            class="ink-btn px-3 py-1.5 text-xs"
            :disabled="busy"
            @click="cancel"
          >
            {{ cancelLabel }}
          </button>
          <button
            type="button"
            class="ink-btn px-3 py-1.5 text-xs"
            :class="
              danger
                ? 'border-transparent bg-ink-err text-white hover:opacity-90'
                : 'ink-btn-solid'
            "
            :disabled="busy"
            @click="confirm"
          >
            <LoaderCircle
              v-if="busy"
              class="animate-spin"
              :size="14"
              :stroke-width="1.75"
              aria-hidden="true"
            />
            {{ confirmLabel }}
          </button>
        </div>
      </div>
    </div>
  </Teleport>
</template>
