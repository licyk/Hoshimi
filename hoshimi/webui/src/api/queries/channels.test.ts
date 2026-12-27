import { flushPromises, mount } from '@vue/test-utils';
import { QueryClient, VueQueryPlugin } from '@tanstack/vue-query';
import { createPinia } from 'pinia';
import { beforeEach, describe, expect, it, vi } from 'vitest';
import { defineComponent, h, type Ref } from 'vue';

const apiMock = vi.hoisted(() => ({ GET: vi.fn(), POST: vi.fn() }));
vi.mock('@/api/client', () => ({
  api: apiMock,
  unwrap: (p: Promise<{ data?: unknown }>) => p.then((r) => r.data),
}));

import { useEnsureBalances } from '@/api/queries/channels';

function body(balancesAt: number, stale: boolean) {
  return {
    rows: [],
    checkin: { last_date: '', last_result: '', last_at: 0, auto_checkin: true },
    balances_at: balancesAt,
    balances_stale: stale,
    passive: [],
    cooled: [],
  };
}

function mountEnsure() {
  const qc = new QueryClient({ defaultOptions: { queries: { retry: false, refetchInterval: false }, mutations: { retry: false } } });
  let balances!: ReturnType<typeof useEnsureBalances>;
  const view = defineComponent({
    setup() {
      balances = useEnsureBalances();
      return () => h('div');
    },
  });
  const wrapper = mount(view, { global: { plugins: [createPinia(), [VueQueryPlugin, { queryClient: qc }]] } });
  return { balances: () => balances, wrapper, qc };
}

describe('useEnsureBalances', () => {
  beforeEach(() => {
    apiMock.GET.mockReset();
    apiMock.POST.mockReset();
  });

  it('asks the stations when only a stale snapshot exists, rather than re-reading the cache', async () => {
    let freshRead = false;
    apiMock.GET.mockImplementation(async () => ({ data: freshRead ? body(Date.now() / 1000, false) : body(Date.now() / 1000 - 600, true) }));
    apiMock.POST.mockImplementation(async () => {
      freshRead = true;
      return { data: { rows: [], at: Date.now() / 1000 } };
    });

    const { wrapper, qc } = mountEnsure();
    await flushPromises();
    await new Promise((r) => setTimeout(r, 20));
    await flushPromises();
    expect(apiMock.POST).toHaveBeenCalledTimes(1);
    expect(apiMock.POST.mock.calls[0][0]).toBe('/api/v1/credits/refresh');
    wrapper.unmount();
    qc.clear();
  });

  it('does not ask the stations again for a fresh snapshot', async () => {
    apiMock.GET.mockImplementation(async () => ({ data: body(Date.now() / 1000, false) }));
    const { wrapper, qc } = mountEnsure();
    await flushPromises();
    await new Promise((r) => setTimeout(r, 20));
    await flushPromises();
    expect(apiMock.POST).not.toHaveBeenCalled();
    expect(apiMock.GET).toHaveBeenCalledTimes(1);
    wrapper.unmount();
    qc.clear();
  });

  it('throttles its own refreshes to at most one a minute', async () => {
    apiMock.GET.mockImplementation(async () => ({ data: body(Date.now() / 1000 - 600, true) }));
    apiMock.POST.mockImplementation(async () => ({ data: { rows: [], at: Date.now() / 1000 } }));
    const qc = new QueryClient({ defaultOptions: { queries: { retry: false }, mutations: { retry: false } } });
    let data!: Ref<unknown>;
    const view = defineComponent({
      setup() {
        data = useEnsureBalances().data as Ref<unknown>;
        return () => h('div');
      },
    });
    const wrapper = mount(view, { global: { plugins: [createPinia(), [VueQueryPlugin, { queryClient: qc }]] } });
    await flushPromises();
    await new Promise((r) => setTimeout(r, 20));
    // Invalidate twice more: still inside the 60s minimum gap, so only one POST was sent.
    await qc.invalidateQueries({ queryKey: ['credits', 'balances'] });
    await flushPromises();
    expect(apiMock.POST).toHaveBeenCalledTimes(1);
    expect(data.value).toBeDefined();
    wrapper.unmount();
    qc.clear();
  });
});
