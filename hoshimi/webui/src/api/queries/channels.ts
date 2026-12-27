import { useMutation, useQuery, useQueryClient } from '@tanstack/vue-query';
import { onBeforeUnmount, onMounted, ref, watch } from 'vue';
import { api, unwrap } from '@/api/client';
import { keys } from '@/api/queries/keys';
import type { components } from '@/api/schema';

type BalanceReport = components['schemas']['BalanceReport'];
type ClaimReport = components['schemas']['ClaimReport'];
type RefreshReport = components['schemas']['RefreshReport'];
type LoginSession = components['schemas']['LoginSessionView'];
export type PassiveQuota = components['schemas']['PassiveQuota'];

/**
 * Every channel with its accounts, their renewal state, allowance, network and today's usage, in
 * one answer the server builds without asking any station. Balances need a round trip to the
 * stations, so they stay a query of their own (``useBalances``), joined in by account.
 */
export const useChannels = () =>
  useQuery({
    queryKey: keys.channels,
    queryFn: () => unwrap(api.GET('/api/v1/channels')),
    // A renewal round the timer runs, and passive quota read off answers, show up as they settle.
    refetchInterval: 30_000,
  });

/**
 * Remaining balance (or quota window) per account; a lane without an endpoint is skipped.
 *
 * The server keeps this warm on its own timer and answers from that snapshot, so refetching costs
 * this gateway nothing upstream — which is what lets the page keep it current on a timer of its own
 * and stay honest about a number that went stale while nothing was watching.
 */
export const useBalances = () =>
  useQuery({
    queryKey: keys.balances,
    queryFn: () => unwrap(api.GET('/api/v1/credits')),
    // Cheap local read of the server's snapshot: pick up what its five-minute timer writes.
    refetchInterval: (query) => (query.state.data?.balances_stale ? 60_000 : 30_000),
  });

/** Least time between two on-demand balance rounds the page asks for on its own. */
const AUTO_REFRESH_MIN_GAP_MS = 60_000;

/**
 * Keep the balances on screen fresh while someone is watching them.
 *
 * The gateway keeps them warm on its own timer and answers GET /credits from that snapshot.
 * While this page is open, though, an operator expects an out-of-date number to mean a new
 * reading is on its way, not another read of the same old snapshot: so an empty snapshot or
 * a stale one asks POST /credits/refresh on the reader's behalf (at most once a minute), and
 * local GET /credits polls in between to pick up what the server's timer writes.
 */
export function useEnsureBalances() {
  const qc = useQueryClient();
  const balances = useBalances();
  const refresh = useRefreshBalances();
  let lastAskedAt = 0;
  let inFlight = false;
  watch(
    () => balances.data.value,
    (data) => {
      if (!data) return;
      const stale = data.balances_stale || data.balances_at <= 0;
      if (!stale || inFlight || refresh.isPending.value) return;
      if (Date.now() - lastAskedAt < AUTO_REFRESH_MIN_GAP_MS) return;
      inFlight = true;
      lastAskedAt = Date.now();
      refresh.mutate(null, {
        onSettled: () => {
          inFlight = false;
          void qc.invalidateQueries({ queryKey: keys.balances });
        },
      });
    },
    { immediate: true },
  );
  return balances;
}

/** The balances' read time as a string that ages while the page stays open. */
export function useBalancesAge(tickMs = 30_000) {
  const nowMs = ref(Date.now());
  let timer: ReturnType<typeof setInterval> | undefined;
  const stop = () => {
    if (timer !== undefined) clearInterval(timer);
    timer = undefined;
  };
  onMounted(() => {
    stop();
    timer = setInterval(() => {
      nowMs.value = Date.now();
    }, tickMs);
  });
  onBeforeUnmount(stop);
  return nowMs;
}

/** Ask the stations what each account still has, now; one lane, or every lane. */
export function useRefreshBalances() {
  const qc = useQueryClient();
  return useMutation({
    mutationFn: (provider: string | null) => unwrap(api.POST('/api/v1/credits/refresh', { body: provider ? { provider } : {} })),
    onSuccess: () => {
      qc.invalidateQueries({ queryKey: keys.balances });
      qc.invalidateQueries({ queryKey: keys.channels });
    },
  });
}

/** Per-account token state: which lane has run out of renewal and needs a human. */
export const useRefreshStatus = () =>
  useQuery({
    queryKey: keys.refresh,
    queryFn: () => unwrap(api.GET('/api/v1/refresh')),
    // A renewal round that the timer is running shows up as it settles.
    refetchInterval: (query) => (query.state.data?.auto_refresh ? 30_000 : false),
  });

/** Stations that offer an interactive login through this gateway. */
export const useLoginProviders = () => useQuery({ queryKey: keys.loginProviders, queryFn: () => unwrap(api.GET('/api/v1/login/providers')), staleTime: Infinity });

/** The stations an `agg` account may name instead of a URL. A published table, so never refetched. */
export const useStations = () => useQuery({ queryKey: keys.stations, queryFn: () => unwrap(api.GET('/api/v1/stations')), staleTime: Infinity });
export const useProviderForms = () => useQuery({ queryKey: keys.providerForms, queryFn: () => unwrap(api.GET('/api/v1/provider-forms')), staleTime: Infinity });

export function useClaimCredits() {
  const qc = useQueryClient();
  return useMutation({
    mutationFn: (provider: string | null) => unwrap(api.POST('/api/v1/credits/claim', { body: provider ? { provider } : {} })),
    onSuccess: () => {
      qc.invalidateQueries({ queryKey: keys.balances });
      qc.invalidateQueries({ queryKey: keys.channels });
    },
  });
}

export function useRefreshNow() {
  const qc = useQueryClient();
  return useMutation({
    // `force` is part of the request shape; an on-demand round keeps the same window the timer uses.
    mutationFn: (provider: string | null) => unwrap(api.POST('/api/v1/refresh', { body: { force: false, ...(provider ? { provider } : {}) } })),
    onSuccess: () => {
      qc.invalidateQueries({ queryKey: keys.refresh });
      qc.invalidateQueries({ queryKey: keys.providers });
      qc.invalidateQueries({ queryKey: keys.channels });
    },
  });
}

export function useDeleteAccount() {
  const qc = useQueryClient();
  return useMutation({
    mutationFn: ({ provider, account }: { provider: string; account: string }) =>
      unwrap(api.DELETE('/api/v1/providers/{provider_id}/accounts/{account_id}', { params: { path: { provider_id: provider, account_id: account } } })),
    onSuccess: () => {
      qc.invalidateQueries({ queryKey: keys.providers });
      qc.invalidateQueries({ queryKey: keys.channels });
      qc.invalidateQueries({ queryKey: keys.refresh });
      qc.invalidateQueries({ queryKey: keys.balances });
      qc.invalidateQueries({ queryKey: keys.catalog });
    },
  });
}

/**
 * Give one account a name, or clear it.
 *
 * A label only: the id, the credential and every balance row stay where they
 * were, which is why this works for a sign-in account too.
 */
export function useRenameAccount() {
  const qc = useQueryClient();
  return useMutation({
    mutationFn: ({ provider, account, name }: { provider: string; account: string; name: string }) =>
      unwrap(api.PATCH('/api/v1/providers/{provider_id}/accounts/{account_id}/name', { params: { path: { provider_id: provider, account_id: account } }, body: { name } })),
    onSuccess: () => {
      qc.invalidateQueries({ queryKey: keys.channels });
      qc.invalidateQueries({ queryKey: keys.providers });
    },
  });
}

/**
 * Switch one account on or off. The only door onto an account's `enabled` flag:
 * the server writes config.json and flips the running pool in place, so its
 * renewal and cooling memory is not rebuilt away.
 */
export function useSetAccountEnabled() {
  const qc = useQueryClient();
  return useMutation({
    mutationFn: ({ provider, account, enabled }: { provider: string; account: string; enabled: boolean }) =>
      unwrap(
        api.PATCH('/api/v1/providers/{provider_id}/accounts/{account_id}/enabled', {
          params: { path: { provider_id: provider, account_id: account } },
          body: { enabled },
        }),
      ),
    onSuccess: () => {
      qc.invalidateQueries({ queryKey: keys.channels });
      qc.invalidateQueries({ queryKey: keys.providers });
      qc.invalidateQueries({ queryKey: keys.catalog });
      qc.invalidateQueries({ queryKey: keys.refresh });
      qc.invalidateQueries({ queryKey: keys.balances });
      qc.invalidateQueries({ queryKey: keys.settings });
    },
  });
}

/**
 * Save the order a lane's accounts are tried in. The server writes it to the config file and
 * rebuilds the pool, so the order survives a restart rather than only this page.
 */
export function useReorderAccounts() {
  const qc = useQueryClient();
  return useMutation({
    mutationFn: ({ provider, accounts }: { provider: string; accounts: string[] }) =>
      unwrap(api.PUT('/api/v1/providers/{provider_id}/account-order', { params: { path: { provider_id: provider } }, body: { accounts } })),
    onSuccess: () => {
      qc.invalidateQueries({ queryKey: keys.channels });
      qc.invalidateQueries({ queryKey: keys.providers });
      qc.invalidateQueries({ queryKey: keys.settings });
    },
  });
}

/** Append one credential to a lane: the config file and the running pool move together. */
export function useAddAccount() {
  const qc = useQueryClient();
  return useMutation({
    mutationFn: ({ provider, account }: { provider: string; account: Record<string, unknown> }) =>
      unwrap(api.POST('/api/v1/providers/{provider_id}/accounts', { params: { path: { provider_id: provider } }, body: { account } })),
    onSuccess: () => {
      qc.invalidateQueries({ queryKey: keys.providers });
      qc.invalidateQueries({ queryKey: keys.channels });
      qc.invalidateQueries({ queryKey: keys.settings });
      qc.invalidateQueries({ queryKey: keys.catalog });
    },
  });
}

/** Load secrets on demand, outside the shared query cache. */
export const getAccount = (provider: string, account: string) =>
  unwrap(api.GET('/api/v1/providers/{provider_id}/accounts/{account_id}', { params: { path: { provider_id: provider, account_id: account } } }));

export function useUpdateAccount() {
  const done = useLoginDone();
  return useMutation({
    mutationFn: ({ provider, id, account }: { provider: string; id: string; account: Record<string, unknown> }) =>
      unwrap(api.PUT('/api/v1/providers/{provider_id}/accounts/{account_id}', { params: { path: { provider_id: provider, account_id: id } }, body: { account } })),
    onSuccess: done,
    gcTime: 0,
  });
}

/** Begin a login: the session carries the station's browser URL as soon as it issues one. */
export const startLogin = (provider: string, accountId?: string) => unwrap(api.POST('/api/v1/login/start', { body: { provider, ...(accountId ? { account_id: accountId } : {}) } }));

/** One login session's current state; the caller polls it while ``status`` is pending. */
export const pollLogin = (sessionId: string) => unwrap(api.GET('/api/v1/login/poll', { params: { query: { session_id: sessionId } } }));
export const submitLoginInput = (sessionId: string, value: string) => unwrap(api.POST('/api/v1/login/input', { body: { session_id: sessionId, value } }));
export const cancelLogin = (sessionId: string) => unwrap(api.POST('/api/v1/login/cancel', { params: { query: { session_id: sessionId } } }));

/** After a login lands, the account list and its state have all moved. */
export function useLoginDone() {
  const qc = useQueryClient();
  return () => {
    qc.invalidateQueries({ queryKey: keys.providers });
    qc.invalidateQueries({ queryKey: keys.channels });
    qc.invalidateQueries({ queryKey: keys.refresh });
    qc.invalidateQueries({ queryKey: keys.balances });
    qc.invalidateQueries({ queryKey: keys.catalog });
    qc.invalidateQueries({ queryKey: keys.settings });
  };
}

export type { BalanceReport, ClaimReport, LoginSession, RefreshReport };
