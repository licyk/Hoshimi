import { reactive } from 'vue';
import { ApiError } from '@/api/client';
import { useNotifications } from '@/ui/useNotifications';

export interface SnackbarMessage {
  id: number;
  text: string;
  actionLabel?: string;
  action?: () => void;
  error?: boolean;
  timeout: number;
}

const state = reactive<{ queue: SnackbarMessage[] }>({ queue: [] });
let nextId = 1;

/** A queue of snackbars, one shown at a time. */
export function useSnackbar() {
  const notices = useNotifications();
  function show(text: string | Error, options: { actionLabel?: string; action?: () => void; error?: boolean; timeout?: number } = {}) {
    // An error carries more than its sentence — a status, a code, the server's
    // structured detail — and that is what the detail view shows in full. The
    // bar still gets the one line, which is all that fits in it.
    const message = text instanceof Error ? text.message : String(text);
    const detail = text instanceof ApiError ? describeApiError(text) : text instanceof Error && text.stack ? text.stack : undefined;
    const where = text instanceof ApiError ? `${text.status} ${text.code}` : undefined;
    state.queue.push({ id: nextId++, text: message, timeout: options.timeout ?? (options.actionLabel ? 6000 : 4000), ...options });
    // Every message is also kept, so it can still be read after the bar has
    // gone: a snackbar is a moment, and a failure is not.
    notices.push(message, { tone: options.error ? 'error' : 'info', source: 'toast', actionLabel: options.actionLabel, action: options.action, detail, where });
  }
  function dismiss(id: number) {
    const i = state.queue.findIndex((m) => m.id === id);
    if (i >= 0) state.queue.splice(i, 1);
  }
  return { state, show, error: (text: string | Error) => show(text, { error: true, timeout: 7000 }), dismiss };
}

/** An API failure in full: the server's message, its status, and every field it named. */
export function describeApiError(error: ApiError): string {
  const lines = [error.message];
  lines.push('', `HTTP ${error.status} · ${error.code}`);
  const entries = Object.entries(error.detail ?? {});
  if (entries.length) {
    lines.push('', 'Detail:');
    for (const [key, value] of entries) lines.push(`  ${key}: ${typeof value === 'string' ? value : JSON.stringify(value)}`);
  }
  return lines.join('\n');
}
