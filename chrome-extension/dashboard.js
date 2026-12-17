import { getExtensionApi } from '../src/extension-api.mjs';
import { chooseBudgetRoute, headroomForSnapshot } from '../src/recommend.mjs';
import { collectFromLocalRelay, DEFAULT_RELAY_BASE, fetchRelayLatest } from '../src/export-latest.mjs';

let browser = null;
try {
  const candidate = getExtensionApi();
  if (candidate?.runtime?.sendMessage) browser = candidate;
} catch {
  browser = null;
}
const IS_EXTENSION = Boolean(browser);
const RELAY_BASE = IS_EXTENSION ? DEFAULT_RELAY_BASE : '';

const ALL_SOURCES = [
  { id: 'cursor', name: 'Cursor', blurb: 'Plan and model-use limits', color: '#586c7c', url: 'https://cursor.com/dashboard/spending' },
  { id: 'chatgpt', name: 'ChatGPT #1', blurb: 'Primary Codex / Work / Agents limits', color: '#25644a', url: 'https://chatgpt.com/settings/usage' },
  { id: 'chatgpt2', name: 'ChatGPT #2', blurb: 'Second Codex / Work / Agents limits', color: '#1b7a5d', directOnly: true, url: 'https://chatgpt.com/settings/usage', fixCommand: 'codex login' },
  { id: 'nous', name: 'Nous Hermes', blurb: 'Portal plan windows and top-up credits', color: '#3b5bdb', url: 'https://portal.nousresearch.com/manage-subscription', fixCommand: 'hermes portal' },
  { id: 'ollama', name: 'Ollama', blurb: 'Cloud plan and usage credits', color: '#a27842', url: 'https://ollama.com/dashboard' },
  { id: 'antigravity', name: 'Antigravity', blurb: 'Google AI Pro Gemini + Claude quotas via agy', color: '#0b57d0', directOnly: true, url: 'https://antigravity.google/', fixCommand: 'agy models' },
  { id: 'fikra', name: 'Fikra API', blurb: 'Wallet balance + 90-day API usage totals', color: '#b54708', directOnly: true, url: 'https://fikraapi.co.ke/account' }
];
let SOURCES = ALL_SOURCES.filter(source => source.id !== 'ollama');
const ACTIVE_SOURCE_IDS = new Set(ALL_SOURCES.map(source => source.id));
function applySettings(settings) {
  const enabled = settings?.ollamaCloudEnabled === true;
  SOURCES = ALL_SOURCES.filter(source => source.id !== 'ollama' || enabled);
  $('ollamaCloudEnabled').checked = enabled;
}
const $ = id => document.getElementById(id);
let dataCache = { snapshots: [], sourceStatus: {}, modelRoutes: [], autoSync: true, upload: null, hosts: {} };
let toastTimer;

const sleep = ms => new Promise(resolve => setTimeout(resolve, ms));

async function send(message) {
  if (!IS_EXTENSION) return { standalone: true };
  for (let attempt = 0; attempt < 2; attempt += 1) {
    try {
      return await browser.runtime.sendMessage(message);
    } catch (error) {
      const msg = String(error?.message || error);
      if (/Extension context invalidated/i.test(msg)) {
        if (!sessionStorage.getItem('aiUsageAutoReloaded')) {
          sessionStorage.setItem('aiUsageAutoReloaded', '1');
          location.reload();
        }
        return { error: 'Extension reloaded. Refreshing dashboard…' };
      }
      if (attempt === 0 && /Receiving end does not exist|Could not establish connection/i.test(msg)) {
        await sleep(300);
        continue;
      }
      return { error: msg };
    }
  }
  return { error: 'Extension worker unavailable.' };
}

async function fetchJson(path, options = {}) {
  try {
    const res = await fetch(`${RELAY_BASE}${path}`, {
      credentials: 'omit',
      ...options
    });
    if (!res.ok) return null;
    return await res.json().catch(() => null);
  } catch {
    return null;
  }
}

function escapeHTML(value) {
  return String(value ?? '').replace(/[&<>"']/g, c => ({ '&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;' }[c]));
}
function fmtNum(value, decimals = 0) {
  return value === null || value === undefined || !Number.isFinite(Number(value)) ? '—' : new Intl.NumberFormat('en-US', { maximumFractionDigits: decimals }).format(Number(value));
}
function fmtMoney(value, decimals = 2) { return value === null || value === undefined || !Number.isFinite(Number(value)) ? '—' : `$${Number(value).toFixed(decimals)}`; }
function stamp(value) {
  if (!value) return 'not synced yet';
  const date = new Date(value);
  return Number.isNaN(date.getTime()) ? 'not synced yet' : new Intl.DateTimeFormat('en-US', { month:'short', day:'numeric', hour:'numeric', minute:'2-digit' }).format(date);
}
function relativeAge(value) {
  if (!value) return '';
  const ms = Date.now() - Date.parse(value);
  if (!Number.isFinite(ms) || ms < 0) return 'just now';
  const mins = Math.round(ms / 60000);
  if (mins < 1) return 'just now';
  if (mins < 60) return `${mins}m ago`;
  const hours = Math.round(mins / 60);
  if (hours < 48) return `${hours}h ago`;
  return `${Math.round(hours / 24)}d ago`;
}
function usageDate(value) {
  const match = /^(\d{4})-(\d{2})-(\d{2})$/.exec(String(value || ''));
  if (!match) return '—';
  const date = new Date(Date.UTC(Number(match[1]), Number(match[2]) - 1, Number(match[3]), 12));
  return new Intl.DateTimeFormat('en-GB', { day:'numeric', month:'short', year:'numeric', timeZone:'UTC' }).format(date);
}
function currentMonth() {
  const d = new Date();
  return `${d.getFullYear()}-${String(d.getMonth() + 1).padStart(2, '0')}`;
}
function latestFor(sourceId) {
  return dataCache.snapshots.filter(s => s.provider === sourceId).sort((a,b) => String(b.capturedAt || '').localeCompare(String(a.capturedAt || '')))[0] || null;
}

function metric(label, value, note = '', bar = null) {
  let barHtml = '';
  if (bar && Number.isFinite(bar.percent)) {
    const pct = Math.max(0, Math.min(100, Number(bar.percent)));
    const headroom = bar.mode === 'used' ? 100 - pct : pct;
    const cls = headroom <= 15 ? 'low' : headroom <= 30 ? 'warn' : '';
    barHtml = `<div class="metric-bar"><div class="metric-bar-fill ${cls}" style="width:${pct}%"></div></div>`;
  }
  return `<div class="metric"><span class="metric-label">${escapeHTML(label)}</span><span class="metric-value">${escapeHTML(value)}</span>${barHtml}${note ? `<span class="metric-note">${escapeHTML(note)}</span>` : ''}</div>`;
}

function statusLabel(status) {
  return ({ ok: 'Connected', no_data: 'No data in range', auth_required: 'Sign-in needed', blocked: 'Security check', unavailable: 'Not reachable', unrecognized: 'Page not recognized', not_rendered: 'Usage page did not render' })[status] || 'Waiting for sync';
}

function sourceMetrics(snapshot, status = {}) {
  if (!snapshot) {
    if (status.status === 'no_data') return `<div class="empty-service">${escapeHTML(status.message || 'The provider did not display numeric usage for this range; no zero was recorded.')}</div>`;
    return `<div class="empty-service">No successful reading yet. Click Sync &amp; upload to pull fresh meters.</div>`;
  }
  const m = snapshot.metrics || {}, r = snapshot.resets || {};
  if (snapshot.provider === 'cursor') {
    return [
      metric('Cursor models', m.cursorModelsUsedPercent === null || m.cursorModelsUsedPercent === undefined ? '—' : `${fmtNum(m.cursorModelsUsedPercent,1)}% used`, '', Number.isFinite(m.cursorModelsUsedPercent) ? { percent: m.cursorModelsUsedPercent, mode: 'used' } : null),
      metric('Other models', m.otherModelsUsedPercent === null || m.otherModelsUsedPercent === undefined ? '—' : `${fmtNum(m.otherModelsUsedPercent,1)}% used`, '', Number.isFinite(m.otherModelsUsedPercent) ? { percent: m.otherModelsUsedPercent, mode: 'used' } : null),
      metric('Weekly use', m.weeklyUsedPercent === null || m.weeklyUsedPercent === undefined ? '—' : `${fmtNum(m.weeklyUsedPercent,1)}% used`, r.weekly ? `Resets ${r.weekly}` : '', Number.isFinite(m.weeklyUsedPercent) ? { percent: m.weeklyUsedPercent, mode: 'used' } : null),
      metric('On-demand', m.onDemandSpent === null || m.onDemandSpent === undefined ? '—' : `${fmtMoney(m.onDemandSpent)} / ${fmtMoney(m.onDemandLimit)}`, r.account ? `Plan resets ${r.account}` : '')
    ].join('');
  }
  if (snapshot.provider === 'chatgpt' || snapshot.provider === 'chatgpt2') {
    return [
      metric('5-hour limit', m.fiveHourRemainingPercent === null || m.fiveHourRemainingPercent === undefined ? '—' : `${fmtNum(m.fiveHourRemainingPercent,1)}% left`, r.fiveHour ? `Resets in ${r.fiveHour}` : '', Number.isFinite(m.fiveHourRemainingPercent) ? { percent: m.fiveHourRemainingPercent, mode: 'left' } : null),
      metric('Weekly limit', m.weeklyRemainingPercent === null || m.weeklyRemainingPercent === undefined ? '—' : `${fmtNum(m.weeklyRemainingPercent,1)}% left`, r.weekly ? `Resets in ${r.weekly}` : '', Number.isFinite(m.weeklyRemainingPercent) ? { percent: m.weeklyRemainingPercent, mode: 'left' } : null)
    ].join('');
  }
  if (snapshot.provider === 'nous') {
    return [
      metric('Today', m.dailyUsedPercent === null || m.dailyUsedPercent === undefined ? '—' : `${fmtNum(m.dailyUsedPercent,1)}% used`, r.daily ? `Resets in ${r.daily}` : '', Number.isFinite(m.dailyUsedPercent) ? { percent: m.dailyUsedPercent, mode: 'used' } : null),
      metric('This week', m.weeklyUsedPercent === null || m.weeklyUsedPercent === undefined ? '—' : `${fmtNum(m.weeklyUsedPercent,1)}% used`, r.weekly ? `Resets in ${r.weekly}` : '', Number.isFinite(m.weeklyUsedPercent) ? { percent: m.weeklyUsedPercent, mode: 'used' } : null),
      metric('This month', m.monthlyUsedPercent === null || m.monthlyUsedPercent === undefined ? '—' : `${fmtNum(m.monthlyUsedPercent,1)}% used`, r.monthly ? `Resets in ${r.monthly}` : '', Number.isFinite(m.monthlyUsedPercent) ? { percent: m.monthlyUsedPercent, mode: 'used' } : null),
      metric('Top-up credits', fmtMoney(m.topupCredits), r.renews ? `Renews ${r.renews}` : '')
    ].join('');
  }
  if (snapshot.provider === 'ollama') {
    return [
      metric('Usage credits', fmtMoney(m.usageCredits)),
      metric('Weekly usage', m.weeklyUsedPercent === null || m.weeklyUsedPercent === undefined ? '—' : `${fmtNum(m.weeklyUsedPercent,1)}% used`, r.weekly ? `Resets in ${r.weekly}` : '', Number.isFinite(m.weeklyUsedPercent) ? { percent: m.weeklyUsedPercent, mode: 'used' } : null),
      metric('Session usage', m.sessionUsedPercent === null || m.sessionUsedPercent === undefined ? '—' : `${fmtNum(m.sessionUsedPercent,1)}% used`, r.session ? `Resets in ${r.session}` : '', Number.isFinite(m.sessionUsedPercent) ? { percent: m.sessionUsedPercent, mode: 'used' } : null)
    ].join('');
  }
  if (snapshot.provider === 'antigravity') {
    return [
      metric('Gemini 5h', m.geminiFiveHourRemainingPercent === null || m.geminiFiveHourRemainingPercent === undefined ? '—' : `${fmtNum(m.geminiFiveHourRemainingPercent,1)}% left`, r.geminiFiveHour ? `Resets in ${r.geminiFiveHour}` : '', Number.isFinite(m.geminiFiveHourRemainingPercent) ? { percent: m.geminiFiveHourRemainingPercent, mode: 'left' } : null),
      metric('Gemini week', m.geminiWeeklyRemainingPercent === null || m.geminiWeeklyRemainingPercent === undefined ? '—' : `${fmtNum(m.geminiWeeklyRemainingPercent,1)}% left`, r.geminiWeekly ? `Resets in ${r.geminiWeekly}` : '', Number.isFinite(m.geminiWeeklyRemainingPercent) ? { percent: m.geminiWeeklyRemainingPercent, mode: 'left' } : null),
      metric('Claude/GPT 5h', m.claudeFiveHourRemainingPercent === null || m.claudeFiveHourRemainingPercent === undefined ? '—' : `${fmtNum(m.claudeFiveHourRemainingPercent,1)}% left`, r.claudeFiveHour ? `Resets in ${r.claudeFiveHour}` : '', Number.isFinite(m.claudeFiveHourRemainingPercent) ? { percent: m.claudeFiveHourRemainingPercent, mode: 'left' } : null),
      metric('Claude/GPT week', m.claudeWeeklyRemainingPercent === null || m.claudeWeeklyRemainingPercent === undefined ? '—' : `${fmtNum(m.claudeWeeklyRemainingPercent,1)}% left`, r.claudeWeekly ? `Resets in ${r.claudeWeekly}` : '', Number.isFinite(m.claudeWeeklyRemainingPercent) ? { percent: m.claudeWeeklyRemainingPercent, mode: 'left' } : null)
    ].join('');
  }
  if (snapshot.provider === 'fikra') {
    const hasUsage = m.usageStatus === 'ok';
    const windowDays = Number.isInteger(Number(m.usageWindowDays)) && Number(m.usageWindowDays) > 0 ? Number(m.usageWindowDays) : 90;
    const walletNote = m.walletStatus && m.walletStatus !== 'ok'
      ? `Wallet unavailable${m.walletMessage ? `: ${m.walletMessage}` : ''}`
      : null;
    const balanceNote = [
      walletNote,
      m.paidCreditUsd === null || m.paidCreditUsd === undefined ? null : `Paid ${fmtMoney(m.paidCreditUsd)}`,
      m.freeRemainingUsd === null || m.freeRemainingUsd === undefined ? null : `Free ${fmtMoney(m.freeRemainingUsd)}`,
      m.exhausted ? 'Exhausted' : null
    ].filter(Boolean).join(' · ');
    const usageMessage = m.usageMessage || (m.usageStatus ? 'Usage report unavailable.' : 'Usage totals not captured yet; click Sync.');
    const tokenNote = `${fmtNum(m.usagePromptTokens)} in · ${fmtNum(m.usageCompletionTokens)} out · ${fmtNum(m.usageCacheHitTokens)} cache`;
    const requestsNote = m.lastUsageDate ? `Latest activity ${usageDate(m.lastUsageDate)}` : 'No usage date in the returned window';
    return [
      metric('Wallet balance', fmtMoney(m.walletUsd), balanceNote),
      metric(`API cost · ${windowDays}d`, hasUsage ? fmtMoney(m.usageCostUsd, 4) : 'Unavailable', hasUsage ? 'Rolling reported usage cost' : usageMessage),
      metric(`Tokens · ${windowDays}d`, hasUsage ? fmtNum(m.usageTotalTokens) : 'Unavailable', hasUsage ? tokenNote : usageMessage),
      metric(`Requests · ${windowDays}d`, hasUsage ? fmtNum(m.usageRequests) : 'Unavailable', hasUsage ? requestsNote : usageMessage)
    ].join('');
  }
  return `<div class="empty-service">No recognized usage fields.</div>`;
}

function readingIsCurrent(snapshot, status) {
  return status?.status === 'ok' && Date.now() - Date.parse(snapshot?.capturedAt) <= 3 * 60 * 60 * 1000;
}

function renderSummaryStrip() {
  const strip = $('summaryStrip');
  if (!strip) return;

  const ranked = [];
  for (const source of SOURCES) {
    const snap = latestFor(source.id);
    const st = dataCache.sourceStatus[source.id] || {};
    if (!snap || !readingIsCurrent(snap, st)) continue;
    const headroom = headroomForSnapshot(snap);
    if (headroom !== null) {
      ranked.push({ source, snap, headroom });
    }
  }
  ranked.sort((a, b) => b.headroom - a.headroom);

  const best = ranked[0];
  const low = ranked.filter(item => item.headroom <= 20);
  const needsAuth = SOURCES.filter(s => (dataCache.sourceStatus[s.id]?.status === 'auth_required'));
  const fikraSnap = latestFor('fikra');
  const fikraWallet = fikraSnap?.metrics?.walletUsd;

  const bestHtml = best
    ? `<div class="summary-card ok">
         <span class="summary-label">Most headroom right now</span>
         <span class="summary-value">${escapeHTML(best.source.name)} · ${fmtNum(best.headroom, 0)}% spare</span>
         <span class="summary-note">${ranked.slice(1, 3).map(r => `${escapeHTML(r.source.name)} ${fmtNum(r.headroom, 0)}%`).join(' · ') || 'Tightest reported window'}${Number.isFinite(fikraWallet) ? ` · Fikra ${fmtMoney(fikraWallet)}` : ''}</span>
       </div>`
    : `<div class="summary-card">
         <span class="summary-label">Most headroom right now</span>
         <span class="summary-value">Waiting for fresh sync</span>
         <span class="summary-note">Click Sync &amp; upload to rank available limits.</span>
       </div>`;

  const watchItems = [
    ...low.map(item => `${item.source.name} (${fmtNum(item.headroom, 0)}% left)`),
    ...needsAuth.map(s => `${s.name} needs one-time login`)
  ];
  const watchHtml = watchItems.length
    ? `<div class="summary-card warn">
         <span class="summary-label">Attention / Low headroom</span>
         <span class="summary-value">${escapeHTML(watchItems[0])}</span>
         <span class="summary-note">${escapeHTML(watchItems.slice(1).join(' · ') || 'Everything else has comfortable headroom.')}</span>
       </div>`
    : `<div class="summary-card ok">
         <span class="summary-label">Attention / Low headroom</span>
         <span class="summary-value">All clear</span>
         <span class="summary-note">No metered accounts below 20% headroom or waiting on login.</span>
       </div>`;

  const upload = dataCache.upload;
  const hostList = Object.entries(dataCache.hosts || {})
    .sort((a, b) => String(b[1]).localeCompare(String(a[1])))
    .map(([h, ts]) => `${h.toUpperCase()} ${relativeAge(ts)}`)
    .join(' · ');
  const uploadHtml = upload?.ok
    ? `<div class="summary-card ok">
         <span class="summary-label">Contabo auto-upload</span>
         <span class="summary-value">Synced ${escapeHTML(relativeAge(upload.lastPublishedAt))}</span>
         <span class="summary-note">${escapeHTML(hostList || `Uploaded via ${upload.host || 'contabo'}`)}</span>
       </div>`
    : upload?.pending
      ? `<div class="summary-card warn">
           <span class="summary-label">Contabo auto-upload</span>
           <span class="summary-value">Retrying automatically…</span>
           <span class="summary-note">${escapeHTML(upload.lastError || 'Will upload as soon as Contabo is reachable.')}</span>
         </div>`
      : `<div class="summary-card">
           <span class="summary-label">Contabo auto-upload</span>
           <span class="summary-value">${upload?.lastPublishedAt ? `Last synced ${escapeHTML(relativeAge(upload.lastPublishedAt))}` : 'Ready'}</span>
           <span class="summary-note">${escapeHTML(hostList || 'Auto-merges across Mac and HP every 30m.')}</span>
         </div>`;

  strip.innerHTML = bestHtml + watchHtml + uploadHtml;
}

function renderServices() {
  $('services').innerHTML = SOURCES.map(source => {
    const snapshot = latestFor(source.id);
    const status = dataCache.sourceStatus[source.id] || {};
    const current = readingIsCurrent(snapshot, status);
    const statusText = status.status === 'ok' && !current ? 'Out of date' : statusLabel(status.status);
    const updated = snapshot ? `${current ? 'Updated' : 'Last good reading'} ${stamp(snapshot.capturedAt)} (${relativeAge(snapshot.capturedAt)})` : status.attemptedAt ? `Checked ${stamp(status.attemptedAt)}` : 'Not checked';
    const planParts = [snapshot?.account, snapshot?.plan].filter(Boolean);
    const planLabel = planParts.length ? planParts.join(' · ') : source.blurb;
    const isDirect = snapshot?.via === 'direct_api' || status?.via === 'direct_api';
    const hostTag = snapshot?.host || status?.host || '';
    const viaLabel = [isDirect ? 'Direct API' : 'Browser', hostTag].filter(Boolean).join(' · ');
    const viaPill = `<span class="via-pill">${escapeHTML(viaLabel)}</span>`;
    const plan = `<span class="service-plan">${escapeHTML(planLabel)}${viaPill}</span>`;
    const showWarning = status.status && status.status !== 'ok' && !(status.status === 'no_data' && !snapshot);
    const fixCmd = status.status === 'auth_required' && source.fixCommand
      ? `<div class="cmd-chip"><span>${escapeHTML(source.fixCommand)}</span><button type="button" data-copy-cmd="${escapeHTML(source.fixCommand)}">Copy</button></div>`
      : '';
    const warning = showWarning
      ? `<div class="empty-service">${escapeHTML(status.message || statusText)}${fixCmd}</div>`
      : '';
    const actionButton = !current && (!source.directOnly || status.status === 'auth_required')
      ? `<button class="text-button" data-open-source="${source.id}" type="button">Open ${source.name}</button>`
      : '';
    return `<article class="service" style="--tone:${source.color}">
      <div class="service-name"><span class="dot"></span><div><strong>${source.name}</strong><small>${escapeHTML(snapshot?.account || source.blurb)}</small></div></div>
      <div class="service-body"><div class="service-top">${plan}<span class="service-updated">${escapeHTML(updated)}</span></div><div class="metrics">${sourceMetrics(snapshot,status)}</div>${warning}</div>
      <div class="service-action"><span class="status ${escapeHTML(status.status || 'stale')}">${escapeHTML(statusText)}</span>${actionButton}</div>
    </article>`;
  }).join('');
}

function monthSnapshots() {
  const month = $('monthFilter').value || currentMonth();
  return dataCache.snapshots.filter(s => ACTIVE_SOURCE_IDS.has(s.provider) && String(s.capturedAt || '').startsWith(month)).sort((a,b) => String(b.capturedAt || '').localeCompare(String(a.capturedAt || '')));
}

function snapshotSummary(s) {
  const m=s.metrics||{};
  if(s.provider==='cursor') return `Cursor ${fmtNum(m.cursorModelsUsedPercent,1)}% · other ${fmtNum(m.otherModelsUsedPercent,1)}% · week ${fmtNum(m.weeklyUsedPercent,1)}%`;
  if(s.provider==='chatgpt'||s.provider==='chatgpt2') return `5h ${fmtNum(m.fiveHourRemainingPercent,1)}% left · week ${fmtNum(m.weeklyRemainingPercent,1)}% left`;
  if (s.provider==='nous') return `Today ${fmtNum(m.dailyUsedPercent,1)}% · week ${fmtNum(m.weeklyUsedPercent,1)}% · month ${fmtNum(m.monthlyUsedPercent,1)}% · top-up ${fmtMoney(m.topupCredits)}`;
  if (s.provider==='ollama') return `Credits ${fmtMoney(m.usageCredits)} · week ${fmtNum(m.weeklyUsedPercent,1)}% · session ${fmtNum(m.sessionUsedPercent,1)}%`;
  if (s.provider==='antigravity') return `Gemini 5h ${fmtNum(m.geminiFiveHourRemainingPercent,1)}% · week ${fmtNum(m.geminiWeeklyRemainingPercent,1)}% · Claude 5h ${fmtNum(m.claudeFiveHourRemainingPercent,1)}% · week ${fmtNum(m.claudeWeeklyRemainingPercent,1)}%`;
  if (s.provider==='fikra') {
    const wallet = m.walletStatus && m.walletStatus !== 'ok' ? 'Wallet unavailable' : `Wallet ${fmtMoney(m.walletUsd)}${m.exhausted ? ' · exhausted' : ''}`;
    if (m.usageStatus !== 'ok') return `${wallet} · ${m.usageStatus ? 'usage unavailable' : 'usage not captured yet'}`;
    const days = Number.isInteger(Number(m.usageWindowDays)) && Number(m.usageWindowDays) > 0 ? Number(m.usageWindowDays) : 90;
    return `${wallet} · ${days}d cost ${fmtMoney(m.usageCostUsd,4)} · ${fmtNum(m.usageTotalTokens)} tokens · ${fmtNum(m.usageRequests)} requests`;
  }
  return 'Usage snapshot';
}

function renderHistory() {
  const snapshots=monthSnapshots();
  if(!snapshots.length){$('history').innerHTML='<div class="empty">No snapshots for this month. Readings are saved automatically on each sync.</div>';return;}
  $('history').innerHTML=`<table><thead><tr><th>Captured</th><th>Account</th><th>Reading</th></tr></thead><tbody>${snapshots.slice(0,100).map(s=>`<tr><td class="mono">${escapeHTML(stamp(s.capturedAt))}</td><td>${escapeHTML(SOURCES.find(p=>p.id===s.provider)?.name||s.provider)}${s.account?` (${escapeHTML(s.account)})`:''}</td><td>${escapeHTML(snapshotSummary(s))}</td></tr>`).join('')}</tbody></table>`;
}

function renderRoutes() {
  const routes=dataCache.modelRoutes||[];
  if(!routes.length){$('routes').innerHTML='<div class="empty">Add a primary and optional backup. The monitor suggests the backup only when both services have measured headroom and the backup has more.</div>';return;}
  const current=SOURCES.map(({id})=>latestFor(id)).filter(s=>s && readingIsCurrent(s,dataCache.sourceStatus[s.provider]));
  $('routes').innerHTML=routes.map(route=>{
    const decision=chooseBudgetRoute(route,current);
    const usingBackup=decision.selection==='backup';
    const selectedModel=usingBackup?route.backupModel:route.primaryModel;
    const selectedProvider=usingBackup?route.backupProvider:route.primaryProvider;
    const status={
      primary_budget_unknown:'No current cap reading for primary service; keep your preference.',
      primary_has_headroom:`Primary has ${fmtNum(decision.primaryHeadroom,1)}% headroom in its tightest reported window.`,
      no_backup:`Primary has ${fmtNum(decision.primaryHeadroom,1)}% headroom; no backup is set.`,
      backup_budget_unknown:`Primary has ${fmtNum(decision.primaryHeadroom,1)}% headroom; backup budget is unknown, so no switch is suggested.`,
      backup_has_more_headroom:`Primary has ${fmtNum(decision.primaryHeadroom,1)}%; backup has ${fmtNum(decision.backupHeadroom,1)}% headroom.`,
      backup_not_better:`Primary has ${fmtNum(decision.primaryHeadroom,1)}% headroom; backup has no more measured headroom.`
    }[decision.reason];
    return `<article class="route"><div class="route-head"><div><div class="route-purpose">${escapeHTML(route.purpose)}</div><div class="route-choice">Use ${escapeHTML(selectedModel)} <small>· ${escapeHTML(SOURCES.find(s=>s.id===selectedProvider)?.name||selectedProvider)}</small></div></div><div class="route-status">${escapeHTML(status)}</div></div><div class="route-sub">Primary: ${escapeHTML(route.primaryModel)} (${escapeHTML(SOURCES.find(s=>s.id===route.primaryProvider)?.name||route.primaryProvider)})${route.backupModel?` · Backup: ${escapeHTML(route.backupModel)} (${escapeHTML(SOURCES.find(s=>s.id===route.backupProvider)?.name||route.backupProvider)})`:''}<button class="delete" type="button" data-delete-route="${escapeHTML(route.id)}" aria-label="Delete route">×</button></div></article>`;
  }).join('');
}

const triggerLabel = trigger => ({manual:'manual',hourly:'hourly alarm',relay_hourly:'auto 30m',direct_api:'direct API',dashboard:'manual sync',startup:'browser start',install:'extension reload',recovery:'automatic recovery',wake:'wake from idle'})[trigger] || 'check';

function renderUploadPill() {
  const pill = $('uploadPill');
  if (!pill) return;
  const u = dataCache.upload;
  if (u?.ok) {
    pill.className = 'pill ok';
    pill.innerHTML = `<span class="pill-dot"></span><span>Auto-upload ON · ${escapeHTML(relativeAge(u.lastPublishedAt))}</span>`;
  } else if (u?.pending) {
    pill.className = 'pill warn';
    pill.innerHTML = `<span class="pill-dot"></span><span>Upload retrying…</span>`;
  } else {
    pill.className = 'pill';
    pill.innerHTML = `<span class="pill-dot"></span><span>Local relay active</span>`;
  }
}

function renderSyncStatus() {
  renderUploadPill();
  const last=dataCache.lastSyncAt;
  const trigger=triggerLabel(dataCache.lastSyncTrigger);
  const currentCount=SOURCES.filter(({id})=>readingIsCurrent(latestFor(id),dataCache.sourceStatus[id])).length;
  const lastSync=last?`Last check ${stamp(last)} (${trigger}) · ${currentCount}/${SOURCES.length} fresh`:'No account check yet';
  if (!IS_EXTENSION) {
    $('autoSyncWrap')?.classList.add('hidden');
    $('syncStatus').textContent = dataCache.syncing ? 'Syncing & merging with Contabo…' : `${lastSync} · auto-sync every 30m`;
  } else {
    const alarm=dataCache.hourlyAlarm;
    const alarmStatus=dataCache.autoSync===false?'browser sync paused':dataCache.schedulerError?'hourly alarm setup failed':!alarm?'hourly alarm missing':alarm.scheduledTime?`next browser check ${stamp(alarm.scheduledTime)}`:'hourly alarm scheduled';
    $('syncStatus').textContent=dataCache.syncing?`Syncing accounts… · ${alarmStatus}`:`${lastSync} · ${alarmStatus}`;
    $('autoSync').checked=dataCache.autoSync!==false;
  }
  $('syncButton').disabled=Boolean(dataCache.syncing);
  $('syncButton').textContent=dataCache.syncing?'Syncing…':'Sync & upload';
  const error=dataCache.schedulerError||dataCache.syncError;
  $('syncFooter').textContent=error?`Sync issue: ${error}`:'Background relay auto-collects every 30m, refreshes OAuth tokens, and merges to Contabo automatically.';
  const hourly=dataCache.lastHourlyCheck;
  $('scheduledResult').textContent=hourly?`Last browser hourly check: ${stamp(hourly.completedAt)}, ${hourly.readings}/${SOURCES.length} fresh readings.`:(IS_EXTENSION?'No completed browser hourly check recorded yet.':'Running directly on local relay (http://127.0.0.1:8792/) — no Chrome extension required.');
  const u=dataCache.upload;
  $('deliveryStatus').textContent=u?.ok?`Contabo synced ${stamp(u.lastPublishedAt)} via ${u.host||'contabo'}.`:u?.pending?`Contabo upload pending (${u.lastError||'retrying'}).`:'Connected to local relay (127.0.0.1:8792).';
  $('recentChecks').innerHTML=(dataCache.recentChecks||[]).slice(0,6).map(check=>`<li>${escapeHTML(stamp(check.completedAt))} · ${escapeHTML(triggerLabel(check.trigger))} · ${escapeHTML(check.readings)}/${SOURCES.length} fresh readings</li>`).join('');
}

function render() { renderSyncStatus(); renderSummaryStrip(); renderServices(); renderHistory(); renderRoutes(); }

function mergeRelayData(base, relay) {
  if (!relay || typeof relay !== 'object') return base;
  const snapshots = Array.isArray(base.snapshots) ? base.snapshots.slice() : [];
  const seen = new Set(snapshots.map(s => `${s?.provider}|${s?.capturedAt}`));
  const latestLocal = {};
  for (const snap of snapshots) {
    if (!snap?.provider) continue;
    const prev = latestLocal[snap.provider];
    if (!prev || String(snap.capturedAt || '') > String(prev.capturedAt || '')) latestLocal[snap.provider] = snap;
  }
  for (const [provider, snap] of Object.entries(relay.latest || {})) {
    if (!snap?.capturedAt) continue;
    const key = `${snap.provider || provider}|${snap.capturedAt}`;
    if (!seen.has(key)) {
      snapshots.push(snap);
      seen.add(key);
    }
    const prev = latestLocal[provider];
    if (!prev || String(snap.capturedAt) > String(prev.capturedAt || '')) latestLocal[provider] = snap;
  }
  const sourceStatus = { ...(base.sourceStatus || {}) };
  for (const [provider, status] of Object.entries(relay.sourceStatus || {})) {
    if (!status?.attemptedAt) continue;
    const prev = sourceStatus[provider];
    if (!prev || String(status.attemptedAt) >= String(prev.attemptedAt || '') || (status.status === 'ok' && prev.status !== 'ok')) {
      sourceStatus[provider] = status;
    }
  }
  const lastSyncAt = String(relay.lastSyncAt || '') > String(base.lastSyncAt || '') ? relay.lastSyncAt : base.lastSyncAt;
  const lastSyncTrigger = lastSyncAt === relay.lastSyncAt ? (relay.lastSyncTrigger || base.lastSyncTrigger) : base.lastSyncTrigger;
  return {
    ...base,
    snapshots,
    sourceStatus,
    lastSyncAt,
    lastSyncTrigger,
    upload: relay.upload || base.upload,
    hosts: relay.hosts || base.hosts,
    lastExportResult: base.lastExportResult || { ok: true, reason: 'relay' }
  };
}

async function loadData({repair=false}={}) {
  const settings = await fetchJson('/settings');
  const stored = IS_EXTENSION ? await browser.storage.local.get('ollamaCloudEnabled') : {};
  applySettings(settings || stored);
  if (!IS_EXTENSION) {
    const [relay, hist, routesRes] = await Promise.all([
      fetchJson('/latest'),
      fetchJson('/history'),
      fetchJson('/routes')
    ]);
    if (Array.isArray(hist?.snapshots)) {
      dataCache.snapshots = hist.snapshots;
    }
    if (Array.isArray(routesRes?.routes)) {
      dataCache.modelRoutes = routesRes.routes;
    }
    if (relay) {
      dataCache = mergeRelayData({ ...dataCache, syncError: '' }, relay);
    } else {
      dataCache = { ...dataCache, syncError: 'Local relay not reachable on 127.0.0.1:8792.' };
    }
    render();
    return;
  }
  const [data, relay] = await Promise.all([
    send({type:'get-data',repair}),
    fetchRelayLatest()
  ]);
  if(data?.error){dataCache={...dataCache,syncError:data.error};}
  else if(data)dataCache={...dataCache,...data,syncError:data.syncError||''};
  if (relay) dataCache = mergeRelayData(dataCache, relay);
  sessionStorage.removeItem('aiUsageAutoReloaded');
  render();
}

function toast(message) {
  const node=$('toast');node.textContent=message;node.classList.add('show');clearTimeout(toastTimer);toastTimer=setTimeout(()=>node.classList.remove('show'),2800);
}
function providerOptions() {
  return SOURCES.map(s=>`<option value="${s.id}">${escapeHTML(s.name)}</option>`).join('');
}
function downloadJSON(name, value) {
  const blob=new Blob([JSON.stringify(value,null,2)],{type:'application/json'});
  const link=document.createElement('a');link.href=URL.createObjectURL(blob);link.download=name;link.click();setTimeout(()=>URL.revokeObjectURL(link.href),1000);
}

$('monthFilter').value=currentMonth();
$('primaryProvider').innerHTML=providerOptions();
$('backupProvider').innerHTML=providerOptions();
$('monthFilter').addEventListener('change',renderHistory);

$('syncButton').addEventListener('click',async()=>{
  dataCache.syncing = true;
  renderSyncStatus();
  let errMsg = '';
  if (!IS_EXTENSION) {
    const synced = await fetchJson('/sync', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ trigger: 'dashboard' })
    });
    if (!synced?.ok) errMsg = synced?.error || 'Sync failed — check local relay.';
  } else {
    const workerResult = await send({type:'sync-now'});
    if (workerResult?.error) {
      const directFallback = await collectFromLocalRelay({force:true,trigger:'dashboard'});
      if (!directFallback?.ok) errMsg = workerResult.error;
    }
  }
  dataCache.syncing = false;
  await loadData();
  const okCount = SOURCES.filter(({id}) => readingIsCurrent(latestFor(id), dataCache.sourceStatus[id])).length;
  toast(errMsg || `${okCount}/${SOURCES.length} accounts up to date${dataCache.upload?.ok ? ' · uploaded to Contabo' : ''}.`);
});

$('ollamaCloudEnabled').addEventListener('change', async event => {
  const enabled = event.target.checked;
  const saved = await fetchJson('/settings', { method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify({ ollamaCloudEnabled: enabled }) });
  if (IS_EXTENSION) await send({ type: 'set-ollama-cloud', enabled });
  if (!saved && !IS_EXTENSION) { toast('Could not save Ollama Cloud setting.'); await loadData(); return; }
  await loadData();
});

$('autoSync').addEventListener('change',async event=>{
  if (!IS_EXTENSION) return;
  const response=await send({type:'set-auto-sync',enabled:event.target.checked});
  if(response.error)toast(response.error);else toast(event.target.checked?'Hourly sync enabled.':'Hourly sync paused.');
  await loadData();
});

$('services').addEventListener('click',event=>{
  const copyBtn = event.target.closest('[data-copy-cmd]');
  if (copyBtn) {
    const cmd = copyBtn.dataset.copyCmd || '';
    navigator.clipboard?.writeText(cmd).then(() => toast(`Copied: ${cmd}`), () => toast(cmd));
    return;
  }
  const button=event.target.closest('[data-open-source]');
  if(!button)return;
  if (!IS_EXTENSION) {
    const src = SOURCES.find(s => s.id === button.dataset.openSource);
    if (src?.url) window.open(src.url, '_blank', 'noopener');
    return;
  }
  send({type:'open-source',source:button.dataset.openSource}).then(response=>toast(response.error||'Opened the usage page. Sign in if asked, then Sync & upload.'));
});

$('routeForm').addEventListener('submit',async event=>{
  event.preventDefault();const formEl=event.currentTarget;const fd=new FormData(formEl);
  const route={id:crypto.randomUUID(),purpose:String(fd.get('purpose')).trim(),primaryModel:String(fd.get('primaryModel')).trim(),primaryProvider:String(fd.get('primaryProvider')),backupModel:String(fd.get('backupModel')||'').trim(),backupProvider:String(fd.get('backupProvider'))};
  const routes=[...(dataCache.modelRoutes||[]),route];
  if (!IS_EXTENSION) {
    const saved = await fetchJson('/routes', { method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify({ routes }) });
    if (!saved?.ok) { toast('Could not save route.'); return; }
  } else {
    const response=await send({type:'save-model-routes',routes});
    if(response.error){toast(response.error);return;}
  }
  formEl.reset();await loadData();toast('Model route saved.');
});

$('routes').addEventListener('click',async event=>{
  const button=event.target.closest('[data-delete-route]');if(!button)return;
  const routes=(dataCache.modelRoutes||[]).filter(r=>r.id!==button.dataset.deleteRoute);
  if (!IS_EXTENSION) {
    await fetchJson('/routes', { method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify({ routes }) });
  } else {
    await send({type:'save-model-routes',routes});
  }
  await loadData();toast('Route removed.');
});

$('exportButton').addEventListener('click',()=>downloadJSON(`ai-usage-snapshots-${currentMonth()}.json`,{exportedAt:new Date().toISOString(),snapshots:dataCache.snapshots||[],sourceStatus:dataCache.sourceStatus||{},modelRoutes:dataCache.modelRoutes||[]}));
$('exportMonth').addEventListener('click',()=>downloadJSON(`ai-usage-${$('monthFilter').value}.json`,{month:$('monthFilter').value,snapshots:monthSnapshots()}));

if (IS_EXTENSION) {
  let refreshTimer;
  browser.storage.onChanged.addListener((_, area)=>{
    if(area!=='local')return;
    clearTimeout(refreshTimer);
    refreshTimer=setTimeout(()=>loadData(),75);
  });
  $('buildVersion').textContent=`v${browser.runtime.getManifest().version} · extension`;
} else {
  fetchJson('/manifest.json').then(m => {
    $('buildVersion').textContent = m?.version ? `v${m.version} · local web app` : 'local web app';
  });
}

loadData({repair:true});
setInterval(()=>loadData(),60*1000);
