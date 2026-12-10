export async function openUsageTab(tabsApi, source) {
  const candidates = await tabsApi.query({ url: `${new URL(source.url).origin}/*` });
  const existing = selectMatchingUsageTab(candidates.filter(tab => !tab.incognito), source.url, source.pathPattern);
  if (existing?.id !== undefined) return tabsApi.update(existing.id, { active: true });
  return tabsApi.create({ url: source.url, active: true });
}

function normalizedPath(pathname) {
  return pathname.length > 1 ? pathname.replace(/\/+$/, '') : pathname;
}

function pathMatches(candidatePath, expectedPath, pathPattern) {
  const candidate = normalizedPath(candidatePath);
  if (pathPattern instanceof RegExp) return pathPattern.test(candidate);
  return candidate === normalizedPath(expectedPath);
}

export function selectMatchingUsageTab(tabs, usageUrl, pathPattern) {
  let expected;
  try { expected = new URL(usageUrl); } catch { return null; }

  const matches = (Array.isArray(tabs) ? tabs : []).filter(tab => {
    try {
      const candidate = new URL(tab?.url);
      return candidate.origin === expected.origin &&
        pathMatches(candidate.pathname, expected.pathname, pathPattern);
    } catch { return false; }
  });

  matches.sort((a, b) =>
    Number(b.status === 'complete') - Number(a.status === 'complete') ||
    Number(Boolean(b.active)) - Number(Boolean(a.active))
  );
  return matches[0] || null;
}

export function sameUsagePath(candidateUrl, usageUrl, pathPattern) {
  try {
    const candidate = new URL(candidateUrl);
    const expected = new URL(usageUrl);
    return candidate.origin === expected.origin &&
      pathMatches(candidate.pathname, expected.pathname, pathPattern);
  } catch {
    return false;
  }
}
