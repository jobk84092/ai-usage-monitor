import { getExtensionApi } from '../src/extension-api.mjs';
import { chooseBudgetRoute } from '../src/recommend.mjs';
import { collectFromLocalRelay, fetchRelayLatest } from '../src/export-latest.mjs';

const browser = getExtensionApi();
const SOURCES = [
  { id: 'cursor', name: 'Cursor', blurb: 'Plan and model-use limits', color: '#586c7c' },
  { id: 'chatgpt', name: 'ChatGPT #1', blurb: 'Primary Codex / Work / Agents limits', color: '#25644a' },
  { id: 'chatgpt2', name: 'ChatGPT #2', blurb: 'Second Codex / Work / Agents limits', color: '#1b7a5d', directOnly: true },
  { id: 'nous', name: 'Nous Hermes', blurb: 'Portal plan windows and top-up credits', color: '#3b5bdb' },
  { id: 'ollama', name: 'Ollama', blurb: 'Cloud plan and usage credits', color: '#a27842' },
  { id: 'antigravity', name: 'Antigravity', blurb: 'Google AI Pro Gemini + Claude quotas via agy', color: '#0b57d0', directOnly: true },
  { id: 'fikra', name: 'Fikra API', blurb: 'Prepaid wallet for Hermes cron / Contabo', color: '#b54708', directOnly: true }
];
const ACTIVE_SOURCE_IDS = new Set(SOURCES.map(source => source.id));
const $ = id => document.getElementById(id);
let dataCache = { snapshots: [], sourceStatus: {}, modelRoutes: [], autoSync: true };
let toastTimer;

const sleep = ms => new Promise(resolve => setTimeout(resolve, ms));

async function send(message) {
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

function escapeHTML(value) {
  return String(value ?? '').replace(/[&<>"']/g, c => ({ '&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;' }[c]));
}
function fmtNum(value, decimals = 0) {
  return value === null || value === undefined || !Number.isFinite(Number(value)) ? '—' : new Intl.NumberFormat('en-US', { maximumFractionDigits: decimals }).format(Number(value));
}
function fmtMoney(value) { return value === null || value === undefined ? '—' : `$${Number(value).toFixed(2)}`; }
function stamp(value) {
  if (!value) return 'not synced yet';
  const date = new Date(value);
  return Number.isNaN(date.getTime()) ? 'not synced yet' : new Intl.DateTimeFormat('en-US', { month:'short', day:'numeric', hour:'numeric', minute:'2-digit' }).format(date);
}
function currentMonth() {
  const d = new Date();
  return `${d.getFullYear()}-${String(d.getMonth() + 1).padStart(2, '0')}`;
}
function latestFor(sourceId) {
  return dataCache.snapshots.filter(s => s.provider === sourceId).sort((a,b) => String(b.capturedAt || '').localeCompare(String(a.capturedAt || '')))[0] || null;
}
function metric(label, value, note = '') {
  return `<div class="metric"><span class="metric-label">${escapeHTML(label)}</span><span class="metric-value">${escapeHTML(value)}</span>${note ? `<span class="metric-note">${escapeHTML(note)}</span>` : ''}</div>`;
}
function statusLabel(status) {
  return ({ ok: 'Connected', no_data: 'No data in range', auth_required: 'Sign-in needed', blocked: 'Security check', unavailable: 'Not reachable', unrecognized: 'Page not recognized', not_rendered: 'Usage page did not render' })[status] || 'Waiting for sync';
}
function sourceMetrics(snapshot, status = {}) {
  if (!snapshot) {
    if (status.status === 'no_data') return `<div class="empty-service">${escapeHTML(status.message || 'The provider did not display numeric usage for this range; no zero was recorded.')}</div>`;
    return `<div class="empty-service">No successful reading yet. Click Sync now to pull fresh meters.</div>`;
  }
  const m = snapshot.metrics || {}, r = snapshot.resets || {};
  if (snapshot.provider === 'cursor') {
    return [
      metric('Cursor models', m.cursorModelsUsedPercent === null || m.cursorModelsUsedPercent === undefined ? '—' : `${fmtNum(m.cursorModelsUsedPercent,1)}% used`),
      metric('Other models', m.otherModelsUsedPercent === null || m.otherModelsUsedPercent === undefined ? '—' : `${fmtNum(m.otherModelsUsedPercent,1)}% used`),
      metric('Weekly use', m.weeklyUsedPercent === null || m.weeklyUsedPercent === undefined ? '—' : `${fmtNum(m.weeklyUsedPercent,1)}% used`, r.weekly ? `Resets ${r.weekly}` : ''),
      metric('On-demand', m.onDemandSpent === null || m.onDemandSpent === undefined ? '—' : `${fmtMoney(m.onDemandSpent)} / ${fmtMoney(m.onDemandLimit)}`, r.account ? `Plan resets ${r.account}` : '')
    ].join('');
  }
  if (snapshot.provider === 'chatgpt' || snapshot.provider === 'chatgpt2') {
    return [
      metric('5-hour limit', m.fiveHourRemainingPercent === null || m.fiveHourRemainingPercent === undefined ? '—' : `${fmtNum(m.fiveHourRemainingPercent,1)}% left`, r.fiveHour ? `Resets in ${r.fiveHour}` : ''),
      metric('Weekly limit', m.weeklyRemainingPercent === null || m.weeklyRemainingPercent === undefined ? '—' : `${fmtNum(m.weeklyRemainingPercent,1)}% left`, r.weekly ? `Resets in ${r.weekly}` : '')
    ].join('');
  }
  if (snapshot.provider === 'nous') {
    return [
      metric('Today', m.dailyUsedPercent === null || m.dailyUsedPercent === undefined ? '—' : `${fmtNum(m.dailyUsedPercent,1)}% used`, r.daily ? `Resets in ${r.daily}` : ''),
      metric('This week', m.weeklyUsedPercent === null || m.weeklyUsedPercent === undefined ? '—' : `${fmtNum(m.weeklyUsedPercent,1)}% used`, r.weekly ? `Resets in ${r.weekly}` : ''),
      metric('This month', m.monthlyUsedPercent === null || m.monthlyUsedPercent === undefined ? '—' : `${fmtNum(m.monthlyUsedPercent,1)}% used`, r.monthly ? `Resets in ${r.monthly}` : ''),
      metric('Top-up credits', fmtMoney(m.topupCredits), r.renews ? `Renews ${r.renews}` : '')
    ].join('');
  }
  if (snapshot.provider === 'ollama') {
    return [
      metric('Usage credits', fmtMoney(m.usageCredits)),
      metric('Weekly usage', m.weeklyUsedPercent === null || m.weeklyUsedPercent === undefined ? '—' : `${fmtNum(m.weeklyUsedPercent,1)}% used`, r.weekly ? `Resets in ${r.weekly}` : ''),
      metric('Session usage', m.sessionUsedPercent === null || m.sessionUsedPercent === undefined ? '—' : `${fmtNum(m.sessionUsedPercent,1)}% used`, r.session ? `Resets in ${r.session}` : '')
    ].join('');
  }
  if (snapshot.provider === 'antigravity') {
    return [
      metric('Gemini 5h', m.geminiFiveHourRemainingPercent === null || m.geminiFiveHourRemainingPercent === undefined ? '—' : `${fmtNum(m.geminiFiveHourRemainingPercent,1)}% left`, r.geminiFiveHour ? `Resets in ${r.geminiFiveHour}` : ''),
      metric('Gemini week', m.geminiWeeklyRemainingPercent === null || m.geminiWeeklyRemainingPercent === undefined ? '—' : `${fmtNum(m.geminiWeeklyRemainingPercent,1)}% left`, r.geminiWeekly ? `Resets in ${r.geminiWeekly}` : ''),
      metric('Claude/GPT 5h', m.claudeFiveHourRemainingPercent === null || m.claudeFiveHourRemainingPercent === undefined ? '—' : `${fmtNum(m.claudeFiveHourRemainingPercent,1)}% left`, r.claudeFiveHour ? `Resets in ${r.claudeFiveHour}` : ''),
      metric('Claude/GPT week', m.claudeWeeklyRemainingPercent === null || m.claudeWeeklyRemainingPercent === undefined ? '—' : `${fmtNum(m.claudeWeeklyRemainingPercent,1)}% left`, r.claudeWeekly ? `Resets in ${r.claudeWeekly}` : '')
    ].join('');
  }
  if (snapshot.provider === 'fikra') {
    return [
      metric('Wallet', m.walletUsd === null || m.walletUsd === undefined ? '—' : fmtMoney(m.walletUsd), m.exhausted ? 'Exhausted' : ''),
      metric('Paid credit', m.paidCreditUsd === null || m.paidCreditUsd === undefined ? '—' : fmtMoney(m.paidCreditUsd)),
      metric('Free remaining', m.freeRemainingUsd === null || m.freeRemainingUsd === undefined ? '—' : fmtMoney(m.freeRemainingUsd))
    ].join('');
  }
  return `<div class="empty-service">No recognized usage fields.</div>`;
}
function readingIsCurrent(snapshot, status) {
  return status?.status === 'ok' && Date.now() - Date.parse(snapshot?.capturedAt) <= 2 * 60 * 60 * 1000;
}
function renderServices() {
  $('services').innerHTML = SOURCES.map(source => {
    const snapshot = latestFor(source.id);
    const status = dataCache.sourceStatus[source.id] || {};
    const current = readingIsCurrent(snapshot, status);
    const statusText = status.status === 'ok' && !current ? 'Out of date' : statusLabel(status.status);
    const updated = snapshot ? `${current ? 'Updated' : 'Last good reading'} ${stamp(snapshot.capturedAt)}` : status.attemptedAt ? `Checked ${stamp(status.attemptedAt)}` : 'Not checked';
    const planParts = [snapshot?.account, snapshot?.plan].filter(Boolean);
    const planLabel = planParts.length ? planParts.join(' · ') : source.blurb;
    const isDirect = snapshot?.via === 'direct_api' || status?.via === 'direct_api';
    const viaPill = isDirect ? `<span class="via-pill">Direct API</span>` : '';
    const plan = `<span class="service-plan">${escapeHTML(planLabel)}${viaPill}</span>`;
    const warning = status.status && status.status !== 'ok' && !(status.status === 'no_data' && !snapshot) ? `<div class="empty-service">${escapeHTML(status.message || statusText)}</div>` : '';
    const actionButton = !current && !source.directOnly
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
  if (s.provider==='fikra') return `Wallet ${fmtMoney(m.walletUsd)}${m.exhausted ? ' · exhausted' : ''}`;
  return 'Usage snapshot';
}
function renderHistory() {
  const snapshots=monthSnapshots();
  if(!snapshots.length){$('history').innerHTML='<div class="empty">No snapshots for this month. Readings are saved on each sync.</div>';return;}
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
const triggerLabel = trigger => ({manual:'manual',hourly:'hourly alarm',relay_hourly:'relay hourly',direct_api:'direct API',dashboard:'dashboard',startup:'browser start',install:'extension reload',recovery:'automatic recovery',wake:'wake from idle'})[trigger] || 'check';
function renderSyncStatus() {
  const last=dataCache.lastSyncAt;
  const trigger=triggerLabel(dataCache.lastSyncTrigger);
  const currentCount=SOURCES.filter(({id})=>readingIsCurrent(latestFor(id),dataCache.sourceStatus[id])).length;
  const lastSync=last?`Last check ${stamp(last)}${trigger?` (${trigger})`:''} · ${currentCount}/${SOURCES.length} fresh readings`:'No account check yet';
  const alarm=dataCache.hourlyAlarm;
  const alarmStatus=dataCache.autoSync===false?'auto-sync paused':dataCache.schedulerError?'hourly alarm setup failed':!alarm?'hourly alarm missing':alarm.scheduledTime?`next hourly alarm ${stamp(alarm.scheduledTime)}`:'hourly alarm scheduled';
  const lastAlarm=dataCache.lastAlarmAt?`last alarm ${stamp(dataCache.lastAlarmAt)}`:'';
  $('syncStatus').textContent=dataCache.syncing?`Syncing accounts… · ${alarmStatus}`:`${lastSync} · ${alarmStatus}${lastAlarm?` · ${lastAlarm}`:''}`;
  $('syncButton').disabled=Boolean(dataCache.syncing);
  $('syncButton').textContent=dataCache.syncing?'Syncing…':'Sync now';
  $('autoSync').checked=dataCache.autoSync!==false;
  const error=dataCache.schedulerError||dataCache.syncError;
  $('syncFooter').textContent=error?`Sync issue: ${error}`:dataCache.autoSync===false?'Auto-sync is paused. Direct API relay and Sync now still work.':'Direct API sources sync automatically via the local relay; browser-only sources refresh while Chrome is open.';
  const hourly=dataCache.lastHourlyCheck;
  $('scheduledResult').textContent=hourly?`Last hourly check: ${stamp(hourly.completedAt)}, ${hourly.readings}/${SOURCES.length} fresh readings.`:'No completed hourly check recorded yet.';
  const delivery=dataCache.lastExportResult;
  $('deliveryStatus').textContent=delivery?.reason==='relay'?'Connected to local relay (127.0.0.1:8792).':delivery?.ok===false?'Local relay unavailable. Readings are still saved in this browser profile.':'';
  $('recentChecks').innerHTML=(dataCache.recentChecks||[]).slice(0,6).map(check=>`<li>${escapeHTML(stamp(check.completedAt))} · ${escapeHTML(triggerLabel(check.trigger))} · ${escapeHTML(check.readings)}/${SOURCES.length} fresh readings</li>`).join('');
}
function render() { renderSyncStatus(); renderServices(); renderHistory(); renderRoutes(); }

function mergeRelayData(base, relay) {
  if (!relay?.latest || typeof relay.latest !== 'object') return base;
  const snapshots = Array.isArray(base.snapshots) ? base.snapshots.slice() : [];
  const latestLocal = {};
  for (const snap of snapshots) {
    if (!snap?.provider) continue;
    const prev = latestLocal[snap.provider];
    if (!prev || String(snap.capturedAt || '') > String(prev.capturedAt || '')) latestLocal[snap.provider] = snap;
  }
  for (const [provider, snap] of Object.entries(relay.latest)) {
    if (!snap?.capturedAt) continue;
    const prev = latestLocal[provider];
    if (!prev || String(snap.capturedAt) > String(prev.capturedAt || '')) {
      snapshots.push(snap);
      latestLocal[provider] = snap;
    }
  }
  const sourceStatus = { ...(base.sourceStatus || {}) };
  for (const [provider, status] of Object.entries(relay.sourceStatus || {})) {
    if (!status?.attemptedAt) continue;
    const prev = sourceStatus[provider];
    if (!prev || String(status.attemptedAt) > String(prev.attemptedAt || '')) sourceStatus[provider] = status;
  }
  const lastSyncAt = String(relay.lastSyncAt || '') > String(base.lastSyncAt || '') ? relay.lastSyncAt : base.lastSyncAt;
  const lastSyncTrigger = lastSyncAt === relay.lastSyncAt ? (relay.lastSyncTrigger || base.lastSyncTrigger) : base.lastSyncTrigger;
  return { ...base, snapshots, sourceStatus, lastSyncAt, lastSyncTrigger, lastExportResult: base.lastExportResult || { ok: true, reason: 'relay' } };
}

async function loadData({repair=false}={}) {
  // Fetch worker state and local relay snapshot in parallel so dashboard stays current
  // even while the background worker is waking up or waiting on an extension reload.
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
  const node=$('toast');node.textContent=message;node.classList.add('show');clearTimeout(toastTimer);toastTimer=setTimeout(()=>node.classList.remove('show'),2600);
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
  $('syncButton').disabled=true;$('syncButton').textContent='Syncing…';
  const [workerResult, directFallback] = await Promise.all([
    send({type:'sync-now'}),
    collectFromLocalRelay({force:true,trigger:'dashboard'})
  ]);
  if (directFallback?.latest) {
    dataCache = mergeRelayData(dataCache, {
      latest: directFallback.latest,
      sourceStatus: directFallback.sourceStatus,
      lastSyncAt: directFallback.collectedAt,
      lastSyncTrigger: 'dashboard'
    });
  }
  await loadData();
  const okCount = SOURCES.filter(({id}) => readingIsCurrent(latestFor(id), dataCache.sourceStatus[id])).length;
  toast(workerResult?.error && !directFallback?.ok ? workerResult.error : `${okCount}/${SOURCES.length} accounts up to date.`);
});
$('autoSync').addEventListener('change',async event=>{
  const response=await send({type:'set-auto-sync',enabled:event.target.checked});
  if(response.error)toast(response.error);else toast(event.target.checked?'Hourly sync enabled.':'Hourly sync paused.');
  await loadData();
});
$('services').addEventListener('click',event=>{
  const button=event.target.closest('[data-open-source]');if(!button)return;
  send({type:'open-source',source:button.dataset.openSource}).then(response=>toast(response.error||'Opened the usage page. Sign in if asked, then Sync now.'));
});
$('routeForm').addEventListener('submit',async event=>{
  event.preventDefault();const formEl=event.currentTarget;const fd=new FormData(formEl);
  const route={id:crypto.randomUUID(),purpose:String(fd.get('purpose')).trim(),primaryModel:String(fd.get('primaryModel')).trim(),primaryProvider:String(fd.get('primaryProvider')),backupModel:String(fd.get('backupModel')||'').trim(),backupProvider:String(fd.get('backupProvider'))};
  const routes=[...(dataCache.modelRoutes||[]),route];
  const response=await send({type:'save-model-routes',routes});
  if(response.error){toast(response.error);return;}
  formEl.reset();await loadData();toast('Model route saved.');
});
$('routes').addEventListener('click',async event=>{
  const button=event.target.closest('[data-delete-route]');if(!button)return;
  const routes=(dataCache.modelRoutes||[]).filter(r=>r.id!==button.dataset.deleteRoute);
  await send({type:'save-model-routes',routes});await loadData();toast('Route removed.');
});
$('exportButton').addEventListener('click',()=>downloadJSON(`ai-usage-snapshots-${currentMonth()}.json`,{exportedAt:new Date().toISOString(),snapshots:dataCache.snapshots||[],sourceStatus:dataCache.sourceStatus||{},modelRoutes:dataCache.modelRoutes||[]}));
$('exportMonth').addEventListener('click',()=>downloadJSON(`ai-usage-${$('monthFilter').value}.json`,{month:$('monthFilter').value,snapshots:monthSnapshots()}));
let refreshTimer;
browser.storage.onChanged.addListener((_, area)=>{
  if(area!=='local')return;
  clearTimeout(refreshTimer);
  refreshTimer=setTimeout(()=>loadData(),75);
});
$('buildVersion').textContent=`v${browser.runtime.getManifest().version}`;
loadData({repair:true});
setInterval(()=>loadData(),60*1000);
