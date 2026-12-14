import { QueryClient, VueQueryPlugin } from '@tanstack/vue-query';
import { createPinia } from 'pinia';
import { createApp } from 'vue';
import App from '@/App.vue';
import { ApiError } from '@/api/client';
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

applyScrollbars();
createApp(App).use(createPinia()).use(router).use(VueQueryPlugin, { queryClient }).mount('#app');
