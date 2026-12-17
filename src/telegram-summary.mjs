/** Build a short Telegram-friendly usage digest from export/sync payload. */

const LABELS = {
  cursor: 'Cursor',
  chatgpt: 'ChatGPT tools #1',
  chatgpt2: 'ChatGPT tools #2',
  nous: 'Nous Hermes',
  ollama: 'Ollama',
  antigravity: 'Antigravity',
  fikra: 'Fikra API'
};
const PROVIDER_ORDER = ['cursor', 'chatgpt', 'chatgpt2', 'nous', 'ollama', 'antigravity', 'fikra'];

function fmtPct(value) {
  if (value === null || value === undefined || !Number.isFinite(Number(value))) return null;
  return `${Number(value).toFixed(Number(value) % 1 ? 1 : 0)}%`;
}

function fmtMoney(value, decimals = 2) {
  if (value === null || value === undefined || !Number.isFinite(Number(value))) return null;
  return `$${Number(value).toFixed(decimals)}`;
}

function fmtNum(value) {
  if (value === null || value === undefined || !Number.isFinite(Number(value))) return null;
  return new Intl.NumberFormat('en-US', { maximumFractionDigits: 0 }).format(Number(value));
}

function usageDate(value) {
  const match = /^(\d{4})-(\d{2})-(\d{2})$/.exec(String(value || ''));
  if (!match) return null;
  const date = new Date(Date.UTC(Number(match[1]), Number(match[2]) - 1, Number(match[3]), 12));
  return new Intl.DateTimeFormat('en-GB', {
    day: 'numeric', month: 'short', year: 'numeric', timeZone: 'UTC'
  }).format(date);
}

function stamp(iso) {
  if (!iso) return null;
  const date = new Date(iso);
  if (Number.isNaN(date.getTime())) return null;
  return new Intl.DateTimeFormat('en-GB', {
    day: 'numeric', month: 'short', hour: 'numeric', minute: '2-digit', hour12: false, timeZone: 'Africa/Nairobi'
  }).format(date);
}

function latestByProvider(snapshots = []) {
  const latest = {};
  for (const snap of snapshots) {
    const id = snap?.provider;
    if (!id) continue;
    if (!latest[id] || String(snap.capturedAt || '') > String(latest[id].capturedAt || '')) latest[id] = snap;
  }
  return latest;
}

function cursorLine(snap) {
  const m = snap?.metrics || {};
  const parts = [
    fmtPct(m.cursorModelsUsedPercent) && `models ${fmtPct(m.cursorModelsUsedPercent)} used`,
    fmtPct(m.otherModelsUsedPercent) && `other ${fmtPct(m.otherModelsUsedPercent)} used`,
    fmtPct(m.weeklyUsedPercent) && `week ${fmtPct(m.weeklyUsedPercent)} used`
  ].filter(Boolean);
  const onDemand = fmtMoney(m.onDemandSpent) && fmtMoney(m.onDemandLimit)
    ? `on-demand ${fmtMoney(m.onDemandSpent)} / ${fmtMoney(m.onDemandLimit)}`
    : null;
  return [...parts, onDemand].filter(Boolean).join(' · ') || 'no meters';
}

function chatgptLine(snap) {
  const m = snap?.metrics || {};
  const parts = [
    fmtPct(m.fiveHourRemainingPercent) && `5h ${fmtPct(m.fiveHourRemainingPercent)} left`,
    fmtPct(m.weeklyRemainingPercent) && `week ${fmtPct(m.weeklyRemainingPercent)} left`
  ].filter(Boolean);
  return parts.join(' · ') || 'no meters';
}

function nousLine(snap) {
  const m = snap?.metrics || {};
  const parts = [
    fmtPct(m.dailyUsedPercent) && `today ${fmtPct(m.dailyUsedPercent)} used`,
    fmtPct(m.weeklyUsedPercent) && `week ${fmtPct(m.weeklyUsedPercent)} used`,
    fmtPct(m.monthlyUsedPercent) && `month ${fmtPct(m.monthlyUsedPercent)} used`,
    fmtMoney(m.topupCredits) && `top-up ${fmtMoney(m.topupCredits)}`
  ].filter(Boolean);
  return parts.join(' · ') || 'no meters';
}

function ollamaLine(snap) {
  const m = snap?.metrics || {};
  const parts = [
    fmtMoney(m.usageCredits) && `credits ${fmtMoney(m.usageCredits)}`,
    fmtPct(m.weeklyUsedPercent) && `week ${fmtPct(m.weeklyUsedPercent)} used`,
    fmtPct(m.sessionUsedPercent) && `session ${fmtPct(m.sessionUsedPercent)} used`
  ].filter(Boolean);
  return parts.join(' · ') || 'no meters';
}

function antigravityLine(snap) {
  const m = snap?.metrics || {};
  const parts = [
    fmtPct(m.geminiFiveHourRemainingPercent) && `Gemini 5h ${fmtPct(m.geminiFiveHourRemainingPercent)} left`,
    fmtPct(m.geminiWeeklyRemainingPercent) && `Gemini week ${fmtPct(m.geminiWeeklyRemainingPercent)} left`,
    fmtPct(m.claudeFiveHourRemainingPercent) && `Claude 5h ${fmtPct(m.claudeFiveHourRemainingPercent)} left`,
    fmtPct(m.claudeWeeklyRemainingPercent) && `Claude week ${fmtPct(m.claudeWeeklyRemainingPercent)} left`
  ].filter(Boolean);
  return parts.join(' · ') || 'no meters';
}

function fikraLine(snap) {
  const m = snap?.metrics || {};
  const windowDays = Number.isInteger(Number(m.usageWindowDays)) && Number(m.usageWindowDays) > 0 ? Number(m.usageWindowDays) : 90;
  const hasUsage = m.usageStatus === 'ok';
  const parts = [
    m.walletStatus && m.walletStatus !== 'ok' ? 'wallet unavailable' : (fmtMoney(m.walletUsd) && `wallet ${fmtMoney(m.walletUsd)}`),
    fmtMoney(m.paidCreditUsd) && `paid ${fmtMoney(m.paidCreditUsd)}`,
    hasUsage && fmtMoney(m.usageCostUsd, 6) && `${windowDays}d ${fmtMoney(m.usageCostUsd, 6)}`,
    hasUsage && fmtNum(m.usageTotalTokens) && `${fmtNum(m.usageTotalTokens)} tokens`,
    hasUsage && fmtNum(m.usageRequests) && `${fmtNum(m.usageRequests)} requests`,
    hasUsage && fmtNum(m.usageCacheHitTokens) && `${fmtNum(m.usageCacheHitTokens)} cache-hit (separate)`,
    hasUsage && (m.lastUsageDate ? `last activity ${usageDate(m.lastUsageDate) || m.lastUsageDate}` : 'no activity in window'),
    !hasUsage ? (m.usageStatus ? 'usage unavailable' : 'usage not captured yet') : null,
    m.exhausted ? 'exhausted' : null
  ].filter(Boolean);
  return parts.join(' · ') || 'no meters';
}

function lineFor(provider, snap) {
  if (provider === 'cursor') return cursorLine(snap);
  if (provider === 'chatgpt' || provider === 'chatgpt2') return chatgptLine(snap);
  if (provider === 'nous') return nousLine(snap);
  if (provider === 'ollama') return ollamaLine(snap);
  if (provider === 'antigravity') return antigravityLine(snap);
  if (provider === 'fikra') return fikraLine(snap);
  return 'no meters';
}

function statusNote(status = {}) {
  if (!status.status || status.status === 'ok') return '';
  if (status.status === 'no_data') return 'no numeric data in range';
  if (status.status === 'auth_required') return 'sign-in needed';
  if (status.status === 'blocked') return 'security check';
  if (status.status === 'unavailable') return 'not reachable';
  if (status.status === 'unrecognized') return 'page not recognized';
  return status.status;
}

/**
 * @param {object} payload export or storage-shaped object
 * @returns {string}
 */
export function formatTelegramSummary(payload = {}) {
  const latest = payload.latest && Object.keys(payload.latest).length
    ? payload.latest
    : latestByProvider(payload.snapshots || []);
  const sourceStatus = payload.sourceStatus || {};
  const when = stamp(payload.lastSyncAt || payload.exportedAt) || 'unknown time';
  const host = payload.host ? ` · ${payload.host}` : '';
  const trigger = payload.lastSyncTrigger ? ` · ${payload.lastSyncTrigger}` : '';

  const lines = [`AI usage · ${when}${host}`];
  for (const id of PROVIDER_ORDER) {
    if (id === 'ollama' && payload.ollamaCloudEnabled !== true) continue;
    const snap = latest[id];
    const note = statusNote(sourceStatus[id]);
    const heading = [LABELS[id], snap?.account, snap?.plan].filter(Boolean).join(' · ');
    lines.push('');
    lines.push(heading);
    if (snap) lines.push(`· ${lineFor(id, snap)}`);
    else lines.push(`· ${note || 'no reading yet'}`);
    if (snap && note && sourceStatus[id]?.status !== 'ok') lines.push(`· ${note}`);
  }
  lines.push('');
  lines.push(`Sync${trigger}`);
  return lines.join('\n');
}

export function buildExportPayload({
  snapshots = [],
  sourceStatus = {},
  lastSyncAt = null,
  lastSyncTrigger = '',
  host = '',
  ollamaCloudEnabled = false,
  exportedAt = new Date().toISOString()
} = {}) {
  return {
    schema: 'ai-usage-monitor/v1',
    ollamaCloudEnabled,
    exportedAt,
    host,
    lastSyncAt,
    lastSyncTrigger,
    sourceStatus,
    latest: latestByProvider(snapshots),
    snapshotCount: Array.isArray(snapshots) ? snapshots.length : 0
  };
}
