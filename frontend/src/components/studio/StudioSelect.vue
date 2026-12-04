<script setup lang="ts">
import { computed, nextTick, onBeforeUnmount, ref, watch } from "vue";
import { Check, ChevronDown, Search } from "lucide-vue-next";

interface SelectOption {
  value: string;
  label: string;
  hint?: string;
  group?: string;
}

interface OptionEntry {
  option: SelectOption;
  index: number;
}

interface OptionGroup {
  name: string;
  items: OptionEntry[];
}

const props = withDefaults(
  defineProps<{
    modelValue: string;
    options: SelectOption[];
    placeholder?: string;
    disabled?: boolean;
    searchable?: boolean;
  }>(),
  {
    placeholder: "请选择",
    disabled: false,
    searchable: false,
  },
);

const emit = defineEmits<{
  "update:modelValue": [value: string];
}>();

const rootRef = ref<HTMLDivElement | null>(null);
const triggerRef = ref<HTMLButtonElement | null>(null);
const panelRef = ref<HTMLDivElement | null>(null);
const searchRef = ref<HTMLInputElement | null>(null);

const open = ref(false);
const query = ref("");
const activeIndex = ref(-1);
const dropUp = ref(false);

const selectedOption = computed<SelectOption | null>(
  () => props.options.find((option) => option.value === props.modelValue) ?? null,
);

const displayLabel = computed(() => {
  if (selectedOption.value) {
    return selectedOption.value.label;
  }
  return props.modelValue || props.placeholder;
});

const filteredOptions = computed<SelectOption[]>(() => {
  const keyword = query.value.trim().toLocaleLowerCase();
  if (!keyword) {
    return props.options;
  }
  return props.options.filter((option) =>
    [option.label, option.hint ?? "", option.group ?? ""].some((text) =>
      text.toLocaleLowerCase().includes(keyword),
    ),
  );
});

const groupedOptions = computed<OptionGroup[]>(() => {
  const groups: OptionGroup[] = [];
  const byName = new Map<string, OptionGroup>();
  filteredOptions.value.forEach((option, index) => {
    const name = (option.group ?? "").trim();
    let group = byName.get(name);
    if (!group) {
      group = { name, items: [] };
      byName.set(name, group);
      groups.push(group);
    }
    group.items.push({ option, index });
  });
  return groups;
});

const activeOption = computed<SelectOption | null>(
  () => filteredOptions.value[activeIndex.value] ?? null,
);

const activeOptionId = computed(() =>
  activeOption.value ? optionId(activeIndex.value) : undefined,
);

function optionId(index: number): string {
  return `studio-select-opt-${index}`;
}

function openPanel(): void {
  if (props.disabled || open.value) {
    return;
  }
  open.value = true;
  query.value = "";
  const selectedIndex = filteredOptions.value.findIndex(
    (option) => option.value === props.modelValue,
  );
  activeIndex.value = selectedIndex >= 0 ? selectedIndex : 0;
  void nextTick(() => {
    updatePlacement();
    if (props.searchable) {
      searchRef.value?.focus();
    }
    scrollActiveIntoView();
  });
}

function closePanel(): void {
  open.value = false;
  query.value = "";
  activeIndex.value = -1;
}

function togglePanel(): void {
  if (open.value) {
    closePanel();
    return;
  }
  openPanel();
}

function choose(option: SelectOption): void {
  if (props.disabled) {
    return;
  }
  emit("update:modelValue", option.value);
  closePanel();
  triggerRef.value?.focus();
}

function selectActive(): void {
  const option = activeOption.value;
  if (option) {
    choose(option);
  }
}

function moveActive(step: number): void {
  const count = filteredOptions.value.length;
  if (count === 0) {
    return;
  }
  const base = activeIndex.value < 0 ? (step > 0 ? -1 : 0) : activeIndex.value;
  activeIndex.value = (base + step + count) % count;
  scrollActiveIntoView();
}

function scrollActiveIntoView(): void {
  void nextTick(() => {
    const target = panelRef.value?.querySelector<HTMLElement>(
      `[data-option-index="${activeIndex.value}"]`,
    );
    target?.scrollIntoView({ block: "nearest" });
  });
}

function updatePlacement(): void {
  const trigger = triggerRef.value;
  const panel = panelRef.value;
  if (!trigger || !panel || typeof window === "undefined") {
    return;
  }
  const rect = trigger.getBoundingClientRect();
  const panelHeight = panel.offsetHeight || 260;
  const spaceBelow = window.innerHeight - rect.bottom;
  const spaceAbove = rect.top;
  dropUp.value = spaceBelow < panelHeight + 12 && spaceAbove > spaceBelow;
}

function onDocumentPointerDown(event: PointerEvent): void {
  const root = rootRef.value;
  if (!root || !(event.target instanceof Node)) {
    return;
  }
  if (!root.contains(event.target)) {
    closePanel();
  }
}

function onViewportChange(): void {
  updatePlacement();
}

function onWrapperKeydown(event: KeyboardEvent): void {
  if (props.disabled) {
    return;
  }
  const isTextInput =
    event.target instanceof HTMLInputElement ||
    event.target instanceof HTMLTextAreaElement;

  if (!open.value) {
    if (event.key === "ArrowDown" || event.key === "ArrowUp") {
      event.preventDefault();
      openPanel();
      if (event.key === "ArrowUp") {
        moveActive(-1);
      }
    }
    return;
  }

  switch (event.key) {
    case "ArrowDown":
      event.preventDefault();
      moveActive(1);
      break;
    case "ArrowUp":
      event.preventDefault();
      moveActive(-1);
      break;
    case "Enter":
      event.preventDefault();
      selectActive();
      break;
    case " ":
      if (!isTextInput) {
        event.preventDefault();
        selectActive();
      }
      break;
    case "Escape":
      event.preventDefault();
      closePanel();
      triggerRef.value?.focus();
      break;
    case "Tab":
      closePanel();
      break;
    default:
      break;
  }
}

watch(query, () => {
  activeIndex.value = filteredOptions.value.length > 0 ? 0 : -1;
  void nextTick(() => {
    updatePlacement();
    scrollActiveIntoView();
  });
});

watch(open, (isOpen) => {
  if (typeof document === "undefined") {
    return;
  }
  if (isOpen) {
    document.addEventListener("pointerdown", onDocumentPointerDown, true);
    window.addEventListener("resize", onViewportChange);
    window.addEventListener("scroll", onViewportChange, true);
  } else {
    document.removeEventListener("pointerdown", onDocumentPointerDown, true);
    window.removeEventListener("resize", onViewportChange);
    window.removeEventListener("scroll", onViewportChange, true);
  }
});

onBeforeUnmount(() => {
  if (typeof document !== "undefined") {
    document.removeEventListener("pointerdown", onDocumentPointerDown, true);
    window.removeEventListener("resize", onViewportChange);
    window.removeEventListener("scroll", onViewportChange, true);
  }
});
</script>

<template>
  <div
    ref="rootRef"
    class="studio-select"
    :class="{ 'is-open': open, 'is-disabled': disabled }"
    @keydown="onWrapperKeydown"
  >
    <button
      ref="triggerRef"
      type="button"
      class="select-trigger"
      aria-haspopup="listbox"
      :aria-expanded="open"
      :disabled="disabled"
      @click="togglePanel"
    >
      <span
        class="trigger-label"
        :class="{ 'is-placeholder': !selectedOption }"
      >
        {{ displayLabel }}
      </span>
      <ChevronDown
        class="trigger-chevron"
        :class="{ 'is-flipped': open }"
        :size="15"
        :stroke-width="1.75"
        aria-hidden="true"
      />
    </button>

    <Transition name="select-pop">
      <div
        v-if="open"
        ref="panelRef"
        class="select-panel"
        :class="{ 'is-drop-up': dropUp }"
        role="listbox"
        :aria-activedescendant="activeOptionId"
      >
        <div v-if="searchable" class="select-search">
          <Search
            class="search-icon"
            :size="14"
            :stroke-width="1.75"
            aria-hidden="true"
          />
          <input
            ref="searchRef"
            v-model="query"
            type="text"
            class="search-input"
            placeholder="搜索选项"
            aria-label="搜索选项"
            autocomplete="off"
            spellcheck="false"
          />
        </div>

        <div class="select-list">
          <template v-for="group in groupedOptions" :key="group.name || '__all'">
            <div v-if="group.name" class="group-title">{{ group.name }}</div>
            <button
              v-for="entry in group.items"
              :id="optionId(entry.index)"
              :key="entry.option.value"
              type="button"
              class="select-option"
              :class="{
                'is-active': entry.index === activeIndex,
                'is-selected': entry.option.value === modelValue,
              }"
              role="option"
              :aria-selected="entry.option.value === modelValue"
              :data-option-index="entry.index"
              @click="choose(entry.option)"
              @mouseenter="activeIndex = entry.index"
            >
              <span class="option-text">
                <span class="option-label">{{ entry.option.label }}</span>
                <span v-if="entry.option.hint" class="option-hint">
                  {{ entry.option.hint }}
                </span>
              </span>
              <Check
                v-if="entry.option.value === modelValue"
                class="option-check"
                :size="14"
                :stroke-width="1.75"
                aria-hidden="true"
              />
            </button>
          </template>

          <p v-if="filteredOptions.length === 0" class="select-empty">
            无匹配选项
          </p>
        </div>
      </div>
    </Transition>
  </div>
</template>

<style scoped>
.studio-select {
  position: relative;
  width: 100%;
}

.select-trigger {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 8px;
  width: 100%;
  min-height: 36px;
  padding: 0 10px 0 12px;
  border: 1px solid var(--ink-line);
  border-radius: 10px;
  background: var(--ink-surface);
  color: var(--ink-text);
  font: inherit;
  font-size: 13px;
  line-height: 1.3;
  text-align: left;
  cursor: pointer;
  transition:
    border-color 120ms ease,
    background-color 120ms ease,
    color 120ms ease;
}

.select-trigger:hover:not(:disabled) {
  border-color: var(--ink-text-tertiary);
}

.select-trigger:focus-visible {
  outline: none;
  border-color: var(--studio-accent);
  box-shadow: 0 0 0 3px var(--studio-ring);
}

.select-trigger:disabled {
  color: var(--ink-text-tertiary);
  background: var(--ink-surface-subtle);
  cursor: not-allowed;
}

.trigger-label {
  min-width: 0;
  overflow: hidden;
  white-space: nowrap;
  text-overflow: ellipsis;
}

.trigger-label.is-placeholder {
  color: var(--ink-text-tertiary);
}

.trigger-chevron {
  flex: none;
  color: var(--ink-text-tertiary);
  transition: transform 140ms ease;
}

.trigger-chevron.is-flipped {
  transform: rotate(180deg);
}

.select-panel {
  position: absolute;
  z-index: 40;
  top: calc(100% + 6px);
  right: 0;
  left: 0;
  display: flex;
  flex-direction: column;
  max-height: 288px;
  overflow: hidden;
  border: 1px solid var(--ink-line);
  border-radius: 12px;
  background: var(--ink-surface);
  box-shadow: var(--studio-shadow-md);
}

.select-panel.is-drop-up {
  top: auto;
  bottom: calc(100% + 6px);
}

.select-search {
  display: flex;
  align-items: center;
  gap: 6px;
  margin: 6px;
  padding: 0 8px;
  border: 1px solid var(--ink-line);
  border-radius: 8px;
  background: var(--ink-surface-subtle);
}

.select-search:focus-within {
  border-color: var(--studio-accent);
}

.search-icon {
  flex: none;
  color: var(--ink-text-tertiary);
}

.search-input {
  width: 100%;
  padding: 7px 0;
  border: 0;
  background: transparent;
  color: var(--ink-text);
  font: inherit;
  font-size: 12.5px;
  line-height: 1.2;
  outline: none;
}

.search-input::placeholder {
  color: var(--ink-text-tertiary);
}

.select-list {
  min-height: 0;
  padding: 4px;
  overflow-y: auto;
}

.group-title {
  padding: 8px 8px 4px;
  color: var(--ink-text-tertiary);
  font-size: 10.5px;
  font-weight: 600;
  letter-spacing: 0.04em;
}

.select-option {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 8px;
  width: 100%;
  padding: 7px 8px;
  border: 0;
  border-radius: 8px;
  background: transparent;
  color: var(--ink-text);
  font: inherit;
  font-size: 12.5px;
  line-height: 1.35;
  text-align: left;
  cursor: pointer;
  transition: background-color 100ms ease;
}

.select-option.is-active {
  background: var(--ink-chip);
}

.select-option.is-selected {
  color: var(--studio-accent);
}

.option-text {
  display: flex;
  min-width: 0;
  flex-direction: column;
  gap: 1px;
}

.option-label {
  overflow: hidden;
  white-space: nowrap;
  text-overflow: ellipsis;
}

.option-hint {
  overflow: hidden;
  color: var(--ink-text-tertiary);
  font-size: 11px;
  white-space: nowrap;
  text-overflow: ellipsis;
}

.option-check {
  flex: none;
  color: var(--studio-accent);
}

.select-empty {
  margin: 0;
  padding: 18px 8px;
  color: var(--ink-text-tertiary);
  font-size: 12px;
  text-align: center;
}

.select-pop-enter-active,
.select-pop-leave-active {
  transition:
    opacity 120ms ease,
    transform 120ms ease;
}

.select-pop-enter-from,
.select-pop-leave-to {
  opacity: 0;
  transform: translateY(-4px);
}

@media (prefers-reduced-motion: reduce) {
  .select-trigger,
  .trigger-chevron,
  .select-option,
  .select-pop-enter-active,
  .select-pop-leave-active {
    transition: none;
  }
}
</style>
