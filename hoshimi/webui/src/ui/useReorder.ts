import { nextTick, onBeforeUnmount, ref, type Ref } from 'vue';
import { captureLayout, playFlip, settle } from '@/ui/flip';
import { milliseconds, prefersReducedMotion } from '@/ui/motion/transitions';

/** How far the pointer must travel before a press becomes a drag. */
const DRAG_THRESHOLD_PX = 5;

/** One row's box, relative to the list that holds it. */
interface SlotBox {
  x: number;
  y: number;
  width: number;
  height: number;
}

export interface ReorderOptions<Row extends { id: string }> {
  /** The list itself: the frame every row's box is measured against. */
  list: Ref<HTMLElement | null>;
  rows: Ref<Row[]>;
  /** The rows a change of place slides — the held one excluded. */
  flipTargets(): HTMLElement[];
  rowElement(id: string): HTMLElement | null;
  /** Drops every row's travel, so a measurement is of the real layout. */
  settlePlaces(): void;
  reorder(rows: Row[], from: number, to: number): Row[];
  /** Writes the dropped order; the row is already in its place, so nothing slides. */
  commit(next: Row[]): void;
  /**
   * Undo a dropped order whose write was refused.
   *
   * The list keeps the dropped order on screen until this is called, because
   * the drop *is* the new order: putting the old one back while the write is in
   * flight shows the previous arrangement for as long as the request takes,
   * then snaps to the new one. Only a refusal is a reason to travel back, and
   * then it travels rather than snapping — a rejected drop that simply jumped
   * would look like a second reorder rather than the undoing of the first.
   */
  revert(previous: Row[]): void;
}

/**
 * Pointer reordering of a vertical list.
 *
 * Three things move, and the row under the pointer is only one of them:
 *
 * - the held row is lifted out of the flow and offset to follow the pointer exactly, so it stays
 *   under the finger however far it travels;
 * - the rows it passes reorder as it goes and slide aside (`flip.ts`), so the order on screen is
 *   always the order a drop would write;
 * - the place it would land in is outlined the whole time, because a held row sitting under the
 *   pointer says where it *is*, not where it is going.
 *
 * A press that never travels is not a drag: below `DRAG_THRESHOLD_PX` nothing is lifted, so a click
 * on the handle (or a tap) still behaves like a click.
 */
export function useReorder<Row extends { id: string }>(options: ReorderOptions<Row>) {
  const draggingId = ref<string | null>(null);
  /** Where the held row would land if it were dropped now. */
  const dropSlot = ref<SlotBox | null>(null);
  /** A just-dropped row, for as long as it is still travelling to its place. */
  const settlingId = ref<string | null>(null);

  let drag: {
    pointerId: number;
    startX: number;
    startY: number;
    /** Where the row sat when the press began, so a failed write can undo it. */
    original: Row[];
    /** The rows' places, measured once at the press: which row occupies a slot changes, the slots do not. */
    slots: SlotBox[];
    /** Where the list sat at the press, so a scroll under the pointer moves the slots without the held row. */
    baseY: number;
    startIndex: number;
    index: number;
    active: boolean;
    element: HTMLElement | null;
  } | null = null;

  let settleTimer: number | null = null;

  function start(id: string, event: PointerEvent): void {
    if (event.button !== 0 || drag !== null) return;
    const index = options.rows.value.findIndex((row) => row.id === id);
    if (index === -1) return;
    // Nothing to measure against means nothing to drag: leave the press to the page rather than
    // swallowing it and leaving a half-started gesture behind.
    if (!options.list.value) return;
    event.preventDefault();
    // Anything still travelling from an earlier change would measure as being between rows.
    clearSettleTimer();
    options.settlePlaces();
    const base = options.list.value?.getBoundingClientRect();
    drag = {
      pointerId: event.pointerId,
      startX: event.clientX,
      startY: event.clientY,
      original: options.rows.value,
      slots: measureSlots(),
      baseY: base?.top ?? 0,
      startIndex: index,
      index,
      active: false,
      element: null,
    };
    window.addEventListener('pointermove', move);
    window.addEventListener('pointerup', end);
    window.addEventListener('pointercancel', cancel);
  }

  /** Each row's place, relative to the list so the list may scroll under it. */
  function measureSlots(): SlotBox[] {
    const list = options.list.value;
    if (!list) return [];
    const base = list.getBoundingClientRect();
    return options.flipTargets().map((row) => {
      const box = row.getBoundingClientRect();
      return { x: box.left - base.left, y: box.top - base.top, width: box.width, height: box.height };
    });
  }

  function move(event: PointerEvent): void {
    if (!drag || event.pointerId !== drag.pointerId) return;
    if (!drag.active) {
      if (Math.hypot(event.clientX - drag.startX, event.clientY - drag.startY) < DRAG_THRESHOLD_PX) return;
      drag.active = true;
      const held = options.rows.value[drag.index];
      draggingId.value = held?.id ?? null;
      drag.element = held ? options.rowElement(held.id) : null;
      // The held row is positioned by the pointer, so it must not ease towards anything of its own.
      if (drag.element) drag.element.style.transition = 'none';
      dropSlot.value = drag.slots[drag.index] ?? null;
      document.body.classList.add('reordering');
      // The press that crossed the threshold is already a movement: the row follows it now, so the
      // first pixels of travel are not spent before the lift shows.
      followPointer(event.clientY);
    }

    const target = slotUnderPointer(event.clientY);
    if (target === null || target === drag.index) {
      followPointer(event.clientY);
      return;
    }

    const before = captureLayout(options.flipTargets());
    // The held row's place is the pointer's to decide, so it is left out of the slide rather than
    // animated into a slot it is not visually in.
    const carried = drag.element;
    options.rows.value = options.reorder(options.rows.value, drag.index, target);
    drag.index = target;
    dropSlot.value = drag.slots[target] ?? null;
    const { clientY } = event;
    // The held row's offset is measured from its slot, which the reorder is about to change, so it
    // is re-applied with the same update rather than a frame earlier — which would show it in the
    // slot it is leaving.
    void nextTick(() => {
      playFlip(before, options.flipTargets(), { skip: carried });
      followPointer(clientY);
    });
  }

  /**
   * Put the held row back under the pointer.
   *
   * The offset is the pointer's own travel, less two movements the row has already been given:
   * however far the slot it now occupies is from the one it was picked up in, and however far the
   * list has scrolled under it.
   */
  function followPointer(y: number): void {
    if (!drag?.element) return;
    const origin = drag.slots[drag.startIndex];
    const here = drag.slots[drag.index];
    if (!origin || !here) return;
    const base = options.list.value?.getBoundingClientRect();
    const drift = (base?.top ?? drag.baseY) - drag.baseY;
    drag.element.style.transform = `translateY(${y - drag.startY - (here.y - origin.y) - drift}px)`;
  }

  /** The slot whose centre is nearest the pointer. */
  function slotUnderPointer(y: number): number | null {
    const list = options.list.value;
    if (!drag || !list) return null;
    const base = list.getBoundingClientRect();
    let nearest: number | null = null;
    let nearestDistance = Number.POSITIVE_INFINITY;
    drag.slots.forEach((slot, index) => {
      const distance = Math.abs(y - (base.top + slot.y + slot.height / 2));
      if (distance < nearestDistance) {
        nearestDistance = distance;
        nearest = index;
      }
    });
    return nearest;
  }

  function end(event: PointerEvent): void {
    if (!drag || event.pointerId !== drag.pointerId) return;
    const { active, original, index, element } = drag;
    const heldId = draggingId.value;
    drag = null;
    dropSlot.value = null;
    draggingId.value = null;
    stopListeners();
    if (!active) return;
    dropIntoPlace(element, heldId);
    // The list already holds the dropped order, and it keeps it: the drop is the new order, so
    // putting the old one back while the write is in flight would show the previous arrangement for
    // the length of the request and then snap to the new one. `commit` writes it, and calls
    // `revert(original)` only if the write is refused.
    if (options.rows.value[index]?.id === original[index]?.id) return;
    options.commit(options.rows.value);
  }

  function cancel(): void {
    if (!drag) return;
    const { element, original } = drag;
    drag = null;
    dropSlot.value = null;
    draggingId.value = null;
    stopListeners();
    // Put the row back where it started rather than leaving the list in the drag's order.
    options.rows.value = original;
    if (element) {
      settle(element);
      element.style.transition = '';
      element.style.transform = '';
    }
    document.body.classList.remove('reordering');
  }

  /**
   * Let the held row settle into the place it was let go over. The pointer carried it by `transform`,
   * so that is what it travels home on. It stays raised for the whole of that travel: it is still
   * crossing the rows it was dragged over, and dropping it into the stack the instant the pointer
   * lifts would show it passing under them on the way home.
   */
  function dropIntoPlace(element: HTMLElement | null, heldId: string | null): void {
    document.body.classList.remove('reordering');
    if (!element) return;
    settle(element);
    if (prefersReducedMotion()) {
      element.style.transition = '';
      element.style.transform = '';
      return;
    }
    settlingId.value = heldId;
    element.style.transition = 'transform var(--md-sys-motion-duration-medium2) var(--md-sys-motion-easing-emphasized)';
    element.style.transform = '';
    settleTimer = window.setTimeout(() => {
      settleTimer = null;
      settlingId.value = null;
      element.style.transition = '';
    }, milliseconds(getComputedStyle(document.documentElement).getPropertyValue('--md-sys-motion-duration-medium2')) || 300);
  }

  function clearSettleTimer(): void {
    if (settleTimer === null) return;
    window.clearTimeout(settleTimer);
    settleTimer = null;
    settlingId.value = null;
  }

  function stopListeners(): void {
    window.removeEventListener('pointermove', move);
    window.removeEventListener('pointerup', end);
    window.removeEventListener('pointercancel', cancel);
  }

  onBeforeUnmount(() => {
    stopListeners();
    clearSettleTimer();
    document.body.classList.remove('reordering');
  });

  /** Take a dropped order back off the screen, sliding the rows into the previous arrangement. */
  function revert(previous: Row[]): void {
    options.revert(previous);
  }

  return { start, revert, draggingId, dropSlot, settlingId };
}
