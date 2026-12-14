import { whole } from '@/format';
import type { BalanceReport } from '@/api/queries/channels';

/** One account's row of a balance report, as the API returns it. */
export type BalanceRow = BalanceReport['rows'][number];

/** The page's translator: a key and its parameters, as `useI18n().t` gives it. */
export type Translate = (key: string, params?: Record<string, string | number>) => string;
/** When a window renews, as the reader's own words for an ISO instant. */
export type ResetWhen = (iso: string) => string;

/** The parts of a window that decide how full it is and how alarming that is. */
export interface QuotaWindowParts {
  name?: string;
  /** What is left, as a share of the ceiling (0..1), or ``null`` when the station gave no ceiling. */
  remaining: number | null;
  /** Used, when the station gave a ceiling and enough numbers to know. */
  used: number | null;
  total: number | null;
  unit: string;
  resets_at: string;
  percent_used: number | null;
}

/**
 * How full a window is, and how alarming that is.
 *
 * A window with a ceiling (169 of 200 requests, 12.5 of 20 CNY) can say how
 * much is left as a share, which is what a bar draws. A window that is only a
 * percentage used has that already. A window that is one number with no
 * ceiling has no share — a bar would be a guess, so there is none.
 *
 * The tone follows what is *left*, because that is what runs out: plenty is
 * primary, under a quarter is a warning, under a tenth is an error. A
 * percentage used goes the same way by its complement.
 */
export function windowLevel(window: QuotaWindowParts): { level: number | null; tone: 'primary' | 'warning' | 'error' } {
  const share = (() => {
    if (window.remaining !== null && window.total !== null && window.total > 0) return window.remaining / window.total;
    if (window.percent_used !== null) return 1 - window.percent_used / 100;
    return null;
  })();
  if (share === null) return { level: null, tone: 'primary' };
  const level = Math.min(1, Math.max(0, share));
  // Percent, rounded first: 1 - 90/100 is 0.0999…, and "ten percent left" is a
  // warning, not an error — the boundary should not turn on a float's last bit.
  const left = Math.round(level * 100);
  // Under a tenth is an error, under a quarter is a warning. At exactly ten the
  // page is still saying "you have some left", which is a warning.
  return { level, tone: left < 10 ? 'error' : left < 25 ? 'warning' : 'primary' };
}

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
  const { quota, other } = splitBalance(row, t, when);
  return other.length ? [...quota, ...other] : quota.length ? quota : [t('channels.balanceUnknown')];
}

/**
 * The same reading, split into the allowance itself and everything beside it.
 *
 * A page that has room puts the allowance first and lets the rest wrap under
 * it; one that does not must not lose the numbers in an ellipsis, so the two
 * are separable and the allowance can be its own wrapping row.
 */
export function splitBalance(row: BalanceRow | null | undefined, t: Translate, when: ResetWhen): { quota: string[]; other: string[] } {
  if (!row) return { quota: [], other: [t('channels.balanceUnknown')] };
  const quota: string[] = [];
  const other: string[] = [];
  const has = (value: number | null | undefined): value is number => value !== null && value !== undefined;
  if (has(row.available)) quota.push(t('channels.balance', { n: whole(row.available), unit: t(`channels.units.${row.unit}`) }));
  for (const window of row.windows ?? []) {
    if (has(window.remaining)) {
      quota.push(t('channels.quotaWindow', { name: window.name, n: whole(window.remaining), total: has(window.total) ? ` / ${whole(window.total)}` : '', unit: t(`channels.units.${window.unit}`) }));
    } else if (has(window.percent_used)) {
      const pct = Math.round(window.percent_used);
      quota.push(window.resets_at ? t('channels.quotaWindowPercentReset', { name: window.name, pct, when: when(window.resets_at) }) : t('channels.quotaWindowPercent', { name: window.name, pct }));
    }
  }
  if (row.plan) other.push(t('channels.plan', { plan: row.plan }));
  if (row.source && row.source !== 'native') other.push(t('channels.quotaSource', { source: t(`channels.quotaSources.${row.source}`) }));
  // The station was asked and answered with a refusal, a failure, an unreadable
  // body: that is a row with a reason on it.
  if (!quota.length && !other.length && row.message) other.push(row.message);
  if (!quota.length && !other.length) other.push(t('channels.balanceUnknown'));
  return { quota, other };
}

/** One window as the page draws it: what it says, and how full it is. */
export interface QuotaBar {
  key: string;
  label: string;
  level: number | null;
  tone: 'primary' | 'warning' | 'error';
  detail: string;
}

/**
 * The allowance as bars, for the windows that know their ceiling.
 *
 * A window with a total draws a level and gets its colour from what is left; a
 * window that is only a percentage draws that; one that is a bare summary line
 * (a currency balance with no ceiling) gets no bar and is left to ``balanceLines``.
 */
export function quotaBars(row: BalanceRow | null | undefined, t: Translate, when: ResetWhen): QuotaBar[] {
  if (!row) return [];
  const has = (value: number | null | undefined): value is number => value !== null && value !== undefined;
  const bars: QuotaBar[] = [];
  for (const [index, window] of (row.windows ?? []).entries()) {
    const { level, tone } = windowLevel(window);
    if (level === null) continue;
    const name = window.name ?? '';
    const pct = Math.round((window.percent_used ?? (1 - level) * 100));
    const detail = has(window.remaining) && has(window.total)
      ? t('channels.quotaDetail', { n: whole(window.remaining), total: whole(window.total), unit: t(`channels.units.${window.unit}`), pct })
      : window.resets_at
        ? t('channels.quotaWindowPercentReset', { name, pct, when: when(window.resets_at) })
        : t('channels.quotaWindowPercent', { name, pct });
    bars.push({ key: `${name}-${index}`, label: name, level, tone, detail });
  }
  return bars;
}
