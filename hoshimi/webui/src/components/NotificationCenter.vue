<script setup lang="ts">
import { computed, nextTick, ref, watch } from 'vue';
import { useStartup } from '@/api/queries/app';
import { useI18n } from '@/i18n';
import { AppIcon, EmptyState, IconButton, Meter, TRANSITIONS, icons, useLayer, useNotifications } from '@/ui';

/**
 * Everything the gateway has said, in one place at the top right.
 *
 * Messages already come from two sources: the snackbar (a moment, then gone)
 * and the catalogue banner (a bar across the top of the page, which took space
 * from the page it was warning about). Both now also land here, so a failure
 * can be read after it happened and the page keeps its space.
 *
 * It is a menu-kind layer: Escape and a click outside close it, it returns
 * focus to the button, and it paints above the page but below a dialog opened
 * over it.
 */
const { t } = useI18n();
const { items, unseen, dismiss, clear, markSeen } = useNotifications();
// A start that is preparing a large history store shows its own level, above
// the messages: it is the reason the page may be missing recorded history, and
// a percentage says "working" where a still page says "broken".
const startup = useStartup();
const preparing = computed(() => startup.data.value?.tasks.filter((task) => task.state === 'running' || task.state === 'pending') ?? []);
/** A step's share, or ``null`` when its length is not known (or not reported yet). */
const fractionOf = (task: { fraction?: number | null }) => (typeof task.fraction === 'number' && Number.isFinite(task.fraction) ? task.fraction : null);

const open = ref(false);
const panel = ref<HTMLElement | null>(null);
const trigger = ref<InstanceType<typeof IconButton> | null>(null);
const layer = useLayer({
  kind: 'menu',
  open: () => open.value,
  close: () => (open.value = false),
  elements: () => [panel.value, trigger.value?.$el as Element | undefined],
  initialFocus: () => panel.value?.querySelector<HTMLElement>('[data-notice-close]') ?? null,
});

watch(open, (value) => {
  // Opening is what "seen" means: the mark on the button is a prompt, not an inbox.
  if (value) void nextTick(markSeen);
});

const toneOf = (noticeTone: string) => (noticeTone === 'error' ? 'error' : noticeTone === 'warning' ? 'warning' : 'info');
/** "3 分钟前": the same wording the rest of the app uses for a past moment. */
const ago = (at: number) => t('notifications.ago', { when: relativeFrom(at) });
function relativeFrom(at: number): string {
  const seconds = Math.max(0, Math.round((Date.now() - at) / 1000));
  if (seconds < 60) return t('notifications.seconds', { n: seconds });
  if (seconds < 3600) return t('notifications.minutes', { n: Math.round(seconds / 60) });
  return t('notifications.hours', { n: Math.round(seconds / 3600) });
}
const summary = computed(() => (items.value.length ? t('notifications.count', { n: items.value.length }) : t('notifications.empty')));
</script>

<template>
  <div class="host">
    <IconButton
      ref="trigger"
      :icon="icons.Bell"
      :label="summary"
      :badge="unseen || null"
      :aria-expanded="open"
      @click="open = !open"
    />
    <Transition :name="TRANSITIONS.popover">
      <section
        v-if="open"
        ref="panel"
        class="panel"
        :style="{ zIndex: layer.zIndex.value }"
        role="region"
        :aria-label="t('notifications.title')"
      >
        <header class="head">
          <h2 class="type-title-small">{{ t('notifications.title') }}</h2>
          <span class="type-label-medium muted">{{ t('notifications.total', { n: items.length }) }}</span>
          <button v-if="items.length" type="button" class="clear type-label-large state-layer" @click="clear">{{ t('notifications.clear') }}</button>
        </header>
        <!-- A long start has its own row, above the messages: a level says the
             gateway is working, where a still page says it is broken. -->
        <div v-if="preparing.length" class="preparing" role="status">
          <div v-for="task in preparing" :key="task.id" class="prep">
            <span class="type-body-medium prep-label">{{ task.label }}</span>
            <Meter
              :value="fractionOf(task)"
              :indeterminate="fractionOf(task) === null"
              :label="fractionOf(task) === null ? task.detail || task.label : t('notifications.progress', { pct: Math.round((fractionOf(task) ?? 0) * 100) })"
              :height="6"
              class="prep-meter"
            />
            <span class="type-label-small muted prep-detail">{{ task.detail || t('notifications.working') }}</span>
          </div>
        </div>
        <div class="list app-scroll" role="log">
          <EmptyState v-if="!items.length && !preparing.length" :icon="icons.BellOff" :title="t('notifications.empty')" :text="t('notifications.emptyHint')" />
          <TransitionGroup v-else :name="TRANSITIONS.list" tag="ul" class="items">
              <li v-for="notice in items" :key="notice.id" class="notice" :class="toneOf(notice.tone)">
                <AppIcon :icon="notice.tone === 'error' ? icons.AlertTriangle : notice.tone === 'warning' ? icons.AlertCircle : icons.Info" :size="18" class="dot" />
                <div class="body">
                  <p class="type-body-medium text">{{ notice.text }}</p>
                  <p class="type-label-small muted meta">
                    <span v-if="notice.source">{{ t(`notifications.sources.${notice.source}`, { source: notice.source }) }}</span>
                    <span>{{ ago(notice.at) }}</span>
                  </p>
                </div>
                <button v-if="notice.actionLabel && notice.action" type="button" class="act type-label-large state-layer" @click="notice.action?.(); dismiss(notice.id)">{{ notice.actionLabel }}</button>
                <IconButton :icon="icons.X" :label="t('notifications.dismiss')" data-notice-close @click="dismiss(notice.id)" />
              </li>
          </TransitionGroup>
        </div>
      </section>
    </Transition>
  </div>
</template>

<style scoped>
.host { position: relative; display: inline-flex; }
.panel {
  position: absolute; top: calc(100% + var(--app-space-2)); inset-inline-end: 0;
  display: flex; flex-direction: column; width: min(380px, calc(100vw - 2 * var(--app-space-4))); max-height: min(60vh, 480px);
  border-radius: var(--md-sys-shape-corner-medium); background: var(--md-sys-color-surface-container-high);
  box-shadow: var(--app-elevation-3); overflow: hidden;
}
.head { display: flex; align-items: center; gap: var(--app-space-2); padding: var(--app-space-3) var(--app-space-3) var(--app-space-2) var(--app-space-4); }
.head h2 { margin: 0; flex: 1; min-width: 0; }
.clear { border: 0; background: transparent; color: var(--md-sys-color-primary); border-radius: var(--md-sys-shape-corner-full); padding: var(--app-space-1) var(--app-space-3); cursor: pointer; font: inherit; }
/* The start's own level, above the messages and below the title. */
.preparing { display: flex; flex-direction: column; gap: var(--app-space-2); padding: 0 var(--app-space-4) var(--app-space-3); }
.prep { display: flex; flex-direction: column; gap: var(--app-space-1); min-width: 0; }
.prep-label { color: var(--md-sys-color-on-surface); }
.prep-meter { width: 100%; }
.prep-detail { min-width: 0; overflow-wrap: anywhere; }
.list { padding: 0 var(--app-space-2) var(--app-space-2); }
.items { display: flex; flex-direction: column; gap: var(--app-space-1); margin: 0; padding: 0; list-style: none; }
.notice { display: flex; align-items: flex-start; gap: var(--app-space-2); padding: var(--app-space-2) var(--app-space-2) var(--app-space-2) var(--app-space-3); border-radius: var(--md-sys-shape-corner-small); }
.notice.error { background: var(--md-sys-color-error-container); color: var(--md-sys-color-on-error-container); }
.notice.warning { background: var(--md-sys-color-tertiary-container); color: var(--md-sys-color-on-tertiary-container); }
.notice.info { background: var(--md-sys-color-surface-container-highest); color: var(--md-sys-color-on-surface); }
.dot { flex: none; margin-top: 2px; }
.body { flex: 1; min-width: 0; display: flex; flex-direction: column; gap: 2px; }
/* A message may name a host or a model id: wrap it rather than push the row wider than the panel. */
.text { margin: 0; overflow-wrap: anywhere; }
.meta { display: flex; gap: var(--app-space-2); margin: 0; }
.act { flex: none; align-self: center; border: 0; background: transparent; color: inherit; padding: 0 var(--app-space-2); height: 32px; border-radius: var(--md-sys-shape-corner-full); cursor: pointer; font: inherit; }
.muted { color: var(--md-sys-color-on-surface-variant); }
.notice.error .muted, .notice.warning .muted { color: inherit; opacity: 0.75; }
</style>
