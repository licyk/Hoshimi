import { describe, expect, it } from 'vitest';
import { balanceLines } from '@/quota';

// Only the keys this helper reaches for, resolved the way the real catalogue does
// (so a missing key would surface as the key itself rather than pass silently).
const catalogue: Record<string, string> = {
  'channels.balance': '{n} {unit}',
  'channels.units.CNY': '元',
  'channels.units.token': 'token',
  'channels.quotaWindow': '{name}：{n}{total} {unit}',
  'channels.quotaWindowPercent': '{name}：已用 {pct}%',
  'channels.quotaWindowPercentReset': '{name}：已用 {pct}%，{when}重置',
  'channels.plan': '套餐 {plan}',
  'channels.quotaSource': '来源 {source}',
  'channels.quotaSources.profile': '已知渠道接口',
  'channels.balanceUnknown': '尚未读取余额',
};
const t = (key: string, params?: Record<string, string | number>) =>
  (catalogue[key] ?? key).replace(/\{(\w+)\}/g, (_, name: string) => String(params?.[name] ?? ''));
const when = () => '2 小时后';

const row = (over: Record<string, unknown>) => ({ provider: 'p', account: 'a', available: null, unit: 'credits', message: '', windows: [], plan: '', is_valid: null, source: 'native', ...over });

describe('an account\'s balance lines', () => {
  it('describes a window the station reports only as a percentage used, without inventing a count', () => {
    // Zhipu's Coding Plan: percentages per window, never absolute numbers.
    const lines = balanceLines(row({ windows: [{ name: '5h', used: null, total: null, remaining: null, unit: 'token', resets_at: '', percent_used: 12 }, { name: 'weekly', used: null, total: null, remaining: null, unit: 'token', resets_at: '2033-05-18T03:33:20+00:00', percent_used: 42 }], plan: 'pro', source: 'profile' }), t, when);
    expect(lines).toEqual(['5h：已用 12%', 'weekly：已用 42%，2 小时后重置', '套餐 pro', '来源 已知渠道接口']);
  });

  it('leads with a number when the station gives one, and keeps counting windows beside it', () => {
    const lines = balanceLines(row({ available: 14, unit: 'CNY', windows: [{ name: 'balance', used: null, total: null, remaining: 14.68, unit: 'CNY', resets_at: '', percent_used: null }] }), t, when);
    // ``available`` is the whole number the API truncates; a window keeps the
    // station's decimals, which the page rounds for reading (as it always has).
    expect(lines).toEqual(['14 元', 'balance：15 元']);
  });

  it('shows the station\'s own words when it refused, and says so when nothing was read', () => {
    expect(balanceLines(row({ message: 'API error: 令牌已过期' }), t, when)).toEqual(['API error: 令牌已过期']);
    expect(balanceLines(null, t, when)).toEqual(['尚未读取余额']);
    expect(balanceLines(row({ windows: [{ name: 'x', used: null, total: null, remaining: null, unit: 'token', resets_at: '', percent_used: null }] }), t, when)).toEqual(['尚未读取余额']);
  });
});
