import { describe, expect, it, vi } from 'vitest';
import { ref, watch, type Ref } from 'vue';
import { useReorder } from '@/ui/useReorder';

/**
 * The drag reads the list's geometry, so the fixture lays the rows out as a browser would: one 40px
 * band per row, in the order the list currently holds them.
 */
function mount(ids: string[]) {
  document.body.innerHTML = '';
  const list = document.createElement('ul');
  const rows = ref(ids.map((id) => ({ id })));

  const render = () => {
    // Reused by key, as Vue does: the held row keeps its element (and the transform on it).
    for (const element of [...list.children] as HTMLElement[]) if (!element.dataset.flip) element.remove();
    for (const [index, row] of rows.value.entries()) {
      const key = `row-${row.id}`;
      let element = list.querySelector<HTMLElement>(`[data-flip="${key}"]`);
      if (!element) {
        element = document.createElement('li');
        element.dataset.flip = key;
        const handle = document.createElement('button');
        element.append(handle);
      }
      element.getBoundingClientRect = () => ({ top: index * 40, bottom: index * 40 + 40, height: 40, left: 0, width: 200 }) as DOMRect;
      // The list is in the order `rows` holds, so a moved row is moved rather than recreated.
      list.append(element);
    }
  };
  render();
  list.getBoundingClientRect = () => ({ top: 0, left: 0, width: 200, height: rows.value.length * 40 }) as DOMRect;
  document.body.append(list);
  // The page re-renders the list whenever the order changes; so does the fixture.
  watch(rows, render, { flush: 'sync' });

  const flipTargets = () => [...list.querySelectorAll<HTMLElement>('[data-flip]')];
  const committed: string[][] = [];
  const drag = useReorder({
    list: ref(list) as Ref<HTMLElement | null>,
    rows,
    flipTargets,
    rowElement: (id) => list.querySelector<HTMLElement>(`[data-flip="row-${id}"]`),
    settlePlaces: () => undefined,
    reorder: (current, from, to) => {
      const next = [...current];
      const [moved] = next.splice(from, 1);
      if (moved) next.splice(to, 0, moved);
      return next;
    },
    commit: (next) => {
      committed.push(next.map((row) => row.id));
      render();
    },
    revert: (previous) => {
      rows.value = previous;
      render();
    },
  });
  const handleOf = (id: string) => list.querySelector<HTMLElement>(`[data-flip="row-${id}"] button`)!;
  const press = (id: string) => drag.start(id, { currentTarget: handleOf(id), pointerId: 1, button: 0, clientX: 10, clientY: 20, preventDefault() {} } as unknown as PointerEvent);
  return { list, rows, drag, committed, press, flipTargets };
}

const moveTo = (y: number) => window.dispatchEvent(Object.assign(new Event('pointermove'), { pointerId: 1, clientX: 10, clientY: y }));
const release = (y: number) => window.dispatchEvent(Object.assign(new Event('pointerup'), { pointerId: 1, clientX: 10, clientY: y }));

describe('dragging a row', () => {
  it('lifts the row and outlines where it would land, once the pointer travels', () => {
    const { drag, press } = mount(['a', 'b', 'c']);
    press('a');
    // A press that has not travelled is not a drag: nothing is lifted.
    moveTo(22);
    expect(drag.draggingId.value).toBeNull();
    expect(drag.dropSlot.value).toBeNull();

    moveTo(60);
    expect(drag.draggingId.value).toBe('a');
    expect(drag.dropSlot.value).toMatchObject({ y: 40, height: 40 });
  });

  it('re-orders the list while the pointer is still down', () => {
    const { drag, rows, press, list } = mount(['a', 'b', 'c']);
    press('a');
    moveTo(100);
    expect(rows.value.map((row) => row.id)).toEqual(['b', 'c', 'a']);
    expect([...list.querySelectorAll<HTMLElement>('[data-flip]')].map((row) => row.dataset.flip)).toEqual(['row-b', 'row-c', 'row-a']);
    expect(drag.draggingId.value).toBe('a');
  });

  it('follows the pointer exactly, however far it travels', () => {
    const { press, list } = mount(['a', 'b', 'c']);
    press('a');
    moveTo(60);
    const held = list.querySelector<HTMLElement>('[data-flip="row-a"]')!;
    // Picked up at y=20 and now at y=60: the row is offset by the pointer's own travel.
    expect(held.style.transform).toBe('translateY(40px)');
  });

  it('commits the dropped order, and only then', () => {
    const { drag, committed, press } = mount(['a', 'b', 'c']);
    press('a');
    moveTo(100);
    expect(committed).toEqual([]);
    release(100);
    expect(committed).toEqual([['b', 'c', 'a']]);
    expect(drag.draggingId.value).toBeNull();
    expect(drag.dropSlot.value).toBeNull();
  });

  it('keeps the dropped order on screen while the write is in flight', () => {
    // The bug this pins: restoring the press's order before writing showed the old arrangement for
    // the length of the request, then snapped to the new one.
    const { rows, committed, press, list } = mount(['a', 'b', 'c']);
    press('a');
    moveTo(100);
    const atDrop = rows.value.map((row) => row.id);
    release(100);
    // `commit` is where a caller would start writing; the list must already show the drop.
    expect(atDrop).toEqual(['b', 'c', 'a']);
    expect(rows.value.map((row) => row.id)).toEqual(['b', 'c', 'a']);
    expect([...list.querySelectorAll<HTMLElement>('[data-flip]')].map((row) => row.dataset.flip)).toEqual(['row-b', 'row-c', 'row-a']);
    expect(committed).toEqual([['b', 'c', 'a']]);
  });

  it('takes the order back only when the write is refused', () => {
    const { drag, rows, press } = mount(['a', 'b', 'c']);
    press('a');
    moveTo(100);
    release(100);
    expect(rows.value.map((row) => row.id)).toEqual(['b', 'c', 'a']);
    drag.revert([{ id: 'a' }, { id: 'b' }, { id: 'c' }]);
    expect(rows.value.map((row) => row.id)).toEqual(['a', 'b', 'c']);
  });

  it('writes nothing when the row came back where it started', () => {
    const { committed, press } = mount(['a', 'b']);
    press('a');
    moveTo(60);
    moveTo(20);
    release(20);
    expect(committed).toEqual([]);
  });

  it('writes nothing for a press that never moved', () => {
    const { committed, press } = mount(['a', 'b']);
    press('a');
    release(20);
    expect(committed).toEqual([]);
  });

  it('puts the list back when the gesture is cancelled', () => {
    const { rows, drag, press } = mount(['a', 'b']);
    press('a');
    moveTo(60);
    expect(rows.value.map((row) => row.id)).toEqual(['b', 'a']);
    window.dispatchEvent(Object.assign(new Event('pointercancel'), { pointerId: 1 }));
    expect(rows.value.map((row) => row.id)).toEqual(['a', 'b']);
    expect(drag.draggingId.value).toBeNull();
  });

  it('ignores a second pointer while one drag is running', () => {
    const { rows, press } = mount(['a', 'b', 'c']);
    press('a');
    moveTo(100);
    press('c');
    moveTo(140);
    // Still the first drag, which has already moved `a` to the end.
    expect(rows.value.map((row) => row.id)).toEqual(['b', 'c', 'a']);
  });
});

describe('the flip helper', () => {
  it('skips the row the pointer carries', async () => {
    const { flipTargets } = mount(['a', 'b']);
    const { playFlip, captureLayout } = await import('@/ui/flip');
    const animate = vi.fn(() => ({ addEventListener: vi.fn(), cancel: vi.fn() }) as unknown as Animation);
    for (const element of flipTargets()) element.animate = animate as unknown as Element['animate'];
    const capture = captureLayout(flipTargets());
    // A change of place the rows would travel from.
    for (const [index, element] of flipTargets().entries()) {
      element.getBoundingClientRect = () => ({ top: (index === 0 ? 40 : 0), left: 0, width: 200, height: 40 }) as DOMRect;
    }
    playFlip(capture, flipTargets(), { skip: flipTargets()[0] });
    expect(animate).toHaveBeenCalledTimes(1);
  });
});
