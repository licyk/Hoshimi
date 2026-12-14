import { flushPromises, mount } from '@vue/test-utils';
import { beforeEach, describe, expect, it, vi } from 'vitest';
import NotificationCenter from '@/components/NotificationCenter.vue';
import { useNotifications } from '@/ui/useNotifications';

vi.mock('@/ui', async () => {
  const { useNotifications: real } = await vi.importActual<typeof import('@/ui/useNotifications')>('@/ui/useNotifications');
  const slot = { template: '<div><slot /></div>' };
  return {
    AppIcon: slot,
    EmptyState: { props: ['title'], template: '<p class="empty">{{ title }}</p>' },
    IconButton: { props: ['icon', 'label', 'badge'], emits: ['click'], template: '<button class="trigger" :data-badge="badge" @click="$emit(\'click\')">{{ label }}</button>' },
    // The start's level: its presence is what these tests assert, not its drawing.
    Meter: { props: ['value', 'tone', 'label', 'height', 'indeterminate'], template: '<div class="meter-stub" :data-indeterminate="indeterminate" />' },
    TRANSITIONS: { popover: 'popover', list: 'list' },
    icons: { Bell: {}, BellOff: {}, AlertTriangle: {}, AlertCircle: {}, Info: {}, X: {} },
    useLayer: () => ({ zIndex: { value: 400 } }),
    useNotifications: real,
  };
});
vi.mock('@/i18n', () => ({ useI18n: () => ({ t: (key: string, params?: Record<string, string | number>) => (params ? `${key}:${JSON.stringify(params)}` : key) }) }));
// The start's own progress is a query of its own. Its answer is a variable so a
// test can say "a rebuild is running" without re-importing the component.
const startupState = vi.hoisted(() => ({ value: { ready: true, database_ready: true, waiting_for: '', started_at: 0, tasks: [] as unknown[] } }));
vi.mock('@/api/queries/app', () => ({ useStartup: () => ({ data: startupState }) }));

describe('the notification centre', () => {
  const notifications = useNotifications();
  beforeEach(() => notifications.clear());

  it('keeps what was raised, and shows the newest first', async () => {
    notifications.push('first failure', { tone: 'error', source: 'catalog' });
    notifications.push('second failure', { tone: 'warning', source: 'catalog' });
    const w = mount(NotificationCenter);
    await w.find('.trigger').trigger('click');
    await flushPromises();
    const texts = w.findAll('.notice .text').map((n) => n.text());
    expect(texts).toEqual(['second failure', 'first failure']);
  });

  it('marks the button only while something has not been looked at', async () => {
    notifications.push('a failure', { tone: 'error' });
    const w = mount(NotificationCenter);
    expect(w.find('.trigger').attributes('data-badge')).toBe('1');
    // Opening the panel is what "seen" means.
    await w.find('.trigger').trigger('click');
    await flushPromises();
    expect(w.find('.trigger').attributes('data-badge')).toBeUndefined();
  });

  it('refreshes one entry instead of stacking the same failure, and withdraws it when it recovers', () => {
    const first = notifications.push('glm failed', { tone: 'warning', key: 'catalog:glm' });
    const again = notifications.push('glm failed', { tone: 'warning', key: 'catalog:glm' });
    expect(again).toBe(first);
    expect(notifications.count.value).toBe(1);
    notifications.resolve('catalog:glm');
    expect(notifications.count.value).toBe(0);
  });

  it('offers the notice\'s own action, and drops it once taken', async () => {
    const act = vi.fn();
    notifications.push('catalogue interrupted', { tone: 'error', actionLabel: 'retry', action: act });
    const w = mount(NotificationCenter);
    await w.find('.trigger').trigger('click');
    await flushPromises();
    await w.find('.act').trigger('click');
    expect(act).toHaveBeenCalledOnce();
    expect(notifications.count.value).toBe(0);
  });

  it('says so when there is nothing', async () => {
    const w = mount(NotificationCenter);
    await w.find('.trigger').trigger('click');
    await flushPromises();
    expect(w.find('.empty').exists()).toBe(true);
  });
});

describe('the start being prepared', () => {
  beforeEach(() => {
    useNotifications().clear();
    startupState.value = { ready: true, database_ready: true, waiting_for: '', started_at: 0, tasks: [] };
  });

  it('shows a level for the step that is running, with its own words', async () => {
    startupState.value = {
      ready: false, database_ready: false, waiting_for: 'Preparing the history store', started_at: 0,
      tasks: [{ id: 'database', label: 'Preparing the history store', state: 'running', done: 3, total: 13, fraction: 3 / 13, detail: 'schema 3 of 13', message: '', started_at: 0, finished_at: 0 }],
    };
    const w = mount(NotificationCenter);
    await w.find('.trigger').trigger('click');
    await flushPromises();
    expect(w.find('.prep-label').text()).toBe('Preparing the history store');
    expect(w.find('.prep-detail').text()).toBe('schema 3 of 13');
    // A step of known length reports a fraction; the meter draws it.
    expect(w.find('.prep-meter').exists()).toBe(true);
  });
});
