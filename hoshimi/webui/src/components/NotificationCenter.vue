<script setup lang="ts">
import { computed, onBeforeUnmount, ref, watch } from 'vue';
import { useStartup } from '@/api/queries/app';
import { useI18n } from '@/i18n';
import { AppIcon, Collapse, EmptyState, IconButton, Meter, SideSheet, TRANSITIONS, icons, useNotifications, type Notice } from '@/ui';

/**
 * Everything the gateway has said, from anywhere in the interface.
 *
 * It is a side sheet, like the live activity one: it slides in over the page,
 * the page stays where it was, and the list scrolls — a bar across the top
 * took space from the page it was warning about, and a popover could not hold
 * a long message. A row is a summary; it opens in place, the way a
 * notification on a phone does, to the whole sentence and whatever else it
 * carried (a stack trace, a server's structured detail), because that is the
 * part that says what went wrong and the part that never fit in a line.
 */
const { t } = useI18n();
const { items, unseen, dismiss, clear, markSeen } = useNotifications();
const open = ref(false);
/** The notices opened in place, by id. */
const expanded = ref(new Set<number>());

// A start that is preparing a large history store shows its own level, at the
// top: it is the reason the page may be missing recorded history.
const startup = useStartup();
const preparing = computed(() => startup.data.value?.tasks.filter((task) => task.state === 'running' || task.state === 'pending') ?? []);
const fractionOf = (task: { fraction?: number | null }) => (typeof task.fraction === 'number' && Number.isFinite(task.fraction) ? task.fraction : null);

watch(open, (value) => {
  // Opening is what "seen" means: the mark on the button is a prompt, not an inbox.
  if (value) markSeen();
  // The sheet is laid out at its own width once it is in the document: the
  // rows are measured for it a frame later, after they have been laid out.
  scheduleMeasure();
});

const toneOf = (notice: Notice) => (notice.tone === 'error' ? 'error' : notice.tone === 'warning' ? 'warning' : 'info');
const iconOf = (notice: Notice) => (notice.tone === 'error' ? icons.AlertTriangle : notice.tone === 'warning' ? icons.AlertCircle : icons.Info);
/** A row that carries more than its sentence: the whole message, its context, where it happened. */
const carriesMore = (notice: Notice) => Boolean(notice.detail || notice.context || notice.where);

/**
 * Whether each row's summary was clipped by its ellipsis, so a sentence longer
 * than its line can still be opened and read whole. Measured after render and
 * whenever the rows change size (the sheet opened at another width, a long
 * word wrapped), by the text's own overflow rather than by a guess at length.
 */
const summaryEls = new Map<number, HTMLElement>();
const clipped = ref(new Set<number>());
let frame = 0;
function measure() {
  frame = 0;
  const next = new Set<number>();
  for (const [id, el] of summaryEls) if (el.scrollWidth > el.clientWidth + 1) next.add(id);
  clipped.value = next;
}
function scheduleMeasure() {
  if (!frame) frame = requestAnimationFrame(measure);
}
function summaryRef(el: unknown, notice: Notice) {
  if (el instanceof HTMLElement) summaryEls.set(notice.id, el);
  else summaryEls.delete(notice.id);
}
/** Rows come and go, and the sheet's width changes with the window: remeasure. */
const resize = typeof ResizeObserver === 'undefined' ? null : new ResizeObserver(scheduleMeasure);
const list = ref<HTMLElement | null>(null);
watch(list, (el, before) => {
  if (before) resize?.unobserve(before);
  if (el) resize?.observe(el);
  scheduleMeasure();
}, { flush: 'post' });
watch(items, scheduleMeasure, { flush: 'post' });
onBeforeUnmount(() => {
  cancelAnimationFrame(frame);
  resize?.disconnect();
});

const isExpanded = (notice: Notice) => expanded.value.has(notice.id);
const canOpen = (notice: Notice) => carriesMore(notice) || clipped.value.has(notice.id);
function toggle(notice: Notice) {
  if (!canOpen(notice)) return;
  const next = new Set(expanded.value);
  if (next.has(notice.id)) next.delete(notice.id);
  else next.add(notice.id);
  expanded.value = next;
}
/** "3 分钟前": the same wording the rest of the app uses for a past moment. */
function ago(at: number): string {
  const seconds = Math.max(0, Math.round((Date.now() - at) / 1000));
  if (seconds < 60) return t('notifications.seconds', { n: seconds });
  if (seconds < 3600) return t('notifications.minutes', { n: Math.round(seconds / 60) });
  return t('notifications.hours', { n: Math.round(seconds / 3600) });
}
const summary = computed(() => (items.value.length ? t('notifications.count', { n: items.value.length }) : t('notifications.empty')));
const contextRows = (notice: Notice) => Object.entries(notice.context ?? {});

function act(notice: Notice) {
  notice.action?.();
  dismiss(notice.id);
  expanded.value.delete(notice.id);
}
</script>

<template>
  <div class="host">
    <IconButton :icon="icons.Bell" :label="summary" :badge="unseen || null" :aria-expanded="open" @click="open = !open" />
    <SideSheet v-model:open="open" :title="t('notifications.title')" :close-label="t('common.close')">
      <template #header-actions>
        <button v-if="items.length" type="button" class="clear type-label-large state-layer" @click="clear">{{ t('notifications.clear') }}</button>
      </template>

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

      <EmptyState v-if="!items.length && !preparing.length" :icon="icons.BellOff" :title="t('notifications.empty')" :text="t('notifications.emptyHint')" />
      <!-- The list has an element of its own around it: a ref on the TransitionGroup itself would
           be its component, not a row's box to observe. -->
      <div v-else ref="list" class="list-wrap">
        <TransitionGroup :name="TRANSITIONS.list" tag="ul" class="items">
          <li v-for="notice in items" :key="notice.id" class="notice" :class="[toneOf(notice), { openable: canOpen(notice), open: isExpanded(notice) }]">
            <div class="head">
              <component
                :is="canOpen(notice) ? 'button' : 'div'"
                :type="canOpen(notice) ? 'button' : undefined"
                class="notice-main"
                :aria-expanded="canOpen(notice) ? isExpanded(notice) : undefined"
                :aria-controls="canOpen(notice) ? `notice-${notice.id}` : undefined"
                @click="toggle(notice)"
              >
                <AppIcon :icon="iconOf(notice)" :size="18" class="dot" />
                <div class="body">
                  <p :ref="(el) => summaryRef(el, notice)" class="type-body-medium text">{{ notice.text }}</p>
                  <p class="type-label-small muted meta">
                    <span>{{ t(`notifications.tones.${notice.tone}`) }}</span>
                    <span>{{ t(`notifications.sources.${notice.source || 'toast'}`, { source: notice.source }) }}</span>
                    <span>{{ ago(notice.at) }}</span>
                  </p>
                </div>
                <AppIcon v-if="canOpen(notice)" :icon="icons.ChevronDown" :size="18" class="chevron" />
              </component>
              <button v-if="notice.actionLabel && notice.action" type="button" class="act type-label-large state-layer" @click="act(notice)">{{ notice.actionLabel }}</button>
              <IconButton :icon="icons.X" :label="t('notifications.dismiss')" class="close" @click="dismiss(notice.id)" />
            </div>
            <!-- Opened in place: the whole sentence, where it came from, the whole
                 message kept as it was written (its line breaks, and wrapped where
                 the column is too narrow for a line), and any structured context.
                 The content fades in as the box opens, and out before it closes. -->
            <Collapse :show="isExpanded(notice)">
              <div :id="`notice-${notice.id}`" class="more">
                <p class="type-body-large more-text">{{ notice.text }}</p>
                <p v-if="notice.where" class="type-label-medium muted more-where">{{ notice.where }}</p>
                <pre v-if="notice.detail" class="more-detail">{{ notice.detail }}</pre>
                <dl v-if="contextRows(notice).length" class="more-context">
                  <template v-for="[key, value] in contextRows(notice)" :key="key">
                    <dt class="type-label-medium muted">{{ key }}</dt>
                    <dd class="type-body-small">{{ value }}</dd>
                  </template>
                </dl>
              </div>
            </Collapse>
          </li>
        </TransitionGroup>
      </div>
    </SideSheet>
  </div>
</template>

<style scoped>
.host { position: relative; display: inline-flex; }
.clear { border: 0; background: transparent; color: var(--md-sys-color-primary); border-radius: var(--md-sys-shape-corner-full); padding: var(--app-space-1) var(--app-space-3); cursor: pointer; font: inherit; }

/* The start's own level, above the messages. */
.preparing { display: flex; flex-direction: column; gap: var(--app-space-2); padding-bottom: var(--app-space-3); }
.prep { display: flex; flex-direction: column; gap: var(--app-space-1); min-width: 0; }
.prep-label { color: var(--md-sys-color-on-surface); }
.prep-meter { width: 100%; }
.prep-detail { min-width: 0; overflow-wrap: anywhere; }

.list-wrap { min-width: 0; }
.items { position: relative; display: flex; flex-direction: column; gap: var(--app-space-1); margin: 0; padding: 0; list-style: none; }
/* A notice is a column: its summary line, then (opened) the whole thing. */
.notice { display: flex; flex-direction: column; min-width: 0; padding: 0 var(--app-space-1); border-radius: var(--md-sys-shape-corner-small); }
.notice.error { background: var(--md-sys-color-error-container); color: var(--md-sys-color-on-error-container); }
.notice.warning { background: var(--md-sys-color-tertiary-container); color: var(--md-sys-color-on-tertiary-container); }
.notice.info { background: var(--md-sys-color-surface-container-highest); color: var(--md-sys-color-on-surface); }
/* The summary line, with the notice's own action and its close beside it; what it opens to sits under the whole line. */
.head { display: flex; align-items: center; gap: var(--app-space-1); min-width: 0; }
.notice-main { display: flex; align-items: flex-start; gap: var(--app-space-2); flex: 1; min-width: 0; padding: var(--app-space-2) 0 var(--app-space-2) var(--app-space-2); border: 0; border-radius: inherit; background: transparent; color: inherit; text-align: start; font: inherit; }
.notice.openable .notice-main { cursor: pointer; }
.dot { flex: none; margin-top: 2px; }
.body { flex: 1; min-width: 0; display: flex; flex-direction: column; gap: 2px; }
/* The summary is one line with an ellipsis; the whole sentence is one tap away, opened in place. */
.text { margin: 0; min-width: 0; overflow: hidden; text-overflow: ellipsis; white-space: nowrap; }
.meta { display: flex; flex-wrap: wrap; gap: var(--app-space-2); margin: 0; }
.chevron { flex: none; align-self: center; opacity: 0.7; transition: transform var(--md-sys-motion-duration-short4) var(--md-sys-motion-easing-standard); }
.open .chevron { transform: rotate(180deg); }
.act { flex: none; border: 0; background: transparent; color: inherit; padding: 0 var(--app-space-2); height: 32px; border-radius: var(--md-sys-shape-corner-full); cursor: pointer; font: inherit; }
.close { flex: none; --md-icon-button-icon-color: currentColor; color: inherit; }
.muted { color: var(--md-sys-color-on-surface-variant); }
.notice.error .muted, .notice.warning .muted { color: inherit; opacity: 0.75; }

/* The whole notice, opened under its summary. Everything wraps where the column is too narrow
   for it, a long word included, rather than being cut or given a scrollbar of its own. */
.more { display: flex; flex-direction: column; gap: var(--app-space-2); min-width: 0; padding: 0 var(--app-space-3) var(--app-space-3) var(--app-space-6); }
.more-text, .more-where { margin: 0; white-space: pre-wrap; overflow-wrap: anywhere; }
.more-where { color: var(--md-sys-color-on-surface-variant); font-family: var(--md-ref-typeface-mono, ui-monospace, monospace); font-size: var(--md-sys-typescale-body-small-size); line-height: 1.5; }
.more-detail {
  margin: 0; padding: var(--app-space-3); border-radius: var(--md-sys-shape-corner-small); background: var(--md-sys-color-surface-container-highest);
  color: var(--md-sys-color-on-surface);
  font-family: var(--md-ref-typeface-mono, ui-monospace, monospace); font-size: var(--md-sys-typescale-body-small-size); line-height: 1.5;
  white-space: pre-wrap; overflow-wrap: anywhere;
}
/* A key takes the width of its words and no more, so a long one wraps rather than squeezing its
   value into a column one character wide. */
.more-context { display: grid; grid-template-columns: fit-content(40%) minmax(0, 1fr); gap: var(--app-space-1) var(--app-space-3); margin: 0; }
.more-context dt { min-width: 0; white-space: pre-wrap; overflow-wrap: anywhere; }
.more-context dd { margin: 0; min-width: 0; white-space: pre-wrap; overflow-wrap: anywhere; }
@media (prefers-reduced-motion: reduce) {
  .chevron { transition: none; }
}
</style>
