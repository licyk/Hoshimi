import { computed, ref, type Ref } from 'vue';

/**
 * Dragging one row of a list over its neighbours, as a live order.
 *
 * The gesture is pointer-based rather than HTML5 drag-and-drop, because a touch screen has no
 * drag events and the same handler has to work with a finger. The order only lives here while the
 * drag is in progress; whoever owns the list decides when to commit it (see ``ChannelDetail``,
 * which saves the order to the server).
 *
 * The list re-renders in the live order as the pointer crosses each row, so a drag is visible
 * while it happens rather than only once the pointer is released. ``ordered`` is what a caller
 * renders; ``order`` is the ids alone.
 *
 * A drag that never left its row, or that ended where it began, is not a change: the caller gets
 * ``null`` from ``end`` and nothing is written.
 */
export function useReorder<T extends { id: string }>(items: Ref<T[]>) {
  /** The order as it stands, ids only — what the caller commits. */
  const order = ref<string[]>([]);
  const dragging = ref<string | null>(null);
  let pointerId: number | null = null;
  let element: HTMLElement | null = null;

  /**
   * The items in the live order: the caller's list while nothing is dragged, and the dragged
   * arrangement while one is. An item the live order does not know (added mid-drag) keeps its
   * place at the end rather than disappearing.
   */
  const ordered = computed<T[]>(() => {
    if (!order.value.length) return items.value;
    const byId = new Map(items.value.map((item) => [item.id, item]));
    const live = order.value.flatMap((id) => (byId.has(id) ? [byId.get(id) as T] : []));
    return [...live, ...items.value.filter((item) => !order.value.includes(item.id))];
  });

  /** Begin a drag from one row's handle. */
  function start(id: string, event: PointerEvent): void {
    const handle = event.currentTarget as HTMLElement | null;
    element = handle?.closest<HTMLElement>('[data-reorder-item]') ?? null;
    if (!element) return;
    order.value = items.value.map((item) => item.id);
    dragging.value = id;
    pointerId = event.pointerId;
    // The text under a dragged row must not turn into a selection as the pointer moves.
    document.body.classList.add('reordering');
    // Captured on the handle so a fast drag that leaves the list still reports where it is.
    handle?.setPointerCapture?.(event.pointerId);
    document.addEventListener('pointermove', move);
    document.addEventListener('pointerup', end);
    document.addEventListener('pointercancel', cancel);
  }

  /**
   * Move the dragged row to whichever row the pointer is over.
   *
   * Rows are compared by their midpoints rather than by hit-testing, so a pointer in the gap
   * between two rows still lands on the nearer one instead of doing nothing.
   */
  function move(event: PointerEvent): void {
    if (dragging.value === null || (pointerId !== null && event.pointerId !== pointerId)) return;
    const rows = [...document.querySelectorAll<HTMLElement>('[data-reorder-item]')];
    const target = rows.find((row) => {
      const box = row.getBoundingClientRect();
      return event.clientY >= box.top && event.clientY <= box.bottom;
    });
    const targetId = target?.dataset.reorderItem;
    if (!targetId || targetId === dragging.value) return;
    const next = [...order.value];
    const from = next.indexOf(dragging.value);
    const to = next.indexOf(targetId);
    if (from < 0 || to < 0) return;
    next.splice(to, 0, ...next.splice(from, 1));
    order.value = next;
  }

  /** Finish the drag; the new order when it actually moved, else null. */
  function end(): string[] | null {
    // Read the result before cleanup clears it: a drag that ended where it began is not a change.
    const next = [...order.value];
    const moved = next.length > 0 && next.join() !== items.value.map((item) => item.id).join();
    cleanup();
    return moved ? next : null;
  }

  function cancel(): void {
    cleanup();
  }

  function cleanup(): void {
    document.removeEventListener('pointermove', move);
    document.removeEventListener('pointerup', end);
    document.removeEventListener('pointercancel', cancel);
    document.body.classList.remove('reordering');
    dragging.value = null;
    pointerId = null;
    element = null;
    order.value = [];
  }

  return { start, move, end, cancel, dragging, order, ordered };
}
