<script setup lang="ts">
import { computed, ref, watch } from 'vue';
import { useStartup } from '@/api/queries/app';
import { useI18n } from '@/i18n';
import { AppButton, AppIcon, EmptyState, IconButton, Meter, SideSheet, TRANSITIONS, icons, useNotifications, type Notice } from '@/ui';

/**
 * Everything the gateway has said, from anywhere in the interface.
 *
 * It is a side sheet, like the live activity one: it slides in over the page,
 * the page stays where it was, and the list scrolls — a bar across the top
 * took space from the page it was warning about, and a popover could not hold
 * a long message. Each row opens into the whole thing, because a stack trace
 * or a server's structured detail is the part that says what went wrong, and
 * it is exactly the part that never fit in a line.
 */
const { t } = useI18n();
const { items, unseen, dismiss, clear, markSeen } = useNotifications();
const open = ref(false);
/** The notice being read in full; the list gives way to it. */
const reading = ref<Notice | null>(null);

// A start that is preparing a large history store shows its own level, at the
// top: it is the reason the page may be missing recorded history.
const startup = useStartup();
const preparing = computed(() => startup.data.value?.tasks.filter((task) => task.state === 'running' || task.state === 'pending') ?? []);
const fractionOf = (task: { fraction?: number | null }) => (typeof task.fraction === 'number' && Number.isFinite(task.fraction) ? task.fraction : null);

watch(open, (value) => {
  // Opening is what "seen" means: the mark on the button is a prompt, not an inbox.
  if (value) markSeen();
  else reading.value = null;
});

const toneOf = (notice: Notice) => (notice.tone === 'error' ? 'error' : notice.tone === 'warning' ? 'warning' : 'info');
const iconOf = (notice: Notice) => (notice.tone === 'error' ? icons.AlertTriangle : notice.tone === 'warning' ? icons.AlertCircle : icons.Info);
/** A row that can be opened says so: there is more than one line to read. */
const canOpen = (notice: Notice) => Boolean(notice.detail || notice.context || notice.where);
/** "3 分钟前": the same wording the rest of the app uses for a past moment. */
function ago(at: number): string {
  const seconds = Math.max(0, Math.round((Date.now() - at) / 1000));
  if (seconds < 60) return t('notifications.seconds', { n: seconds });
  if (seconds < 3600) return t('notifications.minutes', { n: Math.round(seconds / 60) });
  return t('notifications.hours', { n: Math.round(seconds / 3600) });
}
const summary = computed(() => (items.value.length ? t('notifications.count', { n: items.value.length }) : t('notifications.empty')));
const contextRows = computed(() => Object.entries(reading.value?.context ?? {}));

function act(notice: Notice) {
  notice.action?.();
  dismiss(notice.id);
  reading.value = null;
}
</script>

<template>
  <div class="host">
    <IconButton :icon="icons.Bell" :label="summary" :badge="unseen || null" :aria-expanded="open" @click="open = !open" />
    <SideSheet v-model:open="open" :title="t('notifications.title')" :close-label="t('common.close')">
      <template #header-actions>
        <button v-if="items.length && !reading" type="button" class="clear type-label-large state-layer" @click="clear">{{ t('notifications.clear') }}</button>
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

      <!-- The list, or the one notice being read. The same slide carries the
           change, so opening a notice moves into it rather than swapping. -->
      <Transition :name="TRANSITIONS.sharedAxisX" mode="out-in">
        <article v-if="reading" :key="reading.id" class="reader">
          <header class="reader-head">
            <IconButton :icon="icons.ArrowLeft" :label="t('common.back')" @click="reading = null" />
            <div class="reader-titles">
              <h3 class="type-title-small">{{ t(`notifications.tones.${reading.tone}`) }}</h3>
              <span class="type-label-small muted">{{ t(`notifications.sources.${reading.source || 'toast'}`, { source: reading.source }) }} · {{ ago(reading.at) }}</span>
            </div>
            <IconButton :icon="icons.Trash2" :label="t('notifications.dismiss')" @click="dismiss(reading.id); reading = null" />
          </header>
          <p class="type-body-large reader-text">{{ reading.text }}</p>
          <p v-if="reading.where" class="type-label-medium mono reader-where">{{ reading.where }}</p>
          <!-- The whole message, pre-wrapped and scrollable: this is the point
               of the view, and the part that never fit in a row. -->
          <pre v-if="reading.detail" class="reader-detail app-scroll">{{ reading.detail }}</pre>
          <dl v-if="contextRows.length" class="reader-context">
            <template v-for="[key, value] in contextRows" :key="key">
              <dt class="type-label-medium muted">{{ key }}</dt>
              <dd class="type-body-small">{{ value }}</dd>
            </template>
          </dl>
          <AppButton v-if="reading.actionLabel && reading.action" variant="filled" class="reader-act" @click="act(reading)">{{ reading.actionLabel }}</AppButton>
        </article>

        <div v-else class="list-wrap">
          <EmptyState v-if="!items.length && !preparing.length" :icon="icons.BellOff" :title="t('notifications.empty')" :text="t('notifications.emptyHint')" />
          <TransitionGroup v-else :name="TRANSITIONS.list" tag="ul" class="items">
            <li v-for="notice in items" :key="notice.id" class="notice" :class="[toneOf(notice), { openable: canOpen(notice) }]">
              <component
                :is="canOpen(notice) ? 'button' : 'div'"
                :type="canOpen(notice) ? 'button' : undefined"
                class="notice-main"
                @click="canOpen(notice) && (reading = notice)"
              >
                <AppIcon :icon="iconOf(notice)" :size="18" class="dot" />
                <div class="body">
                  <p class="type-body-medium text">{{ notice.text }}</p>
                  <p class="type-label-small muted meta">
                    <span>{{ t(`notifications.sources.${notice.source || 'toast'}`, { source: notice.source }) }}</span>
                    <span>{{ ago(notice.at) }}</span>
                  </p>
                </div>
                <AppIcon v-if="canOpen(notice)" :icon="icons.ChevronRight" :size="18" class="chevron" />
              </component>
              <button v-if="notice.actionLabel && notice.action" type="button" class="act type-label-large state-layer" @click="act(notice)">{{ notice.actionLabel }}</button>
              <IconButton :icon="icons.X" :label="t('notifications.dismiss')" class="close" @click="dismiss(notice.id)" />
            </li>
          </TransitionGroup>
        </div>
      </Transition>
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
.items { display: flex; flex-direction: column; gap: var(--app-space-1); margin: 0; padding: 0; list-style: none; }
.notice { display: flex; align-items: center; gap: var(--app-space-1); padding: 0 var(--app-space-1) 0 0; border-radius: var(--md-sys-shape-corner-small); }
.notice.error { background: var(--md-sys-color-error-container); color: var(--md-sys-color-on-error-container); }
.notice.warning { background: var(--md-sys-color-tertiary-container); color: var(--md-sys-color-on-tertiary-container); }
.notice.info { background: var(--md-sys-color-surface-container-highest); color: var(--md-sys-color-on-surface); }
.notice-main { display: flex; align-items: flex-start; gap: var(--app-space-2); flex: 1; min-width: 0; padding: var(--app-space-2) 0 var(--app-space-2) var(--app-space-3); border: 0; background: transparent; color: inherit; text-align: start; font: inherit; }
.notice.openable .notice-main { cursor: pointer; }
.notice.openable:hover { filter: brightness(1.04); }
.dot { flex: none; margin-top: 2px; }
.body { flex: 1; min-width: 0; display: flex; flex-direction: column; gap: 2px; }
/* A row is a summary; the whole message is one tap away. */
.text { margin: 0; min-width: 0; overflow: hidden; text-overflow: ellipsis; white-space: nowrap; }
.meta { display: flex; gap: var(--app-space-2); margin: 0; }
.chevron { flex: none; align-self: center; opacity: 0.7; }
.act { flex: none; align-self: center; border: 0; background: transparent; color: inherit; padding: 0 var(--app-space-2); height: 32px; border-radius: var(--md-sys-shape-corner-full); cursor: pointer; font: inherit; }
.close { --md-icon-button-icon-color: currentColor; color: inherit; }
.muted { color: var(--md-sys-color-on-surface-variant); }
.notice.error .muted, .notice.warning .muted { color: inherit; opacity: 0.75; }

/* One notice in full. */
.reader { display: flex; flex-direction: column; gap: var(--app-space-3); min-width: 0; }
.reader-head { display: flex; align-items: center; gap: var(--app-space-2); }
.reader-titles { flex: 1; min-width: 0; display: flex; flex-direction: column; }
.reader-text { margin: 0; overflow-wrap: anywhere; }
.reader-where { margin: 0; color: var(--md-sys-color-on-surface-variant); }
.reader-detail {
  /* Long enough to read a stack in place; the page's own scroll lane, so its
     scrollbar sits where every other one does. */
  margin: 0; padding: var(--app-space-3); max-height: 50vh;
  border-radius: var(--md-sys-shape-corner-small); background: var(--md-sys-color-surface-container-highest);
  font-family: var(--md-ref-typeface-mono, ui-monospace, monospace); font-size: var(--md-sys-typescale-body-small-size); line-height: 1.5;
  white-space: pre-wrap; overflow-wrap: anywhere;
}
.reader-context { display: grid; grid-template-columns: auto minmax(0, 1fr); gap: var(--app-space-1) var(--app-space-3); margin: 0; }
.reader-context dd { margin: 0; overflow-wrap: anywhere; }
.reader-act { align-self: flex-start; }
</style>
