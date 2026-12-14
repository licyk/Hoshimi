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
    TRANSITIONS: { popover: 'popover', list: 'list' },
    icons: { Bell: {}, BellOff: {}, AlertTriangle: {}, AlertCircle: {}, Info: {}, X: {} },
    useLayer: () => ({ zIndex: { value: 400 } }),
    useNotifications: real,
  };
});
vi.mock('@/i18n', () => ({ useI18n: () => ({ t: (key: string, params?: Record<string, string | number>) => (params ? `${key}:${JSON.stringify(params)}` : key) }) }));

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
