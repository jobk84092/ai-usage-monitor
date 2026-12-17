import test from 'node:test';
import assert from 'node:assert/strict';
import { formatTelegramSummary, buildExportPayload } from '../src/telegram-summary.mjs';
import { exportLatestSnapshot, postToLocalRelay } from '../src/export-latest.mjs';

test('formats a tidy multi-provider Telegram digest', () => {
  const text = formatTelegramSummary({
    ollamaCloudEnabled: true,
    lastSyncAt: '2026-11-25T13:00:00.000Z',
    lastSyncTrigger: 'hourly',
    host: 'hp',
    sourceStatus: {
      cursor: { status: 'ok' },
      chatgpt: { status: 'ok' },
      chatgpt2: { status: 'ok' },
      nous: { status: 'ok' },
      ollama: { status: 'auth_required' }
    },
    latest: {
      cursor: {
        provider: 'cursor',
        plan: 'Pro',
        capturedAt: '2026-11-25T13:00:00.000Z',
        metrics: {
          cursorModelsUsedPercent: 42.5,
          otherModelsUsedPercent: 10,
          weeklyUsedPercent: 55,
          onDemandSpent: 3.2,
          onDemandLimit: 50
        }
      },
      chatgpt: {
        provider: 'chatgpt',
        account: 'Personal',
        plan: 'Team',
        capturedAt: '2026-11-25T13:00:00.000Z',
        metrics: { fiveHourRemainingPercent: 60, weeklyRemainingPercent: 80 }
      },
      chatgpt2: {
        provider: 'chatgpt2',
        account: 'Work',
        plan: 'Team',
        capturedAt: '2026-11-25T13:00:00.000Z',
        metrics: { fiveHourRemainingPercent: 50, weeklyRemainingPercent: 70 }
      },
      nous: {
        provider: 'nous',
        plan: 'Hermes Plus',
        capturedAt: '2026-11-25T13:00:00.000Z',
        metrics: { dailyUsedPercent: 3, weeklyUsedPercent: 1, monthlyUsedPercent: 1, topupCredits: 0 }
      }
    }
  });

  assert.match(text, /^AI usage · /);
  assert.match(text, /Cursor · Pro/);
  assert.match(text, /models 42\.5% used/);
  assert.match(text, /ChatGPT tools #1 · Personal · Team/);
  assert.match(text, /5h 60% left/);
  assert.match(text, /ChatGPT tools #2 · Work · Team/);
  assert.match(text, /5h 50% left/);
  assert.match(text, /Nous Hermes · Hermes Plus/);
  assert.match(text, /today 3% used/);
  assert.match(text, /Ollama/);
  assert.match(text, /sign-in needed/);
  assert.match(text, /Sync · hourly/);
  assert.match(text, /hp/);
  assert.ok(text.indexOf('ChatGPT tools #2') < text.indexOf('Nous Hermes'));
  assert.ok(text.indexOf('Nous Hermes') < text.indexOf('Ollama'));
});

test('reports Fikra wallet, rolling usage cost, and tokens as separate measures', () => {
  const text = formatTelegramSummary({
    latest: {
      fikra: {
        provider: 'fikra',
        plan: 'Fikra API',
        metrics: {
          walletUsd: 12.34,
          paidCreditUsd: 12.34,
          freeRemainingUsd: 0,
          usageWindowDays: 90,
          usageStatus: 'ok',
          usageRequests: 7,
          usagePromptTokens: 1000,
          usageCompletionTokens: 200,
          usageCacheHitTokens: 50,
          usageTotalTokens: 1200,
          usageCostUsd: 0.000123,
          lastUsageDate: '2026-01-02'
        }
      }
    }
  });
  assert.match(text, /wallet \$12\.34/);
  assert.match(text, /90d \$0\.000123/);
  assert.match(text, /1,200 tokens/);
  assert.match(text, /7 requests/);
  assert.match(text, /last activity 2 Jan 2026/);
  assert.match(text, /50 cache-hit \(separate\)/);

  const partialText = formatTelegramSummary({
    latest: {
      fikra: {
        provider: 'fikra',
        metrics: { walletStatus: 'unavailable', usageStatus: 'ok', usageCostUsd: 0.000123 }
      }
    }
  });
  assert.match(partialText, /wallet unavailable/);
  assert.match(partialText, /90d \$0\.000123/);
});

test('buildExportPayload keeps only the newest snapshot per provider', () => {
  const payload = buildExportPayload({
    snapshots: [
      { provider: 'cursor', capturedAt: '2026-11-25T10:00:00.000Z', metrics: { weeklyUsedPercent: 1 } },
      { provider: 'cursor', capturedAt: '2026-11-25T12:00:00.000Z', metrics: { weeklyUsedPercent: 9 } },
      { provider: 'ollama', capturedAt: '2026-11-25T11:00:00.000Z', metrics: { usageCredits: 2 } }
    ],
    lastSyncAt: '2026-11-25T12:00:00.000Z',
    lastSyncTrigger: 'manual',
    host: 'mac'
  });
  assert.equal(payload.schema, 'ai-usage-monitor/v1');
  assert.equal(payload.latest.cursor.metrics.weeklyUsedPercent, 9);
  assert.equal(payload.latest.ollama.metrics.usageCredits, 2);
  assert.equal(payload.snapshotCount, 3);
});

test('a failed relay never starts a browser download', async () => {
  let downloadCalls = 0;
  const result = await exportLatestSnapshot({
    payload: {},
    fetchImpl: async () => ({ ok: false, status: 503 }),
    downloadsApi: { download: async () => { downloadCalls += 1; return 7; } }
  });
  assert.equal(downloadCalls, 0);
  assert.deepEqual(result, { ok: false, reason: 'http_503' });
});

test('exports to the local relay when it is available', async () => {
  const result = await exportLatestSnapshot({
    payload: { readings: 3 },
    fetchImpl: async (_url, options) => {
      assert.deepEqual(JSON.parse(options.body), { readings: 3 });
      return { ok: true };
    }
  });
  assert.deepEqual(result, { ok: true, reason: 'relay' });
});

test('the relay helper reports failure without throwing', async () => {
  assert.deepEqual(await postToLocalRelay('http://127.0.0.1:9/export', {}, null), { ok: false, reason: 'no_fetch' });
  assert.deepEqual(await exportLatestSnapshot({ payload: {}, fetchImpl: async () => { throw new Error('offline'); } }), { ok: false, reason: 'offline' });
});

test('paused Ollama Cloud does not clutter Telegram with stale auth alerts', () => {
  assert.doesNotMatch(formatTelegramSummary({ sourceStatus: { ollama: { status: 'auth_required' } } }), /Ollama|sign-in needed/);
  assert.match(formatTelegramSummary({ ollamaCloudEnabled: true }), /Ollama/);
});
