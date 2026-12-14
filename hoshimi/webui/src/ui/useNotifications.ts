import { computed, reactive } from 'vue';

/**
 * What the gateway has told the operator, kept rather than flashed.
 *
 * A snackbar is a moment: it is shown once and gone in four seconds. That is
 * right for "saved", and wrong for anything the operator has to act on — a
 * provider whose catalogue failed, a send that was refused, an allowance that
 * could not be read. Those used to be either a bar across the top of the page
 * (which took space away from the page and could not be dismissed) or a
 * snackbar that vanished before it could be read.
 *
 * This is the other half: every message the app raises is also recorded here,
 * newest first, and stays until it is dismissed, so the top-right button can
 * show the whole history. A transient message does not have to be *read* when
 * it appears — it is still there afterwards.
 */

export type NoticeTone = 'info' | 'warning' | 'error';

export interface Notice {
  id: number;
  tone: NoticeTone;
  text: string;
  /** The whole message when ``text`` is a summary of it: a stack, a response body, a list of fields. */
  detail?: string;
  /** Structured context for the detail view — the request that failed, the fields that were wrong. */
  context?: Record<string, string | number | boolean | null>;
  /** Where it happened, as a label for the detail view ("POST /api/v1/stats"). */
  where?: string;
  /** When it was raised, so the panel can say how long ago. */
  at: number;
  /** What raised it ("catalog", "playground"), for grouping and for a filter later. */
  source: string;
  /** The same message seen again refreshes its time instead of stacking. */
  key?: string;
  /** A way to act on it: retrying a failed catalogue, opening the page it is about. */
  actionLabel?: string;
  action?: () => void;
  /** Whether the panel has been opened since this arrived. */
  seen: boolean;
}

const MAX = 100;
const state = reactive<{ items: Notice[] }>({ items: [] });
let nextId = 1;

export function useNotifications() {
  const items = computed(() => state.items);
  const count = computed(() => state.items.length);
  /** Errors and warnings are worth a mark on the button; plain news is not. */
  const unseen = computed(() => state.items.filter((n) => !n.seen).length);
  const tone = computed<NoticeTone>(() => (state.items.some((n) => !n.seen && n.tone === 'error') ? 'error' : state.items.some((n) => !n.seen) ? 'warning' : 'info'));

  function push(text: string, options: { tone?: NoticeTone; source?: string; key?: string; actionLabel?: string; action?: () => void; detail?: string; context?: Record<string, string | number | boolean | null>; where?: string } = {}): number {
    const tone = options.tone ?? 'info';
    if (options.key) {
      // The same failure reported again is not a second failure: refresh it in
      // place, so a page that re-renders every second cannot flood the list.
      const existing = state.items.find((n) => n.key === options.key);
      if (existing) {
        existing.text = text;
        existing.at = Date.now();
        existing.seen = false;
        existing.tone = tone;
        existing.detail = options.detail ?? existing.detail;
        existing.context = options.context ?? existing.context;
        existing.where = options.where ?? existing.where;
        return existing.id;
      }
    }
    const notice: Notice = { id: nextId++, tone, text, at: Date.now(), source: options.source ?? '', key: options.key, actionLabel: options.actionLabel, action: options.action, detail: options.detail, context: options.context, where: options.where, seen: false };
    state.items.unshift(notice);
    if (state.items.length > MAX) state.items.length = MAX;
    return notice.id;
  }

  function dismiss(id: number): void {
    const i = state.items.findIndex((n) => n.id === id);
    if (i >= 0) state.items.splice(i, 1);
  }

  function clear(): void {
    state.items.splice(0, state.items.length);
  }

  /** Withdraw a notice whose cause has gone away (a provider whose catalogue recovered). */
  function resolve(key: string): void {
    const i = state.items.findIndex((n) => n.key === key);
    if (i >= 0) state.items.splice(i, 1);
  }

  /** Opening the panel is what "seen" means; the mark is not a second inbox. */
  function markSeen(): void {
    for (const notice of state.items) notice.seen = true;
  }

  return { state, items, count, unseen, tone, push, dismiss, resolve, clear, markSeen };
}
