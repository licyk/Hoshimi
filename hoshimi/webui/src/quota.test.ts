import { describe, expect, it } from 'vitest';
import { balanceLines, quotaBars, splitBalance, windowLevel } from '@/quota';

// Only the keys this helper reaches for, resolved the way the real catalogue does
// (so a missing key would surface as the key itself rather than pass silently).
const catalogue: Record<string, string> = {
  'channels.balance': '{n} {unit}',
  'channels.units.CNY': '元',
  'channels.units.token': 'token',
  'channels.units.credits': '积分',
  'channels.quotaWindow': '{name}：{n}{total} {unit}',
  'channels.quotaWindowPercent': '{name}：已用 {pct}%',
  'channels.quotaWindowPercentReset': '{name}：已用 {pct}%，{when}重置',
  'channels.plan': '套餐 {plan}',
  'channels.quotaSource': '来源 {source}',
  'channels.quotaSources.profile': '已知渠道接口',
  'channels.balanceUnknown': '尚未读取余额',
  'channels.quotaDetail': '剩余 {n} / {total} {unit}（已用 {pct}%）',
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

  // The three rows below are what `/api/v1/credits` answered on 2026-12-14 with
  // this machine's own keys, copied unchanged. The page must say something for
  // each of them — that is the whole complaint this change is answering.
  it.each([
    [
      'Copilot Free: a counted bucket',
      { provider: 'github-copilot', account: 'gh', available: 169, unit: 'credits', message: '', windows: [{ name: 'chat', used: 30, total: 200, remaining: 169, unit: 'credits', resets_at: '2027-01-01', percent_used: 15.299999999999997 }], plan: 'Copilot Free', is_valid: null, source: 'native' },
      ['169 积分', 'chat：169 / 200 积分', '套餐 Copilot Free'],
    ],
    [
      'Zhipu pro: percentages, one window without a reset instant',
      { provider: 'openai', account: 'glm', available: null, unit: 'token', message: '', windows: [{ name: '5h', used: null, total: null, remaining: null, unit: 'token', resets_at: '', percent_used: 0 }, { name: 'weekly', used: null, total: null, remaining: null, unit: 'token', resets_at: '2026-12-20T05:41:39+00:00', percent_used: 40 }], plan: 'pro', is_valid: null, source: 'profile' },
      ['5h：已用 0%', 'weekly：已用 40%，2 小时后重置', '套餐 pro', '来源 已知渠道接口'],
    ],
    [
      'MiniMax: an exhausted weekly bucket',
      { provider: 'openai', account: 'mm', available: null, unit: 'token', message: '', windows: [{ name: '5h', used: null, total: null, remaining: null, unit: 'token', resets_at: '2026-12-14T12:46:32+00:00', percent_used: 0 }, { name: 'weekly', used: null, total: null, remaining: null, unit: 'token', resets_at: '2026-12-18T19:52:04+00:00', percent_used: 100 }], plan: '', is_valid: null, source: 'profile' },
      ['5h：已用 0%，2 小时后重置', 'weekly：已用 100%，2 小时后重置', '来源 已知渠道接口'],
    ],
  ])('says something for %s', (_label, live, expected) => {
    expect(balanceLines(live as never, t, when)).toEqual(expected);
  });

  it('keeps the allowance apart from what is beside it, so a narrow page can wrap it', () => {
    // The whole point: the numbers must be separable from the plan/source line,
    // because only then can the row wrap them instead of cutting them off.
    const live = {
      provider: 'openai', account: 'glm', available: null, unit: 'token', message: '',
      windows: [
        { name: '5h', used: null, total: null, remaining: null, unit: 'token', resets_at: '', percent_used: 0 },
        { name: 'weekly', used: null, total: null, remaining: null, unit: 'token', resets_at: '2026-12-20T05:41:39+00:00', percent_used: 40 },
      ],
      plan: 'pro', is_valid: null, source: 'profile',
    };
    const { quota, other } = splitBalance(live as never, t, when);
    expect(quota).toEqual(['5h：已用 0%', 'weekly：已用 40%，2 小时后重置']);
    expect(other).toEqual(['套餐 pro', '来源 已知渠道接口']);
    // Nothing is dropped: what balanceLines showed is exactly the two halves.
    expect([...quota, ...other]).toEqual(balanceLines(live as never, t, when));
  });
});

describe('how full a window is, and how alarming', () => {
  it('draws a level from the ceiling and takes its colour from what is left', () => {
    // Plenty left, a quarter left, almost nothing left.
    expect(windowLevel({ remaining: 169, used: 31, total: 200, unit: 'credits', resets_at: '', percent_used: null })).toEqual({ level: 0.845, tone: 'primary' });
    expect(windowLevel({ remaining: 40, used: 60, total: 100, unit: 'token', resets_at: '', percent_used: null })).toEqual({ level: 0.4, tone: 'primary' });
    expect(windowLevel({ remaining: 20, used: 80, total: 100, unit: 'token', resets_at: '', percent_used: null })).toEqual({ level: 0.2, tone: 'warning' });
    expect(windowLevel({ remaining: 5, used: 95, total: 100, unit: 'token', resets_at: '', percent_used: null })).toEqual({ level: 0.05, tone: 'error' });
  });

  it('falls back to the percentage used when the station gives no ceiling', () => {
    expect(windowLevel({ remaining: null, used: null, total: null, unit: 'token', resets_at: '', percent_used: 50 }).tone).toBe('primary');
    // Exactly ten percent left is a warning: the boundary must not turn on a float's last bit.
    const ten = windowLevel({ remaining: null, used: null, total: null, unit: 'token', resets_at: '', percent_used: 90 });
    expect(ten.tone).toBe('warning');
    expect(ten.level).toBeCloseTo(0.1, 6);
    expect(windowLevel({ remaining: null, used: null, total: null, unit: 'token', resets_at: '', percent_used: 100 }).tone).toBe('error');
  });

  it('draws no bar at all when a window is one number with no ceiling', () => {
    // A CNY balance of 14.68 is not "some share of something": a bar would be a guess.
    expect(windowLevel({ remaining: 14.68, used: null, total: null, unit: 'CNY', resets_at: '', percent_used: null })).toEqual({ level: null, tone: 'primary' });
    expect(quotaBars(row({ windows: [{ name: 'balance', used: null, total: null, remaining: 14.68, unit: 'CNY', resets_at: '', percent_used: null }] }), t, when)).toEqual([]);
  });

  it('builds one bar per countable window, with its own words', () => {
    const bars = quotaBars(row({ windows: [{ name: 'chat', used: 31, total: 200, remaining: 169, unit: 'credits', resets_at: '', percent_used: null }] }), t, when);
    expect(bars).toHaveLength(1);
    expect(bars[0].label).toBe('chat');
    expect(bars[0].tone).toBe('primary');
    expect(bars[0].detail).toBe('剩余 169 / 200 积分（已用 16%）');
  });
});
