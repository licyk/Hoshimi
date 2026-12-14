import { flushPromises, mount } from '@vue/test-utils';
import { beforeEach, describe, expect, it, vi } from 'vitest';
import NotificationCenter from '@/components/NotificationCenter.vue';
import { useNotifications } from '@/ui/useNotifications';

const startupState = vi.hoisted(() => ({ value: { ready: true, database_ready: true, waiting_for: '', started_at: 0, tasks: [] as unknown[] } }));
vi.mock('@/api/queries/app', () => ({ useStartup: () => ({ data: startupState }) }));

vi.mock('@/ui', async () => {
  const { useNotifications: real } = await vi.importActual<typeof import('@/ui/useNotifications')>('@/ui/useNotifications');
  const slot = { template: '<div><slot /><slot name="header-actions" /></div>' };
  return {
    AppIcon: slot,
    AppButton: { template: '<button class="btn"><slot /></button>' },
    EmptyState: { props: ['title'], template: '<p class="empty">{{ title }}</p>' },
    IconButton: { props: ['icon', 'label', 'badge'], emits: ['click'], template: '<button class="icon-btn" :data-badge="badge" :aria-label="label" @click="$emit(\'click\')"><slot /></button>' },
    Meter: { props: ['value', 'indeterminate'], template: '<div class="meter-stub" :data-indeterminate="indeterminate" />' },
    // The real sheet teleports to body and animates; what these tests need is
    // its content and its two named slots, rendered in place.
    SideSheet: { props: ['title'], template: '<section class="sheet"><slot name="header-actions" /><slot /></section>' },
    TRANSITIONS: { sharedAxisX: 'x', list: 'list' },
    icons: new Proxy({}, { get: (_target, name) => ({ name }) }),
    useNotifications: real,
  };
});
vi.mock('@/i18n', () => ({ useI18n: () => ({ t: (key: string, params?: Record<string, string | number>) => (params ? `${key}:${JSON.stringify(params)}` : key) }) }));

const trigger = (w: ReturnType<typeof mount>) => w.find('.icon-btn');
const texts = (w: ReturnType<typeof mount>) => w.findAll('.notice .text').map((n) => n.text());

describe('the notification centre', () => {
  const notifications = useNotifications();
  beforeEach(() => {
    notifications.clear();
    startupState.value = { ready: true, database_ready: true, waiting_for: '', started_at: 0, tasks: [] };
  });

  it('opens as a side sheet over the page, keeping what was raised, newest first', async () => {
    notifications.push('first failure', { tone: 'error', source: 'catalog' });
    notifications.push('second failure', { tone: 'warning', source: 'catalog' });
    const w = mount(NotificationCenter);
    await trigger(w).trigger('click');
    await flushPromises();
    expect(w.find('.sheet').exists()).toBe(true);
    expect(texts(w)).toEqual(['second failure', 'first failure']);
  });

  it('marks the button only while something has not been looked at', async () => {
    notifications.push('a failure', { tone: 'error' });
    const w = mount(NotificationCenter);
    expect(trigger(w).attributes('data-badge')).toBe('1');
    await trigger(w).trigger('click');
    await flushPromises();
    expect(trigger(w).attributes('data-badge')).toBeUndefined();
  });

  it('refreshes one entry instead of stacking the same failure, and withdraws it when it recovers', () => {
    const first = notifications.push('glm failed', { tone: 'warning', key: 'catalog:glm' });
    expect(notifications.push('glm failed', { tone: 'warning', key: 'catalog:glm' })).toBe(first);
    expect(notifications.count.value).toBe(1);
    notifications.resolve('catalog:glm');
    expect(notifications.count.value).toBe(0);
  });

  it('offers the notice\'s own action, and drops it once taken', async () => {
    const act = vi.fn();
    notifications.push('catalogue interrupted', { tone: 'error', actionLabel: 'retry', action: act });
    const w = mount(NotificationCenter);
    await trigger(w).trigger('click');
    await flushPromises();
    await w.find('.act').trigger('click');
    expect(act).toHaveBeenCalledOnce();
    expect(notifications.count.value).toBe(0);
  });

  it('says so when there is nothing', async () => {
    const w = mount(NotificationCenter);
    await trigger(w).trigger('click');
    await flushPromises();
    expect(w.find('.empty').exists()).toBe(true);
  });

  it('opens a notice into its whole message, which a row could never hold', async () => {
    const long = ['Error: upstream refused the request', '', 'Detail:', '  provider: minimax', '  status: 1004 cookie is missing'].join('\n');
    notifications.push('upstream refused the request', { tone: 'error', source: 'catalog', detail: long, where: '502 bad_gateway' });
    const w = mount(NotificationCenter);
    await trigger(w).trigger('click');
    await flushPromises();
    // The row says the sentence and says there is more.
    expect(w.find('.notice').classes()).toContain('openable');
    await w.find('.notice-main').trigger('click');
    await flushPromises();
    // The whole message, untruncated, and where it came from.
    expect(w.find('.reader-detail').text()).toBe(long);
    expect(w.find('.reader-where').text()).toBe('502 bad_gateway');
    // And the way back.
    await w.find('.reader-head .icon-btn').trigger('click');
    await flushPromises();
    expect(w.find('.notice').exists()).toBe(true);
  });

  it('shows a level for a start that is still preparing something', async () => {
    startupState.value = {
      ready: false, database_ready: false, waiting_for: 'Preparing the history store', started_at: 0,
      tasks: [{ id: 'database', label: 'Preparing the history store', state: 'running', done: 3, total: 13, fraction: 3 / 13, detail: 'schema 3 of 13', message: '', started_at: 0, finished_at: 0 }],
    };
    const w = mount(NotificationCenter);
    await trigger(w).trigger('click');
    await flushPromises();
    expect(w.find('.prep-label').text()).toBe('Preparing the history store');
    expect(w.find('.prep-detail').text()).toBe('schema 3 of 13');
  });
});
