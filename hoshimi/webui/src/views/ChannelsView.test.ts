import { flushPromises, mount } from '@vue/test-utils';
import { createPinia } from 'pinia';
import { beforeEach, describe, expect, it, vi } from 'vitest';
import { ref } from 'vue';
import ChannelsView from '@/views/ChannelsView.vue';

const zero = { input: 0, output: 0, reasoning: 0, cache_read: 0, cache_write: 0, calls: 0, failed: 0, no_usage: 0 };
const channel = (id: string, status: string, accounts = 1) => ({
  id, display_name: id, status, enabled: status !== 'disabled', keyless: false, configured: true, requires_authorization: false, loginable: false, addable: true,
  forms: [], models: 0, options: [], network: { mode: 'inherit', proxy_configured: false, system_proxy: false }, client_profile: null, diagnostics: [], quota: null,
  accounts: Array.from({ length: accounts }, (_, i) => ({ id: `${id}-${i}`, needs_login: false, refreshable: false, expires_at: null, failures: 0, last_error: null, last_ok: null, cooled_reason: '', cooled_seconds: 0, cooled_models: [], usage_today: zero, last_used_at: null })),
  usage_today: zero,
});
const report = ref({ channels: [channel('zeta', 'ok'), channel('alpha', 'attention'), channel('beta', 'disabled')], checkin: { last_date: '', last_result: '', last_at: 0, auto_checkin: true }, auto_refresh: true, auto_checkin: true });
const replace = vi.fn();

vi.mock('vue-router', () => ({ useRouter: () => ({ replace, push: vi.fn() }), RouterLink: { props: ['to'], template: '<slot :href="to" :navigate="() => {}" />' } }));
vi.mock('@/api/queries/channels', () => ({
  useChannels: () => ({ data: report, isPending: { value: false } }),
  useBalances: () => ({ data: { value: undefined } }),
  useEnsureBalances: () => ({ data: { value: undefined } }),
  useClaimCredits: () => ({ mutate: vi.fn(), isPending: { value: false } }),
  useRefreshNow: () => ({ mutate: vi.fn(), isPending: { value: false } }),
  useRefreshBalances: () => ({ mutate: vi.fn(), isPending: { value: false } }),
  useBalancesAge: () => ref(Date.now()),
}));
vi.mock('@/components/ChannelDetail.vue', () => ({ default: { props: ['channel'], template: '<section class="detail">{{ channel.id }}</section>' } }));
vi.mock('@/ui', () => {
  const slot = { template: '<div><slot /></div>' };
  return {
    icons: {}, AppButton: slot, IconButton: slot, Badge: { props: ['value'], template: '<span class="badge">{{ value }}</span>' }, Meter: slot, Skeleton: slot, SearchField: slot,
    Toolbar: { template: '<div><slot /><slot name="end" /></div>' },
    EmptyState: { props: ['title'], template: '<p class="empty">{{ title }}</p>' },
    SegmentedControl: {
      props: ['options', 'modelValue'],
      emits: ['update:modelValue'],
      template: '<div><button v-for="o in options" :key="o.value" class="filter" :aria-checked="o.value === modelValue" @click="$emit(\'update:modelValue\', o.value)">{{ o.label }} {{ o.count }}</button></div>',
    },
    AxisPanes: slot,
    ListDetail: { props: ['detail'], template: '<div><slot name="list" /><slot v-if="detail" name="detail" :wide="true" /><slot v-else name="placeholder" /></div>' },
    TRANSITIONS: { list: 'list' }, keepLeavingInPlace: {}, staggerStyle: () => ({}),
    useSnackbar: () => ({ show: vi.fn(), error: vi.fn() }),
  };
});

const names = (w: ReturnType<typeof mount>) => w.findAll('.row .name').map((n) => n.text());
const filter = (w: ReturnType<typeof mount>, label: string) => w.findAll('.filter').find((c) => c.text().startsWith(label))!;

describe('the channels list', () => {
  beforeEach(() => {
    vi.clearAllMocks();
    report.value.channels = [channel('zeta', 'ok'), channel('alpha', 'attention'), channel('beta', 'disabled')];
  });

  it('keeps rows where they were when saving moves a channel in the server order', async () => {
    const w = mount(ChannelsView, { global: { plugins: [createPinia()] } });
    const original = names(w);
    expect(original).toEqual(['zeta', 'alpha', 'beta']);
    // Switching beta on lists it first on the server; its row must not jump.
    report.value.channels = [channel('beta', 'ok'), channel('zeta', 'ok'), channel('alpha', 'attention')];
    await flushPromises();
    expect(names(w)).toEqual(original);
    report.value.channels = [...report.value.channels, channel('new', 'empty', 0)];
    await flushPromises();
    expect(names(w)).toEqual([...original, 'new']);
  });

  it('starts from every channel, "All" first, and filters by what needs doing, with a count on each filter', async () => {
    const w = mount(ChannelsView, { global: { plugins: [createPinia()] } });
    expect(w.findAll('.filter').map((f) => f.text())).toEqual(['All 3', 'In use 2', 'Needs attention 1', 'Not set up 0', 'Off 1']);
    expect(filter(w, 'All').attributes('aria-checked')).toBe('true');
    expect(names(w)).toEqual(['zeta', 'alpha', 'beta']);
    await filter(w, 'In use').trigger('click');
    expect(names(w)).toEqual(['zeta', 'alpha']);
    await filter(w, 'Needs attention').trigger('click');
    expect(names(w)).toEqual(['alpha']);
    await filter(w, 'Off').trigger('click');
    expect(names(w)).toEqual(['beta']);
  });

  it('goes back to every channel when the chosen one is hidden by the filter', async () => {
    const w = mount(ChannelsView, { global: { plugins: [createPinia()] } });
    await filter(w, 'In use').trigger('click');
    expect(names(w)).toEqual(['zeta', 'alpha']);
    await w.setProps({ id: 'beta' });
    expect(filter(w, 'All').attributes('aria-checked')).toBe('true');
    expect(names(w)).toEqual(['zeta', 'alpha', 'beta']);
  });

  it('opens the chosen channel, and leaves for the list when it goes away', async () => {
    const w = mount(ChannelsView, { props: { id: 'alpha' }, global: { plugins: [createPinia()] } });
    expect(w.find('.detail').text()).toBe('alpha');
    expect(w.find('.row.selected .name').text()).toBe('alpha');
    report.value.channels = [channel('zeta', 'ok')];
    await flushPromises();
    expect(replace).toHaveBeenCalledWith('/channels');
  });
});
