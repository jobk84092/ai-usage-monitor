import test from 'node:test';
import assert from 'node:assert/strict';
import { parseUsage } from '../src/parse-usage.mjs';

test('a missing ChatGPT 5-hour meter does not borrow the weekly value or reset', () => {
  const { metrics, resets } = parseUsage('chatgpt', 'Usage\n5-hour limit\nNot available\nWeekly limit\n73% left\nResets in 5d');
  assert.deepEqual(metrics, { fiveHourRemainingPercent: null, weeklyRemainingPercent: 73 });
  assert.deepEqual(resets, { fiveHour: null, weekly: '5d' });
});

test('recognizes typographic dash and remaining variants without guessing a missing meter', () => {
  const { metrics } = parseUsage('chatgpt', 'Usage\n5‑hour limit\n65% remaining\nWeekly limit\n82% left');
  assert.deepEqual(metrics, { fiveHourRemainingPercent: 65, weeklyRemainingPercent: 82 });
});

test('Ollama does not assign the session meter to weekly usage', () => {
  const { metrics } = parseUsage('ollama', 'Weekly usage\nNo reading\nSession usage\n10% used');
  assert.equal(metrics.weeklyUsedPercent, null);
  assert.equal(metrics.sessionUsedPercent, 10);
});

test('Nous does not borrow This week into Today when Today is missing', () => {
  const { metrics, resets } = parseUsage('nous', 'Hermes Plus\nThis week\n12% used\nResets in 3d\nThis month\n4% used\nTop-up credits\n$1.50');
  assert.equal(metrics.dailyUsedPercent, null);
  assert.equal(metrics.weeklyUsedPercent, 12);
  assert.equal(metrics.monthlyUsedPercent, 4);
  assert.equal(metrics.topupCredits, 1.5);
  assert.equal(resets.daily, null);
  assert.equal(resets.weekly, '3d');
});
