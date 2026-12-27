<script setup lang="ts">
import { computed, nextTick, ref, watch } from 'vue';
import { useRouter } from 'vue-router';
import { useUpdateSettings } from '@/api/queries/app';
import { useBalancesAge, useClaimCredits, useDeleteAccount, useRefreshBalances, useRefreshNow, useReorderAccounts, useSetAccountEnabled, type BalanceReport } from '@/api/queries/channels';
import type { ChannelAccount, ChannelView } from '@/api/types';
import AddAccountDialog from '@/components/AddAccountDialog.vue';
import EditAccountDialog from '@/components/EditAccountDialog.vue';
import CatalogFailure from '@/components/CatalogFailure.vue';
import LoginDialog from '@/components/LoginDialog.vue';
import NetworkSettings from '@/components/NetworkSettings.vue';
import RenameAccountDialog from '@/components/RenameAccountDialog.vue';
import { compact, percent, ratio, relative, when } from '@/format';
import { useI18n } from '@/i18n';
import { quotaBars, splitBalance } from '@/quota';
import { captureLayout, liftLeaving, playFlip, settle } from '@/ui/flip';
import {
  AppButton,
  AppIcon,
  AppMenu,
  Badge,
  Collapse,
  ConfirmDialog,
  DataList,
  EmptyState,
  ErrorNotice,
  IconButton,
  Meter,
  PageSection,
  ScrollArea,
  SelectField,
  Switch,
  TRANSITIONS,
  TweenNumber,
  icons,
  keepLeavingInPlace,
  useReorder,
  useSnackbar,
  type MenuItem,
} from '@/ui';

/**
 * Everything about one channel on one page: whether it is on, signing in or adding a credential
 * (its one main action), what needs a hand, its accounts with their renewal state, balance and
 * use today, the allowance the station reports, and its own network route. The provider switch
 * and network used to live in Settings; they are here so a channel is managed in one place.
 */
const props = defineProps<{ channel: ChannelView; balances: BalanceReport | undefined; back?: boolean }>();
const { t, locale } = useI18n();
const router = useRouter();
const snackbar = useSnackbar();
const update = useUpdateSettings();
const claim = useClaimCredits();
const refreshNow = useRefreshNow();
const refreshBalances = useRefreshBalances();
const nowMs = useBalancesAge();
const balancesAtText = computed(() => {
  void nowMs.value;
  const at = props.balances?.balances_at ?? 0;
  return at ? relative(at * 1000 - nowMs.value, locale.value) : '';
});
const balancesLine = computed(() => {
  if (props.balances?.balances_stale) return t('channels.balancesStaleNote', { when: balancesAtText.value || '—' });
  return balancesAtText.value ? t('channels.balancesAt', { when: balancesAtText.value }) : t('channels.balancesNever');
});
const remove = useDeleteAccount();
const reorder = useReorderAccounts();
const setEnabled = useSetAccountEnabled();
const c = computed(() => props.channel);

function save(patch: Record<string, unknown>, done = t('common.saved')) {
  update.mutate(patch, { onSuccess: () => snackbar.show(done), onError: (e) => snackbar.error((e as Error).message) });
}
const enabled = computed({
  get: () => c.value.enabled,
  set: (value: boolean) => save({ providers: { [c.value.id]: { enabled: value } } }, value ? t('channels.enabledNow') : t('channels.disabledNow')),
});

// -- accounts ------------------------------------------------------------------ #
const now = () => Date.now();
const balanceOf = (account: string) => props.balances?.rows.find((r) => r.provider === c.value.id && r.account === account);
type AccountState = 'off' | 'consent' | 'login' | 'expired' | 'cooled' | 'failing' | 'ok';
function stateOf(a: ChannelAccount): AccountState {
  if (a.enabled === false) return 'off';
  if (a.plan_authorized === false) return 'consent';
  if (a.needs_login) return 'login';
  if (a.expires_at !== null && a.expires_at !== undefined && a.expires_at <= now()) return 'expired';
  if (a.cooled_reason) return 'cooled';
  if (a.failures > 0 && a.last_error) return 'failing';
  return 'ok';
}
const TONES: Record<AccountState, 'error' | 'warning' | 'primary' | 'neutral'> = { off: 'neutral', consent: 'warning', login: 'warning', expired: 'error', cooled: 'warning', failing: 'warning', ok: 'primary' };
const accounts = computed(() =>
  c.value.accounts.map((a) => {
    const state = stateOf(a);
    if (state === 'off') {
      // A switched-off account is not being asked for anything: showing its
      // old balance, expiry or quota window would read as if it were active.
      return {
        ...a,
        enabled: false,
        state,
        tone: TONES[state],
        line: '',
        quota: [],
        quotaText: [],
        tokens: a.usage_today.input + a.usage_today.output,
        lastUsed: a.last_used_at ? relative(new Date(a.last_used_at).getTime() - now(), locale.value) : '',
        exact: '',
      };
    }
    const balance = balanceOf(a.id);
    const parts: string[] = [];
    if (a.expires_at) parts.push(t(a.expires_at <= now() ? 'channels.expiredAgo' : 'channels.expiresIn', { when: relative(a.expires_at - now(), locale.value) }));
    // The allowance is its own wrapping row (see the template): a narrow page
    // must wrap it, not cut it off. What is left here is the account's state
    // and the reading's provenance, which reads fine on one line.
    const reading = splitBalance(balance, t, when);
    const bars = quotaBars(balance, t, when);
    parts.push(...reading.other);
    if (a.cooled_reason) parts.push(t('channels.cooledFor', { reason: t(`channels.cooled.${a.cooled_reason}`), when: relative(a.cooled_seconds * 1000, locale.value) }));
    // A hold that named one model is not a paused account: the lane still
    // serves every other id, so it is said in those words instead.
    if (a.cooled_models.length) {
      const [first, ...rest] = a.cooled_models;
      const when = relative(a.cooled_seconds * 1000, locale.value);
      parts.push(rest.length
        ? t('channels.cooledModelsMore', { models: first, n: rest.length + 1, when })
        : t('channels.cooledModels', { models: first, when }));
    }
    return {
      ...a,
      state,
      tone: TONES[state],
      line: parts.join(' · '),
      // A window that knows its ceiling draws a level whose colour says how much
      // is left; one that is a bare number stays a line of text.
      quota: bars,
      quotaText: bars.length ? [] : reading.quota,
      tokens: a.usage_today.input + a.usage_today.output,
      lastUsed: a.last_used_at ? relative(new Date(a.last_used_at).getTime() - now(), locale.value) : '',
      exact: a.expires_at ? new Date(a.expires_at).toLocaleString() : '',
    };
  }),
);

/**
 * Drag to reorder, as the reference implementation in Hanafubuki's quick paths does it: the held
 * row is lifted out of the flow and follows the pointer, the rows it passes slide aside (FLIP), and
 * the place it would land in is outlined until it is dropped.
 *
 * The list is the file's order, so the drop saves it: that order decides which account is asked
 * first, and a turn still takes turns across the rest (see the server's pool).
 */
const accountsList = ref<HTMLElement | null>(null);
/**
 * The list element the drag measures against.
 *
 * A template `ref` on a component hands back the component instance, not its root element, and the
 * drag needs the element: `querySelectorAll` on an instance is `undefined`, which threw inside the
 * press handler and left the gesture half-started — the press was swallowed, nothing was lifted.
 * So the ref is bound through a function that unwraps `$el`.
 */
function bindAccountsList(element: unknown): void {
  const root = (element as { $el?: unknown } | null)?.$el;
  accountsList.value = (root instanceof HTMLElement ? root : element instanceof HTMLElement ? element : null);
}
// The order the drag writes into while it runs; the server's order is what it starts from.
const accountRows = ref<typeof accounts.value>([]);

const flipTargets = () => [...(accountsList.value?.querySelectorAll<HTMLElement>('[data-flip]:not([data-lifted])') ?? [])];
const rowElement = (id: string) => accountsList.value?.querySelector<HTMLElement>(`[data-flip="account-${id}"]`) ?? null;
const settlePlaces = () => flipTargets().forEach(settle);
const moveRow = (rows: typeof accountRows.value, from: number, to: number) => {
  const next = [...rows];
  const [moved] = next.splice(from, 1);
  if (moved) next.splice(to, 0, moved);
  return next;
};

const drag = useReorder({
  list: accountsList,
  rows: accountRows,
  flipTargets,
  rowElement,
  settlePlaces,
  reorder: moveRow,
  commit: (next) =>
    reorder.mutate(
      { provider: c.value.id, accounts: next.map((row) => row.id) },
      {
        onSuccess: () => snackbar.show(t('channels.orderSaved')),
        onError: (e) => {
          snackbar.error((e as Error).message);
          // The write was refused, so the list travels back to the order the server still has
          // rather than showing one it does not.
          drag.revert(accounts.value);
        },
      },
    ),
  // A refused write slides the rows back rather than snapping: a rejected drop that jumped would
  // look like a second reorder instead of the undoing of the first.
  revert: (previous) => {
    const before = captureLayout(flipTargets());
    accountRows.value = previous;
    void nextTick(() => playFlip(before, flipTargets()));
  },
});

// Declared after `drag`, because the immediate call below reads it: a `const` is not initialised
// until its own statement has run, and the watcher fired first and threw.
watch(
  accounts,
  (rows) => {
    // A drag in flight owns the order until it is dropped; the server's list is adopted again the
    // moment nothing is held, so a rejected write or another tab's change still lands.
    if (drag.draggingId.value === null) accountRows.value = rows;
  },
  { immediate: true },
);
const accountMenu = (account: ChannelAccount): MenuItem[] => [
  // Renaming is not editing the credential, so it is offered for a sign-in
  // account too — which has no editable credential at all.
  { id: 'rename', label: t('channels.renameAccount'), icon: icons.Tag },
  ...(account.edit_mode === 'config' ? [{ id: 'edit', label: t('channels.editAccount'), icon: icons.Pencil }] : []),
  // Older OAuth providers sometimes stored only an API key, indistinguishable
  // from a pasted key. Keep re-login available for those existing entries too.
  ...(account.edit_mode && c.value.loginable ? [{ id: 'relogin', label: t(account.plan_authorized === false ? 'channels.enablePlan' : 'channels.relogin'), icon: icons.LogIn }] : []),
  ...(account.refreshable && account.enabled !== false ? [{ id: 'refresh', label: t('channels.renewAccount'), icon: icons.RotateCcw }] : []),
  { id: 'forget', label: t('channels.forget'), icon: icons.Trash2, danger: true },
];
const forgetting = ref<string | null>(null);
const renaming = ref<string | null>(null);
/** The account being renamed, so the dialog opens on the label it has now. */
const renamed = computed(() => accounts.value.find((a) => a.id === renaming.value) ?? null);
const confirmOpen = computed({ get: () => forgetting.value !== null, set: (v: boolean) => !v && (forgetting.value = null) });
function onAccountMenu(id: string, account: string) {
  if (id === 'forget') forgetting.value = account;
  else if (id === 'rename') renaming.value = account;
  else if (id === 'edit') { editingAccount.value = account; editing.value = true; }
  else if (id === 'relogin') { loginAccount.value = account; loggingIn.value = true; }
  else if (id === 'refresh') refreshLane();
}
function toggleAccount(account: ChannelAccount, enabled: boolean) {
  setEnabled.mutate(
    { provider: c.value.id, account: account.id, enabled },
    { onError: (e: Error) => snackbar.error(e.message) },
  );
}
function doForget() {
  const account = forgetting.value;
  if (!account) return;
  remove.mutate(
    { provider: c.value.id, account },
    {
      onSuccess: () => {
        forgetting.value = null;
        snackbar.show(t('channels.accountRemoved'));
      },
      onError: (e) => snackbar.error((e as Error).message),
    },
  );
}

// -- actions ------------------------------------------------------------------- #
function act(mutation: { mutate: (v: never, opts: Record<string, unknown>) => void }, value: unknown, done: string) {
  mutation.mutate(value as never, { onSuccess: () => snackbar.show(done), onError: (e: Error) => snackbar.error(e.message) });
}

/**
 * Renew this lane's credentials and re-read its balances in one round: the two
 * answers an operator opens this page to get current. Only this lane is asked,
 * so the button does not spend every other station's quota.
 */
const refreshing = computed(() => refreshNow.isPending.value || refreshBalances.isPending.value);
function refreshLane() {
  refreshNow.mutate(c.value.id as never, {
    onSettled: () =>
      refreshBalances.mutate(c.value.id, {
        onSuccess: () => snackbar.show(t('channels.refreshedAll')),
        onError: (e) => snackbar.error((e as Error).message),
      }),
  });
}
const adding = ref(false);
const loggingIn = ref(false);
const loginAccount = ref<string>();
const editing = ref(false);
const editingAccount = ref('');
const hasAccounts = computed(() => c.value.accounts.length > 0);
const more = computed<MenuItem[]>(() => [
  ...(hasAccounts.value ? [{ id: 'refresh', label: t('channels.refreshNow'), icon: icons.RotateCcw }, { id: 'claim', label: t('channels.claimNow'), icon: icons.CalendarCheck }] : []),
  { id: 'usage', label: t('channels.openUsage'), icon: icons.BarChart3 },
]);
function onMore(id: string) {
  if (id === 'refresh') refreshLane();
  else if (id === 'claim') act(claim, c.value.id, t('channels.claimStarted'));
  else if (id === 'usage') void router.push('/usage');
}

// -- what needs a hand ------------------------------------------------------------ #
const problems = computed(() => {
  const out: string[] = [];
  const login = accounts.value.filter((a) => a.state === 'login').length;
  const expired = accounts.value.filter((a) => a.state === 'expired').length;
  const cooled = accounts.value.filter((a) => a.state === 'cooled').length;
  if (login) out.push(t('channels.needsLogin', { n: login }));
  if (expired) out.push(t('channels.expired', { n: expired }));
  if (cooled) out.push(t('channels.cooledCount', { n: cooled }));
  const q = c.value.quota;
  if (q?.counters.rate_limited) out.push(t('channels.quotaLimited', { n: q.counters.rate_limited }));
  if (q?.counters.quota_header_drift) out.push(t('channels.quotaDrift', { n: q.counters.quota_header_drift }));
  if (q && q.percent !== null && q.percent !== undefined && q.percent <= 10) out.push(t('channels.quotaLow', { pct: q.percent }));
  return out;
});
const failures = computed(() => c.value.diagnostics.filter((d) => d.kind !== 'ok'));

// -- allowance ------------------------------------------------------------------ #
const quota = computed(() => c.value.quota);
const quotaTone = computed(() => {
  const p = quota.value?.percent;
  return p === null || p === undefined ? 'primary' : p <= 10 ? 'error' : p <= 25 ? 'warning' : 'primary';
});

// -- today ------------------------------------------------------------------- #
const today = computed(() => c.value.usage_today);
</script>

<template>
  <div class="detail">
    <header class="head">
      <IconButton v-if="back" :icon="icons.ArrowLeft" :label="t('channels.backToList')" @click="router.push('/channels')" />
      <div class="titles">
        <h2 class="type-headline-small name">{{ c.display_name }}</h2>
        <span class="type-body-small muted mono">{{ c.id }}</span>
      </div>
      <Switch v-model="enabled" inline :label="t('common.enabled')" />
    </header>
    <div class="actions">
      <!-- ``credential_kind`` is the server's single answer for how this lane is
           entered (see provider_capabilities); the page does not re-derive it
           from two booleans, which is how the two used to disagree. -->
      <AppButton v-if="c.loginable" variant="filled" :icon="icons.LogIn" @click="loginAccount = undefined; loggingIn = true">{{ t('channels.login') }}</AppButton>
      <!-- A lane that takes both kinds of credential offers both here, as two
           equal ways in. A station reached by an API key behind a sign-in used
           to be a second-level menu item, which read as "you cannot do that". -->
      <AppButton v-if="c.addable" :variant="c.credential_kind === 'both' ? 'tonal' : 'filled'" :icon="icons.KeyRound" @click="adding = true">{{ t('channels.addKeyButton') }}</AppButton>
      <AppButton v-if="hasAccounts" variant="tonal" :icon="icons.RotateCcw" :loading="refreshing" @click="refreshLane">{{ t('channels.refreshNow') }}</AppButton>
      <AppMenu :items="more" @select="onMore">
        <template #default="{ toggle }"><IconButton :icon="icons.MoreVertical" :label="t('common.more')" @click="toggle" /></template>
      </AppMenu>
    </div>

    <Collapse :show="problems.length > 0">
      <div class="banner" role="status">
        <AppIcon :icon="icons.AlertTriangle" :size="20" class="banner-icon" />
        <ul class="type-body-medium">
          <li v-for="p in problems" :key="p">{{ p }}</li>
        </ul>
      </div>
    </Collapse>

    <PageSection :title="t('channels.accounts')" :subtitle="t('channels.accountCount', { n: c.accounts.length })" :icon="icons.Users">
      <p v-if="c.accounts.length" class="type-body-small muted balances-line" role="status">{{ balancesLine }}</p>
      <EmptyState v-if="!accounts.length" :icon="icons.KeyRound" :title="t('channels.noAccounts')" :text="c.keyless ? t('channels.keylessHint') : c.loginable && c.addable ? t('channels.signInOrKeyHint') : c.loginable ? t('channels.signInHint') : t('channels.addHint')" />
      <ScrollArea v-else :label="t('channels.accounts')" max-height="min(var(--app-height-list), 420px)">
        <TransitionGroup
          :ref="bindAccountsList"
          :name="TRANSITIONS.list"
          tag="ul"
          class="accounts"
          move-class="accounts-moved"
          @before-leave="liftLeaving"
          v-bind="keepLeavingInPlace"
        >
          <!--
            Where the held row would land. It is drawn behind the list rather than by moving a row
            aside, because the place it marks is the one the held row has already been given — the
            row is simply out under the pointer instead of sitting in it.
          -->
          <li
            v-if="drag.dropSlot.value"
            key="drop-slot"
            class="drop-slot"
            aria-hidden="true"
            :style="{
              width: `${drag.dropSlot.value.width}px`,
              height: `${drag.dropSlot.value.height}px`,
              transform: `translate(${drag.dropSlot.value.x}px, ${drag.dropSlot.value.y}px)`,
            }"
          />
          <li
            v-for="a in accountRows"
            :key="a.id"
            class="account"
            :class="{ dragging: drag.draggingId.value === a.id, settling: drag.settlingId.value === a.id }"
            :data-flip="`account-${a.id}`"
          >
            <button
              type="button"
              class="grip"
              :aria-label="t('channels.reorderAccount', { id: a.id })"
              :title="t('channels.reorderHint')"
              :disabled="accountRows.length < 2"
              @pointerdown="drag.start(a.id, $event)"
            >
              <AppIcon :icon="icons.GripVertical" :size="18" />
            </button>
            <span class="state-dot" :class="a.tone" aria-hidden="true" />
            <div class="account-text">
              <!-- A name the operator gave, with the id beside it: the id is what
                   the config and every balance row key on, so it stays visible
                   rather than being replaced by the label. -->
              <span class="type-body-large id" :title="a.name || a.id">{{ a.name || a.id }}</span>
              <span v-if="a.name" class="type-label-small muted mono account-id" :title="a.id">{{ a.id }}</span>
              <!-- The allowance is what an operator opens this page for, and it
                   used to be the tail of one nowrap line: with two windows and a
                   plan it was cut to an ellipsis and read as "no balance". The
                   windows are their own wrapping row, so a narrow page wraps
                   them onto more lines rather than losing them. -->
              <ul v-if="a.quota.length" class="quota-bars">
                <li v-for="bar in a.quota" :key="bar.key" class="quota-bar">
                  <span class="type-label-small quota-name">{{ bar.label }}</span>
                  <Meter :value="bar.level" :tone="bar.tone" :label="bar.detail" :height="6" class="quota-meter" />
                  <span class="type-body-small muted quota-detail">{{ bar.detail }}</span>
                </li>
              </ul>
              <ul v-else-if="a.quotaText.length" class="quota-chips">
                <li v-for="chip in a.quotaText" :key="chip" class="type-body-small quota-chip">{{ chip }}</li>
              </ul>
              <span v-if="a.line" class="type-body-small muted line" :title="a.exact">{{ a.line }}</span>
              <ErrorNotice v-if="a.state === 'failing'" :message="a.last_error" compact announcement="off" />
            </div>
            <div class="account-usage">
              <span class="type-label-large num">{{ compact(a.tokens) }}</span>
              <span class="type-body-small muted">{{ a.lastUsed ? t('channels.lastUsed', { when: a.lastUsed }) : t('channels.tokensToday') }}</span>
            </div>
            <div class="account-state-group">
              <Badge :tone="a.tone" :value="t(`channels.accountStates.${a.state}`)" class="account-state" />
              <Switch
                inline
                :model-value="a.enabled !== false"
                :label="t('channels.accountSwitchLabel', { id: a.id })"
                class="account-switch"
                @update:model-value="toggleAccount(a, $event)"
              />
            </div>
            <AppMenu :items="accountMenu(a)" class="account-menu" @select="onAccountMenu($event, a.id)">
              <template #default="{ toggle }"><IconButton :icon="icons.MoreVertical" :label="t('channels.accountActions', { id: a.id })" @click="toggle" /></template>
            </AppMenu>
          </li>
        </TransitionGroup>
      </ScrollArea>
    </PageSection>

    <PageSection :title="t('channels.today')" :icon="icons.BarChart3">
      <dl class="today">
        <div><dt class="type-label-medium muted">{{ t('usage.tokens') }}</dt><dd class="type-title-large"><TweenNumber :value="today.input + today.output" :format="compact" /></dd></div>
        <div><dt class="type-label-medium muted">{{ t('usage.calls') }}</dt><dd class="type-title-large"><TweenNumber :value="today.calls" :format="compact" /></dd></div>
        <div><dt class="type-label-medium muted">{{ t('usage.cacheHit') }}</dt><dd class="type-title-large">{{ percent(ratio(today.cache_read, today.input)) }}</dd></div>
        <div><dt class="type-label-medium muted">{{ t('usage.failed') }}</dt><dd class="type-title-large"><TweenNumber :value="today.failed" :format="compact" /></dd></div>
      </dl>
    </PageSection>

    <PageSection v-if="quota" :title="t('channels.allowance')" :subtitle="quota.stale ? t('channels.allowanceStale') : t('channels.allowanceHint')" :icon="icons.Gauge">
      <div v-if="quota.percent !== null && quota.percent !== undefined" class="quota">
        <Meter :value="quota.percent / 100" :tone="quotaTone" :label="t('channels.quota', { pct: quota.percent })" :height="8" />
        <span class="type-label-large num">{{ quota.percent }}%</span>
      </div>
      <DataList
        :rows="[
          { label: t('channels.remaining'), value: quota.remaining !== null && quota.remaining !== undefined ? `${compact(quota.remaining)}${quota.limit ? ` / ${compact(quota.limit)}` : ''}` : null },
          { label: t('channels.quotaSource'), value: quota.source || null, mono: true },
          { label: t('channels.updated'), value: quota.updated_at ? relative(quota.updated_at * 1000 - nowMs, locale) : null },
          { label: t('channels.responses'), value: quota.counters.responses },
          { label: t('channels.rateLimited'), value: quota.counters.rate_limited },
          { label: t('channels.authFailures'), value: quota.counters.auth_failures },
          { label: t('channels.serverErrors'), value: quota.counters.server_errors },
        ]"
      />
    </PageSection>

    <PageSection v-if="c.recent_checkins.length" :title="t('channels.recentCheckins')" :subtitle="t('channels.recentCheckinsHint')" :icon="icons.CalendarCheck">
      <ul class="checkins">
        <li v-for="k in c.recent_checkins" :key="`${k.at}${k.account}`" class="checkin">
          <Badge :tone="k.ok ? 'primary' : 'error'" :value="k.ok ? t('channels.checkinOk') : t('channels.checkinFailed')" />
          <div class="checkin-text">
            <span class="type-body-medium mono id" :title="k.account">{{ k.account || '—' }}</span>
            <ErrorNotice v-if="!k.ok && k.message" :message="k.message" compact announcement="off" />
            <span v-else-if="k.message" class="type-body-small muted line" :title="k.message">{{ k.message }}</span>
          </div>
          <span v-if="k.credits" class="type-label-large num">+{{ compact(k.credits) }}</span>
          <time class="type-body-small muted" :datetime="k.at" :title="when(k.at)">{{ relative(Date.parse(k.at) - Date.now(), locale) }}</time>
        </li>
      </ul>
    </PageSection>

    <PageSection :title="t('network.title')" :subtitle="t('channels.networkHint')" :icon="icons.Network">
      <NetworkSettings :value="c.network" provider @save="save({ providers: { [c.id]: { options: { network: $event } } } })" />
      <SelectField
        v-if="c.id === 'cline'"
        :model-value="c.client_profile ?? 'sdk'"
        :label="t('network.clineProfile')"
        :options="[{ value: 'sdk', label: t('network.deviceLogin') }, { value: 'extension', label: t('network.browserLogin') }]"
        @update:model-value="save({ providers: { cline: { options: { client_profile: $event } } } })"
      />
      <ul v-if="failures.length" class="diagnostics">
        <li v-for="d in failures" :key="d.operation">
          <CatalogFailure v-if="d.operation === 'catalog'" :title="t(`network.operations.${d.operation}`)" :kind="d.kind" :status="d.status" :host="d.host" announcement="off">
            <template #meta><span :title="d.route">{{ relative(d.at * 1000 - Date.now(), locale) }}</span></template>
          </CatalogFailure>
          <ErrorNotice v-else :title="t(`network.operations.${d.operation}`)" :message="[t(`network.errors.${d.kind}`), d.status ? `HTTP ${d.status}` : '', d.host].filter(Boolean).join(' · ')" announcement="off">
            <template #meta><span :title="d.route">{{ relative(d.at * 1000 - Date.now(), locale) }}</span></template>
          </ErrorNotice>
        </li>
      </ul>
    </PageSection>

    <AddAccountDialog v-model:open="adding" :provider="c.id" :name="c.display_name" />
    <EditAccountDialog v-model:open="editing" :provider="c.id" :account-id="editingAccount" />
    <RenameAccountDialog
      v-if="renamed"
      :open="renaming !== null"
      :provider="c.id"
      :account="renamed.id"
      :name="renamed.name"
      :id="renamed.id"
      @update:open="(value: boolean) => { if (!value) renaming = null; }"
    />
    <LoginDialog v-model:open="loggingIn" :provider="c.id" :name="c.display_name" :account-id="loginAccount" />
    <ConfirmDialog
      v-model:open="confirmOpen"
      :title="t('channels.forgetTitle')"
      :message="t('channels.forgetMessage', { id: forgetting ?? '' })"
      :confirm-label="t('channels.forget')"
      :cancel-label="t('common.cancel')"
      danger
      :loading="remove.isPending.value"
      @confirm="doForget"
    />
  </div>
</template>

<style scoped>
.detail { display: flex; flex-direction: column; gap: var(--app-space-4); min-width: 0; }
.head { display: flex; align-items: center; gap: var(--app-space-3); min-width: 0; }
.titles { display: flex; flex-direction: column; flex: 1; min-width: 0; }
.name { margin: 0; overflow-wrap: anywhere; }
.actions { display: flex; align-items: center; flex-wrap: wrap; gap: var(--app-space-2); }
.banner {
  display: flex; align-items: flex-start; gap: var(--app-space-3); padding: var(--app-space-3) var(--app-space-4);
  border-radius: var(--md-sys-shape-corner-medium); background: var(--md-sys-color-tertiary-container); color: var(--md-sys-color-on-tertiary-container);
}
.banner-icon { flex: none; margin-top: 2px; }
.banner ul { display: flex; flex-direction: column; gap: var(--app-space-1); margin: 0; padding: 0; list-style: none; }
.accounts { position: relative; display: flex; flex-direction: column; gap: var(--app-space-1); margin: 0; padding: 0; list-style: none; }
.accounts-moved { transition: none; }
.drop-slot {
  position: absolute; top: 0; left: 0; z-index: 0; pointer-events: none;
  border: 1px dashed var(--md-sys-color-primary); border-radius: var(--md-sys-shape-corner-medium);
  background: var(--md-sys-color-primary-container);
}
.account {
  /* Three zones: what holds it (grip, dot), what it says (id, allowance, state),
     and what it costs (today's tokens, the badge, the menu). Each is a column of
     the grid, so a narrow page moves whole zones rather than letting one drift
     out of alignment — which is what the flex row did at portrait widths. */
  display: grid; grid-template-columns: auto auto minmax(0, 1fr) auto auto auto; align-items: center;
  column-gap: var(--app-space-3); row-gap: var(--app-space-1); min-height: 64px; padding: var(--app-space-2) var(--app-space-2) var(--app-space-2) var(--app-space-4);
  border-radius: var(--md-sys-shape-corner-medium); background: var(--md-sys-color-surface-container);
}
.account.dragging { z-index: 2; background: var(--md-sys-color-surface-container-high); box-shadow: var(--md-sys-elevation-level2, 0 2px 6px rgb(0 0 0 / 0.2)); }
/* Still above the rows it is crossing, but already letting go of the lift. */
.account.settling { z-index: 2; }
.grip {
  display: grid; place-items: center; flex: none; width: 28px; height: 40px; margin-inline-start: calc(var(--app-space-2) * -1);
  border: none; border-radius: var(--md-sys-shape-corner-small); background: transparent; color: var(--md-sys-color-on-surface-variant);
  cursor: grab; touch-action: none;
}
.grip:hover { background: var(--md-sys-color-surface-container-highest); }
.grip:disabled { cursor: default; opacity: 0.4; }
.grip:active { cursor: grabbing; }
.state-dot { flex: none; width: 8px; height: 8px; border-radius: 50%; background: var(--md-sys-color-primary); }
.state-dot.warning { background: var(--md-sys-color-tertiary); }
.state-dot.error { background: var(--md-sys-color-error); }
.account-text { display: flex; flex-direction: column; flex: 1; min-width: 0; }
.id, .line { min-width: 0; overflow: hidden; text-overflow: ellipsis; white-space: nowrap; }
/* The allowance wraps instead of being cut: a plan reports two windows at once,
   and "5h: 0% used, weekly: 100% used" does not fit one nowrap line on a narrow
   page. Each window is its own chip so a wrap happens between numbers, never
   inside one. */
.balances-line { margin: 0 0 var(--app-space-2); }
.quota-chips { display: flex; flex-wrap: wrap; gap: var(--app-space-1); margin: 0; padding: 0; list-style: none; min-width: 0; }
/* A bar per window, each on its own row: name, level, words. The level takes
   whatever room is left, so the same row reads on a wide page and wraps its
   words under the bar on a narrow one. */
.quota-bars { display: flex; flex-direction: column; gap: var(--app-space-1); margin: 0; padding: 0; list-style: none; min-width: 0; width: 100%; }
.quota-bar { display: grid; grid-template-columns: auto minmax(48px, 1fr) auto; align-items: center; gap: var(--app-space-2); min-width: 0; }
.quota-name { white-space: nowrap; color: var(--md-sys-color-on-surface-variant); }
.quota-meter { min-width: 0; }
.quota-detail { white-space: nowrap; font-variant-numeric: tabular-nums; }
/* Too narrow for three columns: the words go under the bar, which keeps its own row. */
@media (max-width: 520px) {
  .quota-bar { grid-template-columns: auto 1fr; }
  .quota-detail { grid-column: 1 / -1; }
}
.quota-chip {
  padding: 0 var(--app-space-2); border-radius: var(--md-sys-shape-corner-small);
  background: var(--md-sys-color-surface-container-highest); color: var(--md-sys-color-on-surface-variant);
  white-space: nowrap; font-variant-numeric: tabular-nums;
}
.account-usage { display: flex; flex-direction: column; align-items: flex-end; text-align: end; }
.account-state-group { display: flex; flex-direction: column; align-items: flex-end; gap: var(--app-space-1); }
/* The badge already says Ready or Off in words; the switch is the control, so
   its text label is only its accessible name and the pill sits tight. */
.account-state-group .account-switch :deep(.switch-row) { min-height: 32px; padding: 0; }
.account-state-group .account-switch :deep(.switch-row .text) { display: none; }
/* A narrow page has three fixed-width things on this row (the token count, the
   state badge, the actions menu) beside the text. Letting the text keep a
   sensible minimum and the row wrap is what keeps the allowance visible when
   the page is too narrow to hold everything on one line. */
/* Narrow: the text column takes the whole second row and the token count joins
   the controls on the first — nothing is squeezed out of line, and the allowance
   keeps the full width it needs to wrap into. */
@media (max-width: 720px) {
  .account {
    grid-template-columns: auto auto minmax(0, 1fr) auto auto;
    grid-template-areas: "grip dot usage badge menu" "text text text text text";
    align-items: center;
  }
  .grip { grid-area: grip; }
  .state-dot { grid-area: dot; }
  .account-text { grid-area: text; }
  .account-usage { grid-area: usage; align-items: flex-end; }
  .account-state { grid-area: badge; justify-self: end; }
  .account-menu { grid-area: menu; justify-self: end; }
}
/* Portrait on a phone: the count is the first thing to go, it is the least
   interesting number beside an allowance that has run out. */
@media (max-width: 480px) {
  .account {
    grid-template-columns: auto auto minmax(0, 1fr) auto;
    grid-template-areas: "grip dot badge menu" "text text text text";
  }
  .account-usage { display: none; }
}
.checkins { display: flex; flex-direction: column; gap: var(--app-space-2); margin: 0; padding: 0; list-style: none; }
.checkin { display: flex; align-items: center; gap: var(--app-space-3); min-width: 0; }
.checkin-text { display: flex; flex-direction: column; flex: 1; min-width: 0; }
.checkin-text .id, .checkin-text .line { min-width: 0; overflow: hidden; text-overflow: ellipsis; white-space: nowrap; }
.today { display: grid; grid-template-columns: repeat(auto-fit, minmax(120px, 1fr)); gap: var(--app-space-3); margin: 0; }
.today div { display: flex; flex-direction: column; min-width: 0; }
.today dd { margin: 0; }
.quota { display: grid; grid-template-columns: minmax(0, 1fr) auto; align-items: center; gap: var(--app-space-3); }
.diagnostics { display: flex; flex-direction: column; gap: var(--app-space-1); margin: 0; padding: 0; list-style: none; }
@container app-content (max-width: 599px) {
  .account-usage { display: none; }
}
</style>
