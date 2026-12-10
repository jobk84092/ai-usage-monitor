// Deliver and retrieve snapshots via the optional local relay daemon.
export const DEFAULT_RELAY_BASE = 'http://127.0.0.1:8792';
export const DEFAULT_RELAY_URL = `${DEFAULT_RELAY_BASE}/export`;
export const DEFAULT_RELAY_COLLECT_URL = `${DEFAULT_RELAY_BASE}/collect`;
export const DEFAULT_RELAY_LATEST_URL = `${DEFAULT_RELAY_BASE}/latest`;

export async function postToLocalRelay(url, payload, fetchImpl = globalThis.fetch) {
  if (!fetchImpl) return { ok: false, reason: 'no_fetch' };
  try {
    const response = await fetchImpl(url, {
      method: 'POST',
      credentials: 'omit',
      redirect: 'error',
      signal: AbortSignal.timeout(5000),
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify(payload)
    });
    if (!response.ok) return { ok: false, reason: `http_${response.status}` };
    return { ok: true, reason: 'relay' };
  } catch (error) {
    return { ok: false, reason: String(error?.message || error) };
  }
}

export async function collectFromLocalRelay({
  relayUrl = DEFAULT_RELAY_COLLECT_URL,
  force = false,
  trigger = 'extension',
  fetchImpl = globalThis.fetch
} = {}) {
  if (!fetchImpl) return null;
  try {
    const response = await fetchImpl(relayUrl, {
      method: 'POST',
      credentials: 'omit',
      redirect: 'error',
      signal: AbortSignal.timeout(18000),
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ force: Boolean(force), trigger })
    });
    if (!response?.ok || typeof response.json !== 'function') return null;
    const data = await response.json().catch(() => null);
    if (!data || typeof data !== 'object' || !data.results || typeof data.results !== 'object') return null;
    return data;
  } catch {
    return null;
  }
}

export async function fetchRelayLatest({
  relayUrl = DEFAULT_RELAY_LATEST_URL,
  fetchImpl = globalThis.fetch
} = {}) {
  if (!fetchImpl) return null;
  try {
    const response = await fetchImpl(relayUrl, {
      method: 'GET',
      credentials: 'omit',
      redirect: 'error',
      signal: AbortSignal.timeout(4000)
    });
    if (!response?.ok || typeof response.json !== 'function') return null;
    const data = await response.json().catch(() => null);
    if (!data || typeof data !== 'object' || !data.latest) return null;
    return data;
  } catch {
    return null;
  }
}

export function exportLatestSnapshot({ payload, relayUrl = DEFAULT_RELAY_URL, fetchImpl = globalThis.fetch }) {
  // The caller has already persisted the snapshot. Never fall back to a browser download.
  return postToLocalRelay(relayUrl, payload, fetchImpl);
}
