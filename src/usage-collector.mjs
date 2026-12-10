import { parseUsage, usagePageDiagnostics } from './parse-usage.mjs';
import { sameUsagePath } from './usage-tabs.mjs';

const delay = ms => new Promise(resolve => setTimeout(resolve, ms));

export function isAuthRedirect(url) {
  try {
    const { hostname, pathname } = new URL(url);
    return ['authenticator.cursor.sh', 'signin.ollama.com', 'auth.openai.com', 'accounts.google.com'].includes(hostname) ||
      (hostname === 'github.com' && /^\/(login|session|sessions)\b/i.test(pathname)) ||
      (hostname === 'portal.nousresearch.com' && /^\/login\b/i.test(pathname)) ||
      (hostname === 'chatgpt.com' && /^\/auth\//i.test(pathname));
  } catch { return false; }
}

function readUsageText(origin, path, pathPatternSource) {
  // Check again inside the tab so a navigation racing with the check cannot expose other pages.
  if (location.origin !== origin) return null;
  const current = location.pathname.replace(/\/+$/, '') || '/';
  if (pathPatternSource) {
    try {
      if (!new RegExp(pathPatternSource).test(current)) return null;
    } catch {
      return null;
    }
  } else if (current !== path) {
    return null;
  }
  return (document.body?.innerText || '').slice(0, 12000);
}

function describeRead(status, source, text) {
  if (status === 'auth_required') return 'Sign-in needed. Use Open to sign in to the provider in this browser profile, then Sync now.';
  if (status === 'blocked') return 'The provider showed a security check. Use Open to complete it yourself, then Sync now.';
  if (status === 'not_rendered') return 'ChatGPT Usage did not render. Use Open to check that the usage meters appear in this browser profile.';
  if (status === 'unavailable') return 'The usage page did not load or could not be read. Use Open to check the page, then try again.';
  const { visibleChars, markers } = usagePageDiagnostics(source, text);
  const present = Object.keys(markers).filter(key => markers[key]).join(', ') || 'none';
  return `No recognized usage meters in the background check (${visibleChars} characters; markers: ${present}).`;
}

async function createCollectionTab(tabs, source) {
  // Explicitly target a regular window: an extension can have incognito access as well.
  const allNormal = await tabs.query({ windowType: 'normal' });
  const regular = allNormal.find(tab => !tab.incognito && tab.active && tab.windowId !== undefined)
    || allNormal.find(tab => !tab.incognito && tab.windowId !== undefined);
  if (!regular) throw new Error('No regular browser window is open.');
  const tab = await tabs.create({ url: source.url, active: false, windowId: regular.windowId });
  if (tab?.id === undefined) throw new Error('The browser did not create a tab.');
  return tab.id;
}

export async function collectUsage(browser, source, { timeoutMs = 18000, pollMs = 500, blankReloadAfterMs = 5000 } = {}) {
  const attemptedAt = new Date().toISOString();
  const { tabs, scripting } = browser;
  const { origin, pathname } = new URL(source.url);
  let tabId;
  let adopted = false;
  let text = '';
  let status = 'unavailable';
  let authSince = null;
  let blankSince = null;
  let reloaded = false;
  const onActivated = event => { if (event.tabId === tabId) adopted = true; };
  tabs.onActivated?.addListener(onActivated);
  try {
    tabId = await createCollectionTab(tabs, source);
    const deadline = Date.now() + timeoutMs;
    do {
      const tab = await tabs.get(tabId);
      if (tab.incognito) break;
      adopted ||= Boolean(tab.active);
      if (isAuthRedirect(tab.url)) { status = 'auth_required'; break; }
      if (tab.status === 'complete' && sameUsagePath(tab.url, source.url, source.pathPattern)) {
        const results = await scripting.executeScript({
          target: { tabId },
          func: readUsageText,
          args: [origin, pathname.replace(/\/+$/, ''), source.pathPattern ? source.pathPattern.source : null]
        }).catch(() => []);
        const result = results?.[0]?.result;
        if (typeof result === 'string') {
          text = result;
          const parsed = parseUsage(source.id, text);
          status = parsed.status;
          if (status === 'ok') {
            return { source: source.id, status, attemptedAt, snapshot: { ...parsed, capturedAt: new Date().toISOString() } };
          }
          if (status === 'blocked') break;
          const blankChatGPT = source.id === 'chatgpt' && status === 'unrecognized' && !text.trim();
          if (blankChatGPT) {
            status = 'not_rendered';
            blankSince ??= Date.now();
            if (!reloaded && !adopted && !tab.pinned && !tab.pendingUrl && Date.now() - blankSince >= blankReloadAfterMs) {
              const current = await tabs.get(tabId);
              if (!adopted && !current.active && !current.pinned && !current.pendingUrl &&
                  current.status === 'complete' && sameUsagePath(current.url, source.url, source.pathPattern)) {
                reloaded = true;
                await tabs.reload(tabId, { bypassCache: true }).catch(() => {});
              }
            }
          } else {
            blankSince = null;
          }
          if (status === 'auth_required') {
            // A SPA can render a signed-out shell while its session is loading.
            authSince ??= Date.now();
            if (Date.now() - authSince >= 2500) break;
          } else {
            authSince = null;
          }
        }
      }
      if (Date.now() >= deadline) break;
      await delay(Math.min(pollMs, Math.max(0, deadline - Date.now())));
    } while (Date.now() < deadline);
  } catch {
    status = 'unavailable';
  } finally {
    if (tabId !== undefined && !adopted) {
      const tab = await tabs.get(tabId).catch(() => null);
      const ownedUrl = url => sameUsagePath(url, source.url, source.pathPattern) || isAuthRedirect(url);
      const onCollectionPage = tab && (ownedUrl(tab.url) || ((!tab.url || tab.url === 'about:blank') && ownedUrl(tab.pendingUrl)));
      if (onCollectionPage && !adopted && !tab.active && !tab.pinned && (!tab.pendingUrl || ownedUrl(tab.pendingUrl))) {
        await tabs.remove(tabId).catch(() => {});
      }
    }
    tabs.onActivated?.removeListener(onActivated);
  }
  return { source: source.id, status, attemptedAt, message: describeRead(status, source.id, text) };
}
