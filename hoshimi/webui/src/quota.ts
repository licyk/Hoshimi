import { whole } from '@/format';
import type { BalanceReport } from '@/api/queries/channels';

/** One account's row of a balance report, as the API returns it. */
export type BalanceRow = BalanceReport['rows'][number];

/** The page's translator: a key and its parameters, as `useI18n().t` gives it. */
export type Translate = (key: string, params?: Record<string, string | number>) => string;
/** When a window renews, as the reader's own words for an ISO instant. */
export type ResetWhen = (iso: string) => string;

/**
 * What one account's balance says, as the lines the channel page shows beside it.
 *
 * A station that sells credit gives one number, and that leads. A station that
 * sells a subscription gives windows: some as counts (so many requests left of
 * so many), some — Zhipu's Coding Plan — only as a *percentage used*. A
 * percentage is never turned into a count here: the station did not say how
 * big the window is, and a number made from one would be a guess wearing a
 * unit. A row that says nothing at all says that instead, because an empty
 * space reads as "no credits", which is a different claim.
 */
export function balanceLines(row: BalanceRow | null | undefined, t: Translate, when: ResetWhen): string[] {
  if (!row) return [t('channels.balanceUnknown')];
  const lines: string[] = [];
  const has = (value: number | null | undefined): value is number => value !== null && value !== undefined;
  if (has(row.available)) lines.push(t('channels.balance', { n: whole(row.available), unit: t(`channels.units.${row.unit}`) }));
  for (const window of row.windows ?? []) {
    if (has(window.remaining)) {
      lines.push(t('channels.quotaWindow', { name: window.name, n: whole(window.remaining), total: has(window.total) ? ` / ${whole(window.total)}` : '', unit: t(`channels.units.${window.unit}`) }));
    } else if (has(window.percent_used)) {
      const pct = Math.round(window.percent_used);
      lines.push(window.resets_at ? t('channels.quotaWindowPercentReset', { name: window.name, pct, when: when(window.resets_at) }) : t('channels.quotaWindowPercent', { name: window.name, pct }));
    }
  }
  if (row.plan) lines.push(t('channels.plan', { plan: row.plan }));
  if (row.source && row.source !== 'native') lines.push(t('channels.quotaSource', { source: t(`channels.quotaSources.${row.source}`) }));
  // The station was asked and answered with a refusal, a failure, an unreadable
  // body: that is a row with a reason on it.
  if (!lines.length && row.message) lines.push(row.message);
  if (!lines.length) lines.push(t('channels.balanceUnknown'));
  return lines;
}
