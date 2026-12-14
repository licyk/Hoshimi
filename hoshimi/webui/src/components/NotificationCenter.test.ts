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
    // The real one animates its height; what these tests need is that it shows its
    // content while open and nothing while closed.
    Collapse: { props: ['show'], template: '<div v-if="show" class="collapse"><slot /></div>' },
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

  it('opens a notice in place to its whole message, which a row could never hold', async () => {
    const long = ['Error: upstream refused the request', '', 'Detail:', '  provider: minimax', '  status: 1004 cookie is missing'].join('\n');
    notifications.push('upstream refused the request', { tone: 'error', source: 'catalog', detail: long, where: '502 bad_gateway' });
    const w = mount(NotificationCenter);
    await trigger(w).trigger('click');
    await flushPromises();
    // Closed: the summary only, and the row says there is more.
    expect(w.find('.notice').classes()).toContain('openable');
    expect(w.find('.notice-main').attributes('aria-expanded')).toBe('false');
    expect(w.find('.collapse').exists()).toBe(false);
    await w.find('.notice-main').trigger('click');
    await flushPromises();
    // Opened under the summary, in the same list: the whole message, untruncated,
    // and where it came from.
    expect(w.find('.notice').classes()).toContain('open');
    expect(w.find('.notice-main').attributes('aria-expanded')).toBe('true');
    expect(w.find('.notice-main').attributes('aria-controls')).toBe(`notice-${notifications.items.value[0].id}`);
    expect(w.find('.collapse').exists()).toBe(true);
    expect(w.find('.more-text').text()).toBe('upstream refused the request');
    expect(w.find('.more-detail').text()).toBe(long);
    expect(w.find('.more-where').text()).toBe('502 bad_gateway');
    expect(w.findAll('.notice')).toHaveLength(1);
    // And the way back: the same press closes it, in place.
    await w.find('.notice-main').trigger('click');
    await flushPromises();
    expect(w.find('.notice').classes()).not.toContain('open');
    expect(w.find('.collapse').exists()).toBe(false);
  });

  it('opens a notice whose sentence did not fit its line, which carries nothing else', async () => {
    // happy-dom lays nothing out, so the summary's own overflow is set the way
    // a browser would measure it: wider inside than it shows.
    notifications.push('a sentence that goes on past the end of its line and keeps going', { tone: 'info' });
    const w = mount(NotificationCenter);
    await trigger(w).trigger('click');
    await flushPromises();
    expect(w.find('.notice').classes()).not.toContain('openable');
    // The sheet is laid out again at another width (a window resized, a phone
    // turned): the rows are measured again, and this one now says it has more.
    // Only this element's own boxes, so nothing else in the run is measured differently.
    Object.defineProperties(w.find('.text').element, {
      scrollWidth: { configurable: true, get: () => 600 },
      clientWidth: { configurable: true, get: () => 200 },
    });
    await trigger(w).trigger('click');
    await flushPromises();
    await trigger(w).trigger('click');
    await vi.waitFor(() => expect(w.find('.notice').classes()).toContain('openable'));
    await w.find('.notice-main').trigger('click');
    await flushPromises();
    expect(w.find('.more-text').text()).toBe('a sentence that goes on past the end of its line and keeps going');
  });

  it('keeps the whole message as it was written, with its context, so nothing is cut', async () => {
    notifications.push('failed', { tone: 'error', detail: 'x'.repeat(400), context: { provider: 'minimax', status: 1004 }, where: 'https://example.test/' + 'a'.repeat(80) });
    const w = mount(NotificationCenter);
    await trigger(w).trigger('click');
    await flushPromises();
    await w.find('.notice-main').trigger('click');
    await flushPromises();
    // The message in full, its line breaks kept, and every field it named; in
    // the document as text, so the stylesheet wraps it where the column is too narrow.
    expect(w.find('.more-detail').text()).toBe('x'.repeat(400));
    expect(w.findAll('.more-context dt').map((n) => n.text())).toEqual(['provider', 'status']);
    expect(w.findAll('.more-context dd').map((n) => n.text())).toEqual(['minimax', '1004']);
    expect(w.find('.more-where').text()).toBe('https://example.test/' + 'a'.repeat(80));
    // And no scroller of its own: the sheet's lane scrolls it.
    expect(w.find('.more .app-scroll').exists()).toBe(false);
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
