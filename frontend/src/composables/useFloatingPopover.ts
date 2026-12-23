import {
  nextTick,
  onBeforeUnmount,
  onDeactivated,
  ref,
  watch,
  type CSSProperties,
  type Ref,
} from "vue";

export interface FloatingPopoverOptions {
  triggerRef: Ref<HTMLElement | null>;
  panelRef: Ref<HTMLElement | null>;
  rootRef: Ref<HTMLElement | null>;
  open: Ref<boolean>;
  minWidth?: number;
  maxHeight?: number;
  /** 期望至少能完整展示的弹窗高度，低于该值且上方空间更大时翻转向上 */
  preferredMinHeight?: number;
  /** 水平对齐方式：start 贴触发器左缘，end 优先贴触发器右缘 */
  align?: "start" | "end";
  /** 底部避让安全区（px），默认自动探测可见的 [data-studio-audiobar] 高度 */
  bottomSafeArea?: number;
  offset?: number;
  viewportPadding?: number;
  onClose: () => void;
}

export interface FloatingPopoverReturn {
  panelStyle: Ref<CSSProperties>;
  dropUp: Ref<boolean>;
  updatePosition: () => void;
}

export function useFloatingPopover(
  options: FloatingPopoverOptions,
): FloatingPopoverReturn {
  const minWidth = options.minWidth ?? 0;
  const maxHeight = options.maxHeight ?? 320;
  const offset = options.offset ?? 6;
  const padding = options.viewportPadding ?? 8;

  const panelStyle = ref<CSSProperties>({});
  const dropUp = ref(false);

  let rafId: number | null = null;
  let listenersAttached = false;

  function cancelScheduledUpdate(): void {
    if (rafId === null) {
      return;
    }
    if (typeof window !== "undefined") {
      window.cancelAnimationFrame(rafId);
    }
    rafId = null;
  }

  function scheduleUpdate(): void {
    if (typeof window === "undefined") {
      return;
    }
    cancelScheduledUpdate();
    rafId = window.requestAnimationFrame(() => {
      rafId = null;
      updatePosition();
    });
  }

  function resolveBottomReserve(vh: number): number {
    const explicit = options.bottomSafeArea ?? 0;
    if (explicit > 0) {
      return explicit;
    }
    if (typeof document === "undefined") {
      return 0;
    }
    let reserve = 0;
    const bars = document.querySelectorAll<HTMLElement>("[data-studio-audiobar]");
    bars.forEach((bar) => {
      const barRect = bar.getBoundingClientRect();
      if (
        barRect.height > 0 &&
        barRect.width > 0 &&
        barRect.top < vh &&
        barRect.bottom > 0 &&
        barRect.top > vh * 0.5
      ) {
        reserve = Math.max(reserve, Math.max(0, vh - barRect.top));
      }
    });
    return reserve;
  }

  function updatePosition(): void {
    if (!options.open.value || typeof window === "undefined") {
      return;
    }
    const trigger = options.triggerRef.value;
    if (!trigger) {
      return;
    }
    const rect = trigger.getBoundingClientRect();
    const vw = window.innerWidth;
    const vh = window.innerHeight;
    if (
      (rect.width === 0 && rect.height === 0) ||
      rect.bottom < 0 ||
      rect.top > vh ||
      rect.right < 0 ||
      rect.left > vw
    ) {
      options.onClose();
      return;
    }
    const maxAllowedWidth = Math.max(160, vw - padding * 2);
    const width = Math.min(Math.max(rect.width, minWidth), maxAllowedWidth);
    const rawLeft =
      options.align === "end" ? rect.right - width : rect.left;
    const left = Math.max(padding, Math.min(rawLeft, vw - width - padding));

    const bottomReserve = resolveBottomReserve(vh);
    const usableBottom = Math.max(padding, vh - bottomReserve - padding);
    const spaceBelow = Math.max(0, usableBottom - rect.bottom - offset);
    const spaceAbove = Math.max(0, rect.top - offset - padding);

    const panel = options.panelRef.value;
    const targetHeight = Math.min(maxHeight, panel?.scrollHeight || maxHeight);
    const flipThreshold = Math.min(
      targetHeight,
      options.preferredMinHeight ?? Math.min(maxHeight, 320),
    );
    const shouldDropUp =
      spaceAbove > spaceBelow &&
      (spaceBelow < flipThreshold ||
        (spaceBelow < maxHeight * 0.72 && spaceAbove >= spaceBelow + 80));
    dropUp.value = shouldDropUp;
    panelStyle.value = shouldDropUp
      ? {
          position: "fixed",
          left: `${Math.round(left)}px`,
          width: `${Math.round(width)}px`,
          top: "auto",
          bottom: `${Math.round(Math.max(padding, vh - rect.top + offset))}px`,
          maxHeight: `${Math.round(Math.max(160, Math.min(maxHeight, spaceAbove)))}px`,
          zIndex: "var(--z-popover, 55)",
        }
      : {
          position: "fixed",
          left: `${Math.round(left)}px`,
          width: `${Math.round(width)}px`,
          top: `${Math.round(rect.bottom + offset)}px`,
          bottom: "auto",
          maxHeight: `${Math.round(Math.max(160, Math.min(maxHeight, spaceBelow)))}px`,
          zIndex: "var(--z-popover, 55)",
        };
  }

  function onPointerDown(event: PointerEvent): void {
    if (
      event.target instanceof Node &&
      !options.rootRef.value?.contains(event.target) &&
      !options.panelRef.value?.contains(event.target)
    ) {
      options.onClose();
    }
  }

  function onScroll(event: Event): void {
    if (
      options.panelRef.value &&
      event.target instanceof Node &&
      options.panelRef.value.contains(event.target)
    ) {
      return;
    }
    scheduleUpdate();
  }

  function attachListeners(): void {
    if (
      listenersAttached ||
      typeof document === "undefined" ||
      typeof window === "undefined"
    ) {
      return;
    }
    document.addEventListener("pointerdown", onPointerDown, true);
    window.addEventListener("resize", scheduleUpdate);
    window.addEventListener("scroll", onScroll, true);
    listenersAttached = true;
  }

  function detachListeners(): void {
    if (listenersAttached) {
      if (typeof document !== "undefined") {
        document.removeEventListener("pointerdown", onPointerDown, true);
      }
      if (typeof window !== "undefined") {
        window.removeEventListener("resize", scheduleUpdate);
        window.removeEventListener("scroll", onScroll, true);
      }
      listenersAttached = false;
    }
    cancelScheduledUpdate();
  }

  watch(options.open, (isOpen) => {
    if (isOpen) {
      attachListeners();
      updatePosition();
      void nextTick(() => {
        updatePosition();
        scheduleUpdate();
      });
    } else {
      detachListeners();
    }
  });

  onDeactivated(() => {
    detachListeners();
    if (options.open.value) {
      options.onClose();
    }
  });

  onBeforeUnmount(() => {
    detachListeners();
  });

  return { panelStyle, dropUp, updatePosition };
}
