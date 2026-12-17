function latestSnapshot(snapshots, provider) {
  return (Array.isArray(snapshots) ? snapshots : [])
    .filter(item => item?.provider === provider && item.status === 'ok')
    .sort((a, b) => Date.parse(b.capturedAt || 0) - Date.parse(a.capturedAt || 0))[0] || null;
}

export function headroomForSnapshot(snapshot, bucket) {
  if (!snapshot || snapshot.status !== 'ok') return null;
  const m = snapshot.metrics || {};
  if (snapshot.provider === 'cursor') {
    if (bucket === 'other' || bucket === 'cursor') {
      const value = m[bucket === 'other' ? 'otherModelsUsedPercent' : 'cursorModelsUsedPercent'];
      const used = [value, m.weeklyUsedPercent].filter(Number.isFinite);
      return Number.isFinite(value) ? Math.max(0, 100 - Math.max(...used)) : null;
    }
    const used = [m.cursorModelsUsedPercent, m.otherModelsUsedPercent, m.weeklyUsedPercent].filter(Number.isFinite);
    return used.length ? Math.max(0, 100 - Math.max(...used)) : null;
  }
  if (snapshot.provider === 'chatgpt' || snapshot.provider === 'chatgpt2') {
    const remaining = [m.fiveHourRemainingPercent, m.weeklyRemainingPercent].filter(Number.isFinite);
    return remaining.length ? Math.max(0, Math.min(...remaining)) : null;
  }
  if (snapshot.provider === 'nous') {
    const used = [m.dailyUsedPercent, m.weeklyUsedPercent, m.monthlyUsedPercent].filter(Number.isFinite);
    return used.length ? Math.max(0, 100 - Math.max(...used)) : null;
  }
  if (snapshot.provider === 'ollama') {
    const used = [m.weeklyUsedPercent, m.sessionUsedPercent].filter(Number.isFinite);
    return used.length ? Math.max(0, 100 - Math.max(...used)) : null;
  }
  if (snapshot.provider === 'antigravity') {
    const remaining = [
      m.geminiFiveHourRemainingPercent,
      m.geminiWeeklyRemainingPercent,
      m.claudeFiveHourRemainingPercent,
      m.claudeWeeklyRemainingPercent
    ].filter(Number.isFinite);
    return remaining.length ? Math.max(0, Math.min(...remaining)) : null;
  }
  if (snapshot.provider === 'fikra') {
    // A prepaid balance is an amount of money, not a percentage quota.
    return m.exhausted === true ? 0 : null;
  }
  return null;
}

export function chooseBudgetRoute(route, snapshots, threshold = 20) {
  const primaryHeadroom = headroomForSnapshot(latestSnapshot(snapshots, route?.primaryProvider), route?.primaryBucket);
  const backupHeadroom = route?.backupProvider ? headroomForSnapshot(latestSnapshot(snapshots, route.backupProvider), route?.backupBucket) : null;
  if (route?.preferHighestHeadroom && route?.backupModel && backupHeadroom !== null && (primaryHeadroom === null || backupHeadroom > primaryHeadroom)) return { selection: 'backup', primaryHeadroom, backupHeadroom, reason: 'backup_has_more_headroom' };
  if (primaryHeadroom === null) return { selection: 'primary', primaryHeadroom, backupHeadroom, reason: 'primary_budget_unknown' };
  if (primaryHeadroom > threshold) return { selection: 'primary', primaryHeadroom, backupHeadroom, reason: 'primary_has_headroom' };
  if (!route?.backupModel || !route?.backupProvider) return { selection: 'primary', primaryHeadroom, backupHeadroom, reason: 'no_backup' };
  if (backupHeadroom === null) return { selection: 'primary', primaryHeadroom, backupHeadroom, reason: 'backup_budget_unknown' };
  if (backupHeadroom > primaryHeadroom) return { selection: 'backup', primaryHeadroom, backupHeadroom, reason: 'backup_has_more_headroom' };
  return { selection: 'primary', primaryHeadroom, backupHeadroom, reason: 'backup_not_better' };
}
