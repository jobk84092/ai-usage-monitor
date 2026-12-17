import test from 'node:test';
import assert from 'node:assert/strict';
import { chooseBudgetRoute, headroomForSnapshot } from '../src/recommend.mjs';

const snap = (provider, metrics, capturedAt='2026-11-24T10:00:00.000Z') => ({ provider, status:'ok', metrics, capturedAt });

test('chooses a backup only when measured headroom is better', () => {
  const route = { primaryProvider:'cursor', backupProvider:'ollama', backupModel:'qwen3.5:cloud' };
  const snapshots = [
    snap('cursor', { weeklyUsedPercent:85, cursorModelsUsedPercent:50, otherModelsUsedPercent:0 }),
    snap('ollama', { weeklyUsedPercent:30, sessionUsedPercent:10 })
  ];
  const result = chooseBudgetRoute(route, snapshots);
  assert.equal(result.selection, 'backup');
  assert.equal(result.primaryHeadroom, 15);
  assert.equal(result.backupHeadroom, 70);
  assert.equal(result.reason, 'backup_has_more_headroom');
});

test('does not assume an unmetered backup has spare budget', () => {
  const route = { primaryProvider:'chatgpt', backupProvider:'ollama', backupModel:'qwen3.5:cloud' };
  const snapshots = [snap('chatgpt', { fiveHourRemainingPercent:80, weeklyRemainingPercent:10 })];
  const result = chooseBudgetRoute(route, snapshots);
  assert.equal(result.selection, 'primary');
  assert.equal(result.primaryHeadroom, 10);
  assert.equal(result.backupHeadroom, null);
  assert.equal(result.reason, 'backup_budget_unknown');
});

test('keeps the configured primary when it has no current budget meter', () => {
  const route = { primaryProvider:'chatgpt', backupProvider:'ollama', backupModel:'llama3.3' };
  const snapshots = [snap('chatgpt', {}), snap('ollama', {})];
  const result = chooseBudgetRoute(route, snapshots);
  assert.equal(result.selection, 'primary');
  assert.equal(result.primaryHeadroom, null);
  assert.equal(result.reason, 'primary_budget_unknown');
});

test('uses the tightest Nous window for headroom', () => {
  const route = { primaryProvider: 'nous', backupProvider: 'ollama', backupModel: 'qwen2.5-coder:7b-instruct' };
  const snapshots = [
    snap('nous', { dailyUsedPercent: 85, weeklyUsedPercent: 10, monthlyUsedPercent: 5 }),
    snap('ollama', { weeklyUsedPercent: 20, sessionUsedPercent: 5 })
  ];
  const result = chooseBudgetRoute(route, snapshots);
  assert.equal(result.selection, 'backup');
  assert.equal(result.primaryHeadroom, 15);
  assert.equal(result.backupHeadroom, 80);
});

test('supports chatgpt2 headroom routing', () => {
  const route = { primaryProvider: 'chatgpt', backupProvider: 'chatgpt2', backupModel: 'codex-2' };
  const snapshots = [
    snap('chatgpt', { fiveHourRemainingPercent: 10, weeklyRemainingPercent: 80 }),
    snap('chatgpt2', { fiveHourRemainingPercent: 75, weeklyRemainingPercent: 60 })
  ];
  const result = chooseBudgetRoute(route, snapshots);
  assert.equal(result.selection, 'backup');
  assert.equal(result.primaryHeadroom, 10);
  assert.equal(result.backupHeadroom, 60);
});

test('does not invent percentage headroom from a Fikra dollar balance', () => {
  const route = { primaryProvider: 'fikra', backupProvider: 'ollama', backupModel: 'qwen3.8:cloud' };
  const snapshots = [
    snap('fikra', { walletUsd: 12.34, paidCreditUsd: 12.34, usageCostUsd: 0.000123, exhausted: false }),
    snap('ollama', { weeklyUsedPercent: 80, sessionUsedPercent: 20 })
  ];
  const result = chooseBudgetRoute(route, snapshots);
  assert.equal(result.selection, 'primary');
  assert.equal(result.primaryHeadroom, null);
  assert.equal(result.reason, 'primary_budget_unknown');
});

 test('Cursor Other route uses its own bucket and shared weekly cap', () => {
  const snapshot = { provider: 'cursor', status: 'ok', metrics: { cursorModelsUsedPercent: 85, otherModelsUsedPercent: 16.1 } };
  assert.equal(headroomForSnapshot(snapshot, 'other'), 83.9);
  assert.equal(headroomForSnapshot({ ...snapshot, metrics: { ...snapshot.metrics, weeklyUsedPercent: 95 } }, 'other'), 5);
});

test('balanced coding routes select the seat with highest measured headroom', () => {
  const route = { primaryProvider: 'chatgpt', backupProvider: 'chatgpt2', backupModel: 'gpt-6.1-sol', preferHighestHeadroom: true };
  assert.equal(chooseBudgetRoute(route, [snap('chatgpt', {fiveHourRemainingPercent: 70}), snap('chatgpt2', {fiveHourRemainingPercent: 90})]).selection, 'backup');
});
