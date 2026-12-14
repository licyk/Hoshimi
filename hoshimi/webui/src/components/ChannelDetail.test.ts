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
vi.mock('@/ui', async () => {
  // The real hook only holds refs until a gesture starts, so using it is
  // cheaper than mirroring its shape — and cannot drift from it. It must come
  // from the actual module, since this factory is hoisted above the imports.
  const { useReorder } = await vi.importActual<typeof import('@/ui/useReorder')>('@/ui/useReorder');
  const slot = { template: '<div><slot /></div>' };
  return {
    AppButton: { props: ['variant', 'icon'], template: '<button class="action"><slot /></button>' },
    AppIcon: slot,
    // The menu's items are asserted as data, so the stub only has to not render them as buttons.
    AppMenu: { props: ['items'], template: '<div class="menu" :data-items="JSON.stringify(items.map((i) => i.id))" />' },
    Badge: slot,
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
    Switch: slot,
    TweenNumber: slot,
    TRANSITIONS: { list: 'list' },
    icons: {},
    keepLeavingInPlace: {},
    useReorder,
    useSnackbar: () => ({ show: vi.fn(), error: vi.fn() }),
  };
});

const actions = (w: ReturnType<typeof mount>) => w.findAll('.action').map((b) => b.text());

describe('how a channel offers its ways in', () => {
  beforeEach(() => vi.clearAllMocks());

  it('shows both ways in as buttons when the lane takes both kinds of credential', () => {
    const w = mount(ChannelDetail, { props: { channel: channel(), balances: undefined } });
    expect(actions(w)).toEqual(['channels.login', 'channels.addKeyButton']);
    // And the key form is not also a menu item, which is what it used to be.
    expect(w.find('.menu').attributes('data-items')).not.toContain('add');
  });

  it('offers the single way in a lane actually has', () => {
    expect(actions(mount(ChannelDetail, { props: { channel: channel({ addable: false }), balances: undefined } }))).toEqual(['channels.login']);
    expect(actions(mount(ChannelDetail, { props: { channel: channel({ loginable: false }), balances: undefined } }))).toEqual(['channels.addKeyButton']);
  });

  it('says both ways exist when there are no accounts yet', () => {
    const w = mount(ChannelDetail, { props: { channel: channel(), balances: undefined } });
    expect(w.find('.empty').text()).toBe('channels.signInOrKeyHint');
  });
});
