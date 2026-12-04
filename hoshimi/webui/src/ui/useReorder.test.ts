import { describe, expect, it } from 'vitest';
import { ref } from 'vue';
import { useReorder } from '@/ui/useReorder';

/**
 * The drag is driven by row geometry, so the fixture lays the rows out as the browser would: one
 * 40px band per row, in document order.
 */
function list(ids: string[]): HTMLElement {
  document.body.innerHTML = '';
  const root = document.createElement('ul');
  for (const [index, id] of ids.entries()) {
    const row = document.createElement('li');
    row.dataset.reorderItem = id;
    row.getBoundingClientRect = () => ({ top: index * 40, bottom: index * 40 + 40, height: 40 }) as DOMRect;
    const handle = document.createElement('button');
    row.append(handle);
    root.append(row);
  }
  document.body.append(root);
  return root;
}

const at = (y: number) => ({ clientY: y, pointerId: 1 }) as PointerEvent;

describe('dragging a row', () => {
  it('reports the new order once the drag ends', () => {
    const root = list(['a', 'b', 'c']);
    const items = ref([{ id: 'a' }, { id: 'b' }, { id: 'c' }]);
    const drag = useReorder(items);
    const handle = root.querySelector<HTMLElement>('[data-reorder-item="a"] button')!;

    drag.start('a', { currentTarget: handle, pointerId: 1 } as unknown as PointerEvent);
    drag.move(at(100)); // over the third row
    expect(drag.order.value).toEqual(['b', 'c', 'a']);
    expect(drag.end()).toEqual(['b', 'c', 'a']);
    expect(drag.dragging.value).toBeNull();
  });

  it('re-orders the rendered list while the pointer is still down', () => {
    // The point of the gesture: the row moves under the pointer, not after release.
    const root = list(['a', 'b', 'c']);
    const items = ref([{ id: 'a' }, { id: 'b' }, { id: 'c' }]);
    const drag = useReorder(items);
    const handle = root.querySelector<HTMLElement>('[data-reorder-item="a"] button')!;

    expect(drag.ordered.value.map((item) => item.id)).toEqual(['a', 'b', 'c']);
    drag.start('a', { currentTarget: handle, pointerId: 1 } as unknown as PointerEvent);
    drag.move(at(100));

    expect(drag.ordered.value.map((item) => item.id)).toEqual(['b', 'c', 'a']);
    // Still down: nothing has been committed yet.
    expect(drag.dragging.value).toBe('a');
    drag.end();
  });

  it('gives the caller list straight back once the drag ends', () => {
    const root = list(['a', 'b']);
    const items = ref([{ id: 'a' }, { id: 'b' }]);
    const drag = useReorder(items);
    const handle = root.querySelector<HTMLElement>('[data-reorder-item="a"] button')!;

    drag.start('a', { currentTarget: handle, pointerId: 1 } as unknown as PointerEvent);
    drag.move(at(60));
    drag.cancel();

    expect(drag.ordered.value.map((item) => item.id)).toEqual(['a', 'b']);
    expect(drag.dragging.value).toBeNull();
  });

  it('reports nothing when the row came back where it started', () => {
    const root = list(['a', 'b']);
    const items = ref([{ id: 'a' }, { id: 'b' }]);
    const drag = useReorder(items);
    const handle = root.querySelector<HTMLElement>('[data-reorder-item="a"] button')!;

    drag.start('a', { currentTarget: handle, pointerId: 1 } as unknown as PointerEvent);
    drag.move(at(60));
    // The list re-renders in the live order, as Vue does, so the geometry follows the drag.
    list(drag.order.value);
    drag.move(at(20));

    expect(drag.end()).toBeNull();
  });

  it('writes nothing for a click that never left its row', () => {
    const root = list(['a', 'b']);
    const items = ref([{ id: 'a' }, { id: 'b' }]);
    const drag = useReorder(items);
    const handle = root.querySelector<HTMLElement>('[data-reorder-item="a"] button')!;

    drag.start('a', { currentTarget: handle, pointerId: 1 } as unknown as PointerEvent);

    expect(drag.end()).toBeNull();
  });
});
