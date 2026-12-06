import {
  onActivated,
  onBeforeUnmount,
  onDeactivated,
  watch,
  type WatchSource,
} from "vue";

export type OverlayKind = "modal" | "popover";

export interface OverlayLayerOptions {
  kind: OverlayKind;
  close: () => void;
  closeOnModalOpen?: boolean;
}

interface OverlayEntry {
  id: number;
  kind: OverlayKind;
  close: () => void;
  closeOnModalOpen: boolean;
}

const stack: OverlayEntry[] = [];
let nextId = 0;

function handleEscape(event: KeyboardEvent): void {
  if (
    event.key !== "Escape" ||
    event.isComposing ||
    event.defaultPrevented ||
    stack.length === 0
  ) {
    return;
  }

  const top = stack[stack.length - 1];
  event.preventDefault();
  event.stopPropagation();
  top.close();
}

function attachKeydownListener(): void {
  if (typeof window === "undefined") {
    return;
  }
  window.addEventListener("keydown", handleEscape);
}

function detachKeydownListener(): void {
  if (typeof window === "undefined") {
    return;
  }
  window.removeEventListener("keydown", handleEscape);
}

function unregister(id: number): void {
  const index = stack.findIndex((entry) => entry.id === id);
  if (index !== -1) {
    stack.splice(index, 1);
  }
  if (stack.length === 0) {
    detachKeydownListener();
  }
}

export function closeAllPopovers(): void {
  const popovers = stack.filter(
    (entry) => entry.kind === "popover" && entry.closeOnModalOpen !== false,
  );
  for (const entry of popovers) {
    entry.close();
  }
}

export function hasActiveOverlay(kind?: OverlayKind): boolean {
  if (kind === undefined) {
    return stack.length > 0;
  }
  return stack.some((entry) => entry.kind === kind);
}

function register(entry: OverlayEntry): void {
  unregister(entry.id);

  if (entry.kind === "modal") {
    closeAllPopovers();
  }

  const wasEmpty = stack.length === 0;
  stack.push(entry);
  if (wasEmpty) {
    attachKeydownListener();
  }
}

export function useOverlayLayer(
  openSource: WatchSource<boolean>,
  options: OverlayLayerOptions,
): void {
  const id = nextId++;
  const entry: OverlayEntry = {
    id,
    kind: options.kind,
    close: options.close,
    closeOnModalOpen: options.closeOnModalOpen !== false,
  };

  let keptAliveActive = true;
  let currentOpen = false;

  watch(
    openSource,
    (isOpen) => {
      currentOpen = Boolean(isOpen);
      if (currentOpen && keptAliveActive) {
        register(entry);
      } else {
        unregister(id);
      }
    },
    { immediate: true },
  );

  onDeactivated(() => {
    keptAliveActive = false;
    if (options.kind === "popover" && currentOpen) {
      options.close();
    }
    unregister(id);
  });

  onActivated(() => {
    keptAliveActive = true;
    if (currentOpen) {
      register(entry);
    }
  });

  onBeforeUnmount(() => {
    keptAliveActive = false;
    unregister(id);
  });
}
