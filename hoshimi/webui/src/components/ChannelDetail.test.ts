import { mount } from '@vue/test-utils';
import { beforeEach, describe, expect, it, vi } from 'vitest';
import ChannelDetail from '@/components/ChannelDetail.vue';

/**
 * The lane's two ways in are both first-class buttons.
 *
 * A station that signs in *and* accepts an API key (``openai`` with a Zhipu or
 * MiniMax key, ``minimax`` itself) used to show only "Log in"; the key form was
 * a second-level menu item, which reads as "this lane cannot do that".
 */
const channel = (over: Record<string, unknown> = {}) => ({
  id: 'openai',
  display_name: 'OpenAI',
  status: 'ok' as const,
  enabled: true,
  keyless: false,
  configured: true,
  requires_authorization: false,
  loginable: true,
  addable: true,
  credential_kind: 'both' as const,
  forms: [],
  models: 0,
  options: [],
  network: { mode: 'inherit', proxy_configured: false, system_proxy: false },
  client_profile: null,
  diagnostics: [],
  quota: null,
  accounts: [],
  recent_checkins: [],
  last_checkin: null,
  auto_checkin: false,
  usage_today: { input: 0, output: 0, reasoning: 0, cache_read: 0, cache_write: 0, calls: 0, failed: 0, no_usage: 0 },
  ...over,
});

const toggleAccount = vi.fn();

vi.mock('vue-router', () => ({ useRouter: () => ({ push: vi.fn(), replace: vi.fn() }) }));
vi.mock('@/api/queries/app', () => ({ useUpdateSettings: () => ({ mutate: vi.fn(), isPending: { value: false } }) }));
vi.mock('@/api/queries/channels', () => {
  const idle = () => ({ mutate: vi.fn(), isPending: { value: false }, data: { value: undefined } });
  return {
    useClaimCredits: idle,
    useDeleteAccount: idle,
    useRefreshBalances: idle,
    useRefreshNow: idle,
    useReorderAccounts: idle,
    useSetAccountEnabled: () => ({ mutate: toggleAccount, isPending: { value: false } }),
    useBalancesAge: () => ({ value: Date.now() }),
  };
});
vi.mock('@/i18n', () => ({ useI18n: () => ({ t: (key: string) => key, locale: { value: 'en' } }) }));
vi.mock('@/ui/flip', () => ({
  captureLayout: () => ({}),
  liftLeaving: vi.fn(),
  playFlip: vi.fn(),
  settle: vi.fn(),
}));
vi.mock('@/components/AddAccountDialog.vue', () => ({ default: { template: '<div class="add-dialog" />' } }));
vi.mock('@/components/EditAccountDialog.vue', () => ({ default: { template: '<div />' } }));
vi.mock('@/components/CatalogFailure.vue', () => ({ default: { template: '<div />' } }));
vi.mock('@/components/LoginDialog.vue', () => ({ default: { template: '<div />' } }));
vi.mock('@/components/NetworkSettings.vue', () => ({ default: { template: '<div />' } }));
vi.mock('@/components/RenameAccountDialog.vue', () => ({ default: { props: ['open', 'provider', 'account', 'name', 'id'], template: '<div class="rename-dialog" />' } }));
vi.mock('@/ui', async () => {
  // The real hook only holds refs until a gesture starts, so using it is
  // cheaper than mirroring its shape — and cannot drift from it. It must come
  // from the actual module, since this factory is hoisted above the imports.
  const { useReorder } = await vi.importActual<typeof import('@/ui/useReorder')>('@/ui/useReorder');
  const slot = { template: '<div><slot /></div>' };
  return {
    AppButton: { props: ['variant', 'icon'], template: '<button class="action" :data-variant="variant"><slot /></button>' },
    AppIcon: slot,
    // The menu's items are asserted as data, so the stub only has to not render them as buttons.
    AppMenu: { props: ['items'], template: '<div class="menu" :data-items="JSON.stringify(items.map((i) => i.id))" />' },
    Badge: { props: ['value', 'tone'], template: '<span class="badge">{{ value }}</span>' },
    Collapse: slot,
    ConfirmDialog: slot,
    DataList: slot,
    EmptyState: { props: ['text'], template: '<p class="empty">{{ text }}</p>' },
    ErrorNotice: slot,
    IconButton: slot,
    Meter: slot,
    PageSection: slot,
    ScrollArea: slot,
    SelectField: slot,
    Switch: {
      props: ['modelValue', 'label'],
      emits: ['update:modelValue'],
      template: '<button class="switch-stub" :aria-label="label" @click="$emit(\'update:modelValue\', !modelValue)">{{ label }}</button>',
    },
    TweenNumber: slot,
    TRANSITIONS: { list: 'list' },
    icons: {},
    keepLeavingInPlace: {},
    useReorder,
    useSnackbar: () => ({ show: vi.fn(), error: vi.fn() }),
  };
});

const actions = (w: ReturnType<typeof mount>) => w.findAll('.action').map((b) => b.text());

const baseAccount = (over: Record<string, unknown> = {}) => ({
  id: 'glm', name: '', enabled: true, needs_login: false, refreshable: true, expires_at: null, failures: 0, last_error: null, last_ok: null,
  cooled_reason: '', cooled_seconds: 0, cooled_models: [], usage_today: { input: 0, output: 0, reasoning: 0, cache_read: 0, cache_write: 0, calls: 0, failed: 0, no_usage: 0 },
  last_used_at: null, ...over,
});

describe('the per-account switch', () => {
  beforeEach(() => {
    toggleAccount.mockReset();
  });

  it('gives each account a switch that saves through the dedicated endpoint', async () => {
    const accounts = [baseAccount({ id: 'one', enabled: true }), baseAccount({ id: 'two', enabled: false })];
    const w = mount(ChannelDetail, { props: { channel: channel({ accounts }), balances: undefined } });
    const buttons = w.findAll('li.account').map((row) => row.find('button.switch-stub'));
    expect(w.findAll('li.account').length).toBe(2);
    expect(buttons.length).toBe(2);
    await buttons[0].trigger('click');
    expect(toggleAccount).toHaveBeenCalledWith(
      { provider: 'openai', account: 'one', enabled: false },
      expect.objectContaining({ onError: expect.any(Function) }),
    );
    await buttons[1].trigger('click');
    expect(toggleAccount).toHaveBeenLastCalledWith(
      { provider: 'openai', account: 'two', enabled: true },
      expect.objectContaining({ onError: expect.any(Function) }),
    );
  });

  it('shows a switched-off account as off, not as needing login or a renewal', () => {
    const accounts = [
      baseAccount({ id: 'on', enabled: true }),
      baseAccount({ id: 'off', enabled: false, needs_login: true, refreshable: true, expires_at: 1, failures: 3, last_error: 'boom', cooled_reason: 'rate_limited' }),
    ];
    const w = mount(ChannelDetail, { props: { channel: channel({ accounts }), balances: undefined } });
    const rows = w.findAll('li.account');
    expect(rows[0].text()).toContain('channels.accountStates.ok');
    expect(rows[1].text()).toContain('channels.accountStates.off');
    expect(rows[1].text()).not.toContain('channels.accountStates.login');
    expect(rows[1].find('.account-menu').attributes('data-items')).not.toContain('refresh');
    expect(w.text()).not.toContain('channels.needsLogin');
    expect(w.text()).not.toContain('boom');
  });
});

describe('how a channel offers its ways in', () => {
  beforeEach(() => vi.clearAllMocks());

  it('shows both ways in as buttons when the lane takes both kinds of credential', () => {
    const w = mount(ChannelDetail, { props: { channel: channel(), balances: undefined } });
    expect(actions(w)).toEqual(['channels.login', 'channels.addKeyButton']);
    // And the key form is not also a menu item, which is what it used to be.
    expect(w.find('.menu').attributes('data-items')).not.toContain('add');
  });

  it('offers the single way in a lane actually has', () => {
    expect(actions(mount(ChannelDetail, { props: { channel: channel({ addable: false, credential_kind: 'sign_in' }), balances: undefined } }))).toEqual(['channels.login']);
    expect(actions(mount(ChannelDetail, { props: { channel: channel({ loginable: false, credential_kind: 'key' }), balances: undefined } }))).toEqual(['channels.addKeyButton']);
  });

  it('makes the key the primary action when it is the only one, and secondary beside a sign-in', () => {
    const both = mount(ChannelDetail, { props: { channel: channel(), balances: undefined } });
    expect(both.findAll('.action').map((b) => b.attributes('data-variant'))).toEqual(['filled', 'tonal']);
    const keyOnly = mount(ChannelDetail, { props: { channel: channel({ loginable: false, credential_kind: 'key' }), balances: undefined } });
    expect(keyOnly.findAll('.action').map((b) => b.attributes('data-variant'))).toEqual(['filled']);
  });

  it('says both ways exist when there are no accounts yet', () => {
    const w = mount(ChannelDetail, { props: { channel: channel(), balances: undefined } });
    expect(w.find('.empty').text()).toBe('channels.signInOrKeyHint');
  });

  it('gives the allowance its own wrapping row instead of the tail of one cut-off line', () => {
    // Two windows, a plan and a source is more than fits one nowrap line on a
    // narrow page; it used to be ellipsised away, which reads as "no balance".
    const withAccount = channel({
      accounts: [{ id: 'glm', needs_login: false, refreshable: false, expires_at: null, failures: 0, last_error: null, last_ok: null, cooled_reason: '', cooled_seconds: 0, cooled_models: [], usage_today: { input: 0, output: 0, reasoning: 0, cache_read: 0, cache_write: 0, calls: 0, failed: 0, no_usage: 0 }, last_used_at: null }],
    });
    const balances = {
      rows: [{
        provider: 'openai', account: 'glm', available: null, unit: 'token', message: '',
        windows: [
          { name: '5h', used: null, total: null, remaining: null, unit: 'token', resets_at: '', percent_used: 0 },
          { name: 'weekly', used: null, total: null, remaining: null, unit: 'token', resets_at: '', percent_used: 40 },
        ],
        plan: 'pro', is_valid: null, source: 'profile',
      }],
      balances_at: 0, balances_stale: false,
      checkin: { last_date: '', last_result: '', last_at: 0, auto_checkin: false },
      cooled: [], passive: [],
    };
    const w = mount(ChannelDetail, { props: { channel: withAccount, balances } });
    // Two countable windows: each draws a level, and neither is lost to a cut-off line.
    const bars = w.findAll('.quota-bar');
    expect(bars).toHaveLength(2);
    expect(bars.map((b) => b.find('.quota-name').text())).toEqual(['5h', 'weekly']);
    expect(bars.map((b) => b.find('.quota-detail').text())).toEqual(['channels.quotaWindowPercent', 'channels.quotaWindowPercent']);
    // The windows are not also in the one-line text, which is what got cut.
    expect(w.find('.line').text()).toBe('channels.plan · channels.quotaSource');
  });

  it('shows when the balances on the account rows were read, and flags a stale reading', () => {
    const withAccount = channel({
      accounts: [{
        id: 'a1', enabled: true, needs_login: false, refreshable: false, expires_at: null, failures: 0, last_error: null,
        last_ok: null, cooled_reason: '', cooled_seconds: 0, cooled_models: [], usage_today: { input: 0, output: 0, cache_read: 0, cache_write: 0, reasoning: 0 }, last_used_at: null,
      }],
    });
    const base = {
      rows: [], checkin: { last_date: '', last_result: '', last_at: 0, auto_checkin: false }, passive: [], cooled: [],
    };
    const w = mount(ChannelDetail, { props: { channel: withAccount, balances: { ...base, balances_at: Math.floor(Date.now() / 1000) - 120, balances_stale: true } } });
    expect(w.find('.balances-line').exists()).toBe(true);
    expect(w.find('.balances-line').text()).toBe('channels.balancesStaleNote');
    w.unmount();
  });

  it('shows the name an account was given, and keeps its id beside it', () => {
    const accounts = (over: Record<string, unknown>) => [{
      id: 'glm', needs_login: false, refreshable: false, expires_at: null, failures: 0, last_error: null, last_ok: null,
      cooled_reason: '', cooled_seconds: 0, cooled_models: [], usage_today: { input: 0, output: 0, reasoning: 0, cache_read: 0, cache_write: 0, calls: 0, failed: 0, no_usage: 0 }, last_used_at: null, ...over,
    }];
    const named = mount(ChannelDetail, { props: { channel: channel({ accounts: accounts({ name: 'work relay' }) }), balances: undefined } });
    expect(named.find('.id').text()).toBe('work relay');
    // The id is what the config keys on, so it stays visible rather than being replaced.
    expect(named.find('.account-id').text()).toBe('glm');

    const unnamed = mount(ChannelDetail, { props: { channel: channel({ accounts: accounts({ name: '' }) }), balances: undefined } });
    expect(unnamed.find('.id').text()).toBe('glm');
    expect(unnamed.find('.account-id').exists()).toBe(false);
  });
});
