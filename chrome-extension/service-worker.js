import { getExtensionApi } from '../src/extension-api.mjs';
import { collectUsage } from '../src/usage-collector.mjs';
import { openUsageTab } from '../src/usage-tabs.mjs';
import { ensureHourlyAlarm, shouldCatchUp, ALARM_NAME } from '../src/sync-scheduler.mjs';
import { buildExportPayload } from '../src/telegram-summary.mjs';
import { collectFromLocalRelay, exportLatestSnapshot, fetchRelayLatest } from '../src/export-latest.mjs';

const browser = getExtensionApi();
const SOURCES = [
  { id: 'cursor', url: 'https://cursor.com/dashboard/spending' },
  { id: 'chatgpt', url: 'https://chatgpt.com/settings/usage' },
  { id: 'chatgpt2', url: 'https://chatgpt.com/settings/usage', directOnly: true, relayMessage: 'Local relay (127.0.0.1:8792) is needed to check the second ChatGPT account.' },
  {
    id: 'nous',
    url: 'https://portal.nousresearch.com/manage-subscription',
    pathPattern: /^\/(?:orgs\/[^/]+\/billing|billing|manage-subscription)/
  },
  { id: 'ollama', url: 'https://ollama.com/dashboard' },
  { id: 'antigravity', url: 'https://antigravity.google/', directOnly: true, relayMessage: 'Local relay (127.0.0.1:8792) is needed to check Antigravity quotas.' },
  { id: 'fikra', url: 'https://fikraapi.co.ke/account', directOnly: true, relayMessage: 'Local relay (127.0.0.1:8792) is needed to check Fikra API wallet and usage.' }
];
const { local } = browser.storage;
const now = () => new Date().toISOString();
const errorMessage = error => String(error?.message || error);
let syncPromise = null;
let alarmQueue = Promise.resolve();

async function reconcileAlarm(requestedEnabled) {
  const task = alarmQueue.then(async () => {
    if (requestedEnabled !== undefined) await local.set({ autoSync: requestedEnabled });
    const { autoSync, schedulerError } = await local.get(['autoSync', 'schedulerError']);
    const enabled = autoSync !== false;
    let alarm = null;
    let issue = '';
    try { alarm = await ensureHourlyAlarm(browser.alarms, enabled); }
    catch (error) { issue = errorMessage(error); }
    if ((schedulerError || '') !== issue) await local.set({ schedulerError: issue });
    return { enabled, alarm, issue };
  });
  alarmQueue = task.catch(() => {});
  return task;
}

async function hasRegularWindow() {
  try {
    const tabs = await browser.tabs.query({ windowType: 'normal' });
    return Array.isArray(tabs) && tabs.some(tab => !tab.incognito && tab.windowId !== undefined);
  } catch {
    return false;
  }
}

function isFreshPeerReading(snap, status, maxAgeMs = 2 * 60 * 60 * 1000) {
  if (!snap?.capturedAt || status?.status !== 'ok') return false;
  const ts = Date.parse(snap.capturedAt);
  return Number.isFinite(ts) && Date.now() - ts <= maxAgeMs;
}

async function collectSource(source, directResults, directLatest, directStatus, windowAvailable) {
  const direct = directResults?.[source.id];
  if (direct?.status === 'ok' && direct.snapshot) {
    return {
      source: source.id,
      status: 'ok',
      via: direct.via || 'direct_api',
      attemptedAt: direct.attemptedAt || now(),
      message: direct.message || '',
      snapshot: direct.snapshot
    };
  }
  const peerSnap = directLatest?.[source.id];
  const peerStatus = directStatus?.[source.id];
  if (isFreshPeerReading(peerSnap, peerStatus)) {
    return {
      source: source.id,
      status: 'ok',
      via: peerStatus.via || peerSnap.via || 'direct_api',
      attemptedAt: peerStatus.attemptedAt || peerSnap.capturedAt || now(),
      message: peerStatus.message || '',
      snapshot: peerSnap
    };
  }
  if (source.directOnly) {
    if (direct) {
      return {
        source: source.id,
        status: direct.status || 'unavailable',
        via: direct.via || 'direct_api',
        attemptedAt: direct.attemptedAt || now(),
        message: direct.message || 'Second ChatGPT account check did not return usage.'
      };
    }
    return {
      source: source.id,
      status: 'unavailable',
      via: 'direct_api',
      attemptedAt: now(),
      message: source.relayMessage || `Local relay (127.0.0.1:8792) is needed to check ${source.id}.`
    };
  }
  if (!windowAvailable) {
    if (direct) {
      return {
        source: source.id,
        status: direct.status || 'unavailable',
        via: direct.via || 'direct_api',
        attemptedAt: direct.attemptedAt || now(),
        message: direct.message || 'No regular browser window open for fallback check.'
      };
    }
    return {
      source: source.id,
      status: 'unavailable',
      via: 'browser',
      attemptedAt: now(),
      message: 'Waiting for an open browser window to refresh this browser-only account.'
    };
  }
  const result = await collectUsage(browser, source);
  return { ...result, via: 'browser' };
}

async function performSync(trigger) {
  const current = await local.get(['snapshots', 'sourceStatus', 'recentChecks', 'exportHost', 'ollamaCloudEnabled']);
  const direct = await collectFromLocalRelay({ force: trigger === 'manual', trigger });
  const directResults = direct?.results || {};
  const directLatest = direct?.latest || {};
  const directStatus = direct?.sourceStatus || {};
  let relaySettings = {};
  try { relaySettings = await (await fetch('http://127.0.0.1:8792/settings')).json(); } catch {}
  const ollamaCloudEnabled = typeof relaySettings.ollamaCloudEnabled === 'boolean' ? relaySettings.ollamaCloudEnabled : current.ollamaCloudEnabled === true;
  const sources = SOURCES.filter(source => source.id !== 'ollama' || ollamaCloudEnabled);
  const needsBrowser = sources.some(
    source => !source.directOnly && directResults[source.id]?.status !== 'ok' && !isFreshPeerReading(directLatest[source.id], directStatus[source.id])
  );
  const windowAvailable = needsBrowser ? await hasRegularWindow() : false;
  const results = await Promise.all(sources.map(source => collectSource(source, directResults, directLatest, directStatus, windowAvailable)));
  const snapshots = Array.isArray(current.snapshots) ? current.snapshots.slice() : [];
  const sourceStatus = {};
  for (const result of results) {
    sourceStatus[result.source] = {
      status: result.status,
      via: result.via || 'browser',
      attemptedAt: result.attemptedAt,
      message: result.message || '',
      lastSuccessAt: result.snapshot?.capturedAt || current.sourceStatus?.[result.source]?.lastSuccessAt || null
    };
    if (result.snapshot) snapshots.push(result.snapshot);
  }
  const cutoff = Date.now() - 120 * 24 * 60 * 60 * 1000;
  const recent = snapshots.filter(item => Date.parse(item.capturedAt) >= cutoff).slice(-5000);
  const completedAt = now();
  const check = {
    completedAt,
    trigger,
    readings: results.filter(result => result.status === 'ok').length,
    providers: Object.fromEntries(results.map(({ source, status }) => [source, status]))
  };
  const recentChecks = [check, ...(Array.isArray(current.recentChecks) ? current.recentChecks : [])].slice(0, 12);
  const exportPayload = buildExportPayload({
    snapshots: recent,
    ollamaCloudEnabled,
    sourceStatus,
    lastSyncAt: completedAt,
    lastSyncTrigger: trigger,
    host: current.exportHost || (globalThis.navigator?.userAgent?.includes('Linux') ? 'hp' : 'mac'),
    exportedAt: completedAt
  });
  // A slow or unavailable relay must never cost the local readings.
  await local.set({
    snapshots: recent, sourceStatus, lastSyncAt: completedAt, lastSyncTrigger: trigger, recentChecks,
    lastExport: exportPayload, lastExportResult: null, syncing: false, syncStartedAt: null, syncError: ''
  });
  // The toolbar warns about a failed check without showing private usage numbers.
  void Promise.all([
    browser.action.setBadgeText({ text: check.readings === sources.length ? '' : '!' }),
    browser.action.setBadgeBackgroundColor({ color: '#93631f' }),
    browser.action.setTitle({ title: `AI Usage Monitor: ${check.readings}/${sources.length} fresh readings` })
  ]).catch(() => {});
  await exportLatestSnapshot({ payload: exportPayload })
    .catch(error => ({ ok: false, reason: errorMessage(error) }))
    .then(lastExportResult => local.set({ lastExportResult })).catch(() => {});
  return { completedAt, results: results.map(({ source, status, via, message }) => ({ source, status, via: via || 'browser', message: message || '' })) };
}

function runSync(trigger) {
  if (syncPromise) return syncPromise;
  syncPromise = (async () => {
    try {
      const startedAt = now();
      const started = { syncing: true, syncStartedAt: startedAt, syncError: '' };
      if (trigger === 'wake' || trigger === 'recovery') started.lastRecoveryAt = startedAt;
      await local.set(started);
      return await performSync(trigger);
    } catch (error) {
      await local.set({ syncing: false, syncStartedAt: null, syncError: errorMessage(error) }).catch(() => {});
      throw error;
    } finally { syncPromise = null; }
  })();
  return syncPromise;
}

async function hydrateFromRelay(data) {
  const relay = await fetchRelayLatest();
  if (!relay?.latest || typeof relay.latest !== 'object') return data;
  const snapshots = Array.isArray(data.snapshots) ? data.snapshots.slice() : [];
  const latestLocalByProvider = {};
  for (const snap of snapshots) {
    if (!snap?.provider) continue;
    const prev = latestLocalByProvider[snap.provider];
    if (!prev || String(snap.capturedAt || '') > String(prev.capturedAt || '')) latestLocalByProvider[snap.provider] = snap;
  }
  const sourceStatus = { ...(data.sourceStatus || {}) };
  let changed = false;
  for (const [provider, snap] of Object.entries(relay.latest)) {
    if (!snap?.capturedAt) continue;
    const prev = latestLocalByProvider[provider];
    if (!prev || String(snap.capturedAt) > String(prev.capturedAt || '')) {
      snapshots.push(snap);
      latestLocalByProvider[provider] = snap;
      changed = true;
    }
  }
  for (const [provider, status] of Object.entries(relay.sourceStatus || {})) {
    if (!status?.attemptedAt) continue;
    const prev = sourceStatus[provider];
    if (!prev || String(status.attemptedAt) > String(prev.attemptedAt || '') || (status.status === 'ok' && prev.status !== 'ok')) {
      sourceStatus[provider] = status;
      changed = true;
    }
  }
  if (!changed) return data;
  const trimmed = snapshots.slice(-5000);
  const lastSyncAt = String(relay.lastSyncAt || '') > String(data.lastSyncAt || '') ? relay.lastSyncAt : data.lastSyncAt;
  const lastSyncTrigger = lastSyncAt === relay.lastSyncAt ? (relay.lastSyncTrigger || data.lastSyncTrigger) : data.lastSyncTrigger;
  await local.set({ snapshots: trimmed, sourceStatus, lastSyncAt, lastSyncTrigger }).catch(() => {});
  return { ...data, snapshots: trimmed, sourceStatus, lastSyncAt, lastSyncTrigger };
}

async function recoverInterruptedSync() {
  const state = await local.get(['autoSync', 'syncing', 'lastRecoveryAt']);
  if (syncPromise || state.syncing !== true) return;
  if (shouldCatchUp('recovery', state)) return runSync('recovery');
  await local.set({ syncing: false, syncStartedAt: null, syncError: 'The previous check was interrupted. Use Sync now to retry.' });
}

async function catchUp(trigger) {
  const { enabled } = await reconcileAlarm();
  if (!enabled || syncPromise) return;
  const state = await local.get(['autoSync', 'lastSyncAt', 'lastRecoveryAt', 'syncing']);
  if (!syncPromise && shouldCatchUp(trigger, state)) return runSync(trigger);
}

const DASHBOARD_RELAY_URL = 'http://127.0.0.1:8792/';
const isRelayDashboardUrl = url => /^http:\/\/(?:127\.0\.0\.1|localhost):8792\/(?:dashboard(?:\.html)?)?(?:[?#].*)?$/i.test(String(url || ''));

async function ensurePinnedDashboardInWindow(win) {
  if (!win || win.incognito || win.type !== 'normal' || win.id === undefined) return;
  const tabs = Array.isArray(win.tabs) ? win.tabs : await browser.tabs.query({ windowId: win.id }).catch(() => []);
  const existing = tabs.find(tab => isRelayDashboardUrl(tab.url || tab.pendingUrl));
  if (existing?.id !== undefined) {
    if (!existing.pinned) await browser.tabs.update(existing.id, { pinned: true }).catch(() => {});
    return;
  }
  await browser.tabs.create({ windowId: win.id, url: DASHBOARD_RELAY_URL, pinned: true, active: false }).catch(() => {});
}

async function ensurePinnedDashboardTabs() {
  if (!browser.windows?.getAll) return;
  const windows = await browser.windows.getAll({ populate: true, windowTypes: ['normal'] }).catch(() => []);
  for (const win of windows) {
    await ensurePinnedDashboardInWindow(win);
  }
}

browser.runtime.onInstalled.addListener(() => {
  void catchUp('install').catch(() => {});
  void ensurePinnedDashboardTabs().catch(() => {});
});
browser.runtime.onStartup.addListener(() => {
  void catchUp('startup').catch(() => {});
  void ensurePinnedDashboardTabs().catch(() => {});
});
if (browser.windows?.onCreated) {
  browser.windows.onCreated.addListener(win => {
    if (win?.type === 'normal' && !win.incognito) {
      setTimeout(() => { void ensurePinnedDashboardInWindow(win).catch(() => {}); }, 800);
    }
  });
}
browser.alarms.onAlarm.addListener(alarm => {
  if (alarm.name !== ALARM_NAME) return;
  void (async () => {
    if ((await local.get('autoSync')).autoSync === false) return;
    await local.set({ lastAlarmAt: now() });
    const result = await runSync('hourly');
    await local.set({ lastHourlyCheck: { completedAt: result.completedAt, readings: result.results.filter(item => item.status === 'ok').length } });
  })().catch(() => {});
});

if (browser.idle?.onStateChanged) {
  try { browser.idle.setDetectionInterval?.(60); } catch {}
  browser.idle.onStateChanged.addListener(state => { if (state === 'active') void catchUp('wake').catch(() => {}); });
}

browser.action.onClicked.addListener(async () => {
  const url = browser.runtime.getURL('chrome-extension/dashboard.html');
  const { dashboardTabId } = await local.get('dashboardTabId');
  const existing = dashboardTabId ? await browser.tabs.get(dashboardTabId).catch(() => null) : null;
  if (existing?.url === url && existing.id !== undefined) {
    await browser.tabs.update(existing.id, { active: true });
    return;
  }
  const tab = await browser.tabs.create({ url, active: true });
  if (tab.id !== undefined) await local.set({ dashboardTabId: tab.id });
});

async function handleMessage(message) {
  switch (message.type) {
    case 'get-data': {
      if (message.repair === true) void catchUp('recovery').catch(() => {});
      let data = await local.get(['snapshots', 'sourceStatus', 'lastSyncAt', 'lastSyncTrigger', 'lastAlarmAt', 'lastHourlyCheck', 'recentChecks', 'syncing', 'autoSync', 'ollamaCloudEnabled', 'modelRoutes', 'syncError', 'schedulerError', 'lastExportResult']);
      if (message.hydrate !== false) data = await hydrateFromRelay(data);
      const hourlyAlarm = await browser.alarms.get(ALARM_NAME);
      return { ...data, syncing: Boolean(syncPromise && data.syncing), hourlyAlarm };
    }
    case 'sync-now':
      await reconcileAlarm();
      return runSync('manual');
    case 'set-auto-sync': {
      const { issue } = await reconcileAlarm(Boolean(message.enabled));
      return issue ? { error: issue } : { ok: true };
    }
    case 'open-source': {
      const source = SOURCES.find(item => item.id === message.source);
      if (!source) return { error: 'Unknown source.' };
      await openUsageTab(browser.tabs, source);
      return { ok: true };
    }
    case 'set-ollama-cloud':
      await local.set({ ollamaCloudEnabled: message.enabled === true });
      return { ok: true };
    case 'save-model-routes':
      await local.set({ modelRoutes: Array.isArray(message.routes) ? message.routes : [] });
      return { ok: true };
    default: return { error: 'Unknown command.' };
  }
}

browser.runtime.onMessage.addListener((message, sender, respond) => {
  if (!message?.type || sender.url !== browser.runtime.getURL('chrome-extension/dashboard.html')) return false;
  handleMessage(message).then(respond, error => respond({ error: errorMessage(error) }));
  return true;
});

// Register listeners synchronously, then verify the alarm on every worker activation.
void reconcileAlarm().catch(() => {});
void recoverInterruptedSync().catch(() => {});
