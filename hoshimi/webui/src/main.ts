import { QueryClient, VueQueryPlugin } from '@tanstack/vue-query';
import { createPinia } from 'pinia';
import { createApp } from 'vue';
import App from '@/App.vue';
import { ApiError } from '@/api/client';
import { useNotifications } from '@/ui/useNotifications';
import { router } from '@/router';
import '@/theme/tokens.css';
import { applyScrollbars } from '@/theme/scrollbars';

const queryClient = new QueryClient({
  defaultOptions: {
    queries: {
      refetchOnWindowFocus: false,
      // While a start is preparing the history store, a request that needs it is
      // told to wait rather than that it failed: retrying is exactly right, and
      // the page should not flash a red error for a gateway that is working.
      // Everything else that is a client error (bad input, not found, needs a
      // token) is still not worth retrying.
      retry: (count, error) => {
        if (error instanceof ApiError && error.code === 'history_not_ready') return count < 300;
        return !(error instanceof ApiError && error.status >= 400 && error.status < 500) && count < 2;
      },
      retryDelay: (count, error) => (error instanceof ApiError && error.code === 'history_not_ready' ? Math.min(1_000, 200 * 2 ** count) : 400 * 2 ** count),
    },
  },
});

/**
 * A failure nobody caught still reaches the operator, in the one place that
 * keeps it. The console is not a place most people look, and a crash that only
 * shows up there looks like "nothing happened".
 *
 * Recorded, not swallowed: the console keeps its line, and the page behaves as
 * it did — this only adds the notification, it does not replace any handling.
 */
function recordUnhandled(kind: 'error' | 'rejection', event: ErrorEvent | PromiseRejectionEvent) {
  const reason = event instanceof ErrorEvent ? event.error : event.reason;
  const error = reason instanceof Error ? reason : new Error(String(reason ?? 'Unknown error'));
  useNotifications().push(error.message || kind, {
    tone: 'error',
    source: 'runtime',
    // De-duplicated by message: the same fault firing every frame is one notice.
    key: `runtime:${error.message}`,
    detail: error.stack ?? error.message,
    where: kind === 'rejection' ? 'unhandled rejection' : 'uncaught',
  });
}
window.addEventListener('error', (event) => recordUnhandled('error', event));
window.addEventListener('unhandledrejection', (event) => recordUnhandled('rejection', event));

applyScrollbars();
createApp(App).use(createPinia()).use(router).use(VueQueryPlugin, { queryClient }).mount('#app');
