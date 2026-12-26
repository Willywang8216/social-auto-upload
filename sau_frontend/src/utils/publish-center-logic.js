export function buildCampaignPlatformOptions(profilePlatformOptions = [], legacyPlatformOptions = []) {
  return profilePlatformOptions.filter(
    (platform) => !legacyPlatformOptions.some((legacy) => legacy.value === platform.value)
  )
}

export function mergeKnownAccounts(storeAccounts = [], accountsByProfile = {}) {
  const merged = [...storeAccounts]
  Object.values(accountsByProfile || {}).forEach((items) => {
    for (const item of items || []) {
      if (!merged.some((existing) => existing.id === item.id)) {
        merged.push(item)
      }
    }
  })
  return merged
}

export function profileAccountsFor(accountsByProfile = {}, profileId = null) {
  if (!profileId) return []
  return (accountsByProfile[profileId] || []).filter((acc) => acc.enabled !== false)
}

export function selectedProfilePlatformLabels(accountsByProfile = {}, profileId = null) {
  const labels = profileAccountsFor(accountsByProfile, profileId)
    .map((account) => account.platform || '')
    .filter(Boolean)
  return [...new Set(labels)]
}

export function availableAccountsForTab({ currentTab = null, legacyAccounts = [], accountsByProfile = {}, getPlatformLabel }) {
  if (!currentTab) return []
  if (currentTab.selectedProfileId) {
    return profileAccountsFor(accountsByProfile, currentTab.selectedProfileId)
  }
  const currentPlatform = currentTab.selectedPlatform ? getPlatformLabel(currentTab.selectedPlatform) : null
  return currentPlatform
    ? legacyAccounts.filter((acc) => acc.profileId == null && acc.platform === currentPlatform)
    : []
}

// The picker and legacy templates contain a wall clock, not a browser-local Date.
// Send an explicit instant so the server needn't infer the operator's zone.
export function publishSchedule({ mode, startAt }, now = Date.now()) {
  if (mode === 'now') return { payload: { publishNow: true }, label: '立即發佈' }
  if (mode !== 'schedule' || !startAt) return { error: '請選擇排程時間' }
  const invalid = { error: '排程日期或時間無效，請重新選擇' }
  if (typeof startAt !== 'string' || !/^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}(:00)?$/.test(startAt)) return invalid
  const wall = startAt.slice(0, 16)
  const instant = Date.parse(`${wall}:00+08:00`)
  // Date.parse normalizes e.g. February 30 and 24:00; reject those too.
  if (!Number.isFinite(instant) || new Date(instant + 8 * 3600000).toISOString().slice(0, 16) !== wall) return invalid
  if (instant <= now) return { error: '排程時間必須晚於現在' }
  if (instant - now > 90 * 86400000) return { error: '首則排程不得超過未來 90 天' }
  const utc = new Date(instant).toISOString()
  return {
    payload: { publishNow: false, startAt: utc },
    label: `${wall.replace('T', ' ')} (UTC+08:00) → ${utc.slice(0, 16).replace('T', ' ')} UTC`,
  }
}

// Every selected account must appear exactly once, under its selected profile.
// A partial preview (e.g. a rating restriction) is not consent to a smaller job.
export function matchesPreview(profiles, targets) {
  if (!Array.isArray(profiles) || !profiles.length || profiles.length !== targets.size) return false
  const remaining = new Map(targets)
  for (const profile of profiles) {
    const accounts = new Map(remaining.get(profile?.profileId))
    if (!accounts.size || !Array.isArray(profile.accounts) || profile.droppedAccounts?.length) return false
    remaining.delete(profile.profileId)
    for (const item of profile.accounts) {
      const target = accounts.get(item?.accountId)
      if (!target || item.platform !== target.platform || !item.draft || typeof item.draft !== 'object' || Array.isArray(item.draft)) return false
      accounts.delete(item.accountId)
    }
    if (accounts.size) return false
  }
  return true
}
