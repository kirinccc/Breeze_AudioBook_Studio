import { onBeforeUnmount, onMounted, ref, type Ref } from "vue";

export type ResizeAxis = "x" | "y";
export type ResizeEdge = "left" | "right" | "top" | "bottom";

export interface ResizablePaneOptions {
  /** localStorage 键名（自动拼前缀 "inkstudio.pane."） */
  storageKey: string;
  defaultSize: number;
  minSize: number;
  maxSize: number | (() => number);
  axis?: ResizeAxis;
  /** 拖拽手柄位于该面板的哪一侧边缘 */
  edge: ResizeEdge;
}

export interface ResizablePaneReturn {
  size: Ref<number>;
  dragging: Ref<boolean>;
  onPointerDown: (event: PointerEvent) => void;
  onKeyDown: (event: KeyboardEvent) => void;
  resetSize: () => void;
  clampSize: () => void;
}

const STORAGE_PREFIX = "inkstudio.pane.";
const STEP = 16;

export function useResizablePane(
  options: ResizablePaneOptions,
): ResizablePaneReturn {
  const axis: ResizeAxis =
    options.axis ??
    (options.edge === "left" || options.edge === "right" ? "x" : "y");
  const storageId = `${STORAGE_PREFIX}${options.storageKey}`;

  const size = ref(options.defaultSize);
  const dragging = ref(false);

  let startX = 0;
  let startY = 0;
  let startSize = 0;
  let previousCursor = "";
  let previousUserSelect = "";
  let bodyStyleCaptured = false;
  let dragListenersAttached = false;

  function resolveMax(): number {
    const raw =
      typeof options.maxSize === "function" ? options.maxSize() : options.maxSize;
    const value = Number(raw);
    if (!Number.isFinite(value)) {
      return options.minSize;
    }
    return Math.max(options.minSize, value);
  }

  function clampValue(value: number): number {
    const next = Number.isFinite(value) ? value : options.defaultSize;
    return Math.min(resolveMax(), Math.max(options.minSize, next));
  }

  function readStoredSize(): number {
    if (typeof window === "undefined") {
      return clampValue(options.defaultSize);
    }
    try {
      const raw = window.localStorage.getItem(storageId);
      if (raw !== null && raw.trim() !== "") {
        const parsed = Number(raw);
        if (Number.isFinite(parsed)) {
          return clampValue(parsed);
        }
      }
    } catch {
      // localStorage may be unavailable (privacy mode / quota).
    }
    return clampValue(options.defaultSize);
  }

  function persistSize(): void {
    if (typeof window === "undefined") {
      return;
    }
    try {
      window.localStorage.setItem(storageId, String(size.value));
    } catch {
      // Ignore quota or privacy-mode failures.
    }
  }

  function clampSize(): void {
    size.value = clampValue(size.value);
  }

  function resetSize(): void {
    size.value = clampValue(options.defaultSize);
    if (typeof window === "undefined") {
      return;
    }
    try {
      window.localStorage.removeItem(storageId);
    } catch {
      // Ignore storage failures.
    }
  }

  function applyBodyStyle(): void {
    if (bodyStyleCaptured) {
      return;
    }
    previousCursor = document.body.style.cursor;
    previousUserSelect = document.body.style.userSelect;
    document.body.style.cursor = axis === "x" ? "col-resize" : "row-resize";
    document.body.style.userSelect = "none";
    bodyStyleCaptured = true;
  }

  function restoreBodyStyle(): void {
    if (!bodyStyleCaptured) {
      return;
    }
    document.body.style.cursor = previousCursor;
    document.body.style.userSelect = previousUserSelect;
    bodyStyleCaptured = false;
  }

  function computeDelta(event: PointerEvent): number {
    switch (options.edge) {
      case "left":
        return startX - event.clientX;
      case "right":
        return event.clientX - startX;
      case "top":
        return startY - event.clientY;
      case "bottom":
      default:
        return event.clientY - startY;
    }
  }

  function handlePointerMove(event: PointerEvent): void {
    if (!dragging.value) {
      return;
    }
    size.value = Math.round(clampValue(startSize + computeDelta(event)));
  }

  function detachDragListeners(): void {
    if (!dragListenersAttached) {
      return;
    }
    window.removeEventListener("pointermove", handlePointerMove);
    window.removeEventListener("pointerup", handlePointerUp);
    window.removeEventListener("pointercancel", handlePointerUp);
    dragListenersAttached = false;
  }

  function handlePointerUp(): void {
    if (!dragging.value && !dragListenersAttached) {
      return;
    }
    detachDragListeners();
    restoreBodyStyle();
    dragging.value = false;
    persistSize();
  }

  function onPointerDown(event: PointerEvent): void {
    if (event.button !== 0 || dragging.value) {
      return;
    }
    event.preventDefault();
    dragging.value = true;
    startX = event.clientX;
    startY = event.clientY;
    startSize = size.value;
    applyBodyStyle();
    if (!dragListenersAttached) {
      window.addEventListener("pointermove", handlePointerMove);
      window.addEventListener("pointerup", handlePointerUp);
      window.addEventListener("pointercancel", handlePointerUp);
      dragListenersAttached = true;
    }
  }

  function onKeyDown(event: KeyboardEvent): void {
    if (event.key === "Home") {
      event.preventDefault();
      resetSize();
      return;
    }
    let next: number | null = null;
    if (axis === "x") {
      if (event.key === "ArrowLeft") {
        next = size.value + (options.edge === "left" ? STEP : -STEP);
      } else if (event.key === "ArrowRight") {
        next = size.value + (options.edge === "right" ? STEP : -STEP);
      }
    } else if (event.key === "ArrowUp") {
      next = size.value + (options.edge === "top" ? STEP : -STEP);
    } else if (event.key === "ArrowDown") {
      next = size.value + (options.edge === "bottom" ? STEP : -STEP);
    }
    if (next === null) {
      return;
    }
    event.preventDefault();
    size.value = Math.round(clampValue(next));
    persistSize();
  }

  size.value = readStoredSize();

  onMounted(() => {
    window.addEventListener("resize", clampSize);
  });

  onBeforeUnmount(() => {
    window.removeEventListener("resize", clampSize);
    detachDragListeners();
    restoreBodyStyle();
    dragging.value = false;
  });

  return {
    size,
    dragging,
    onPointerDown,
    onKeyDown,
    resetSize,
    clampSize,
  };
}
