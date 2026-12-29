// Start synchronously inside the click, before fetching profiles or allocating an account.
// A provider can sever window.opener (COOP); a closed WindowProxy is NOT proof of failure.
export function openOAuthWindow({ onEnd, onNotice, onSaved, onError }) {
  const popup = window.open('about:blank', '_blank', 'width=600,height=700,scrollbars=yes')
  if (!popup) throw new Error('Popup blocked — allow popups and try again')
  let active = true, selecting = false, reading = false, timer, handler, focus
  const controller = new AbortController()
  const finish = () => {
    if (!active) return
    active = false
    clearTimeout(timer)
    clearTimeout(deadline)
    controller.abort()
    if (handler) window.removeEventListener('message', handler)
    if (focus) window.removeEventListener('focus', focus)
    try { popup.close() } catch { /* the provider can sever the window reference */ }
    onEnd()
  }
  const fail = message => {
    if (!active) return
    finish()
    onError(message)
  }
  const deadline = setTimeout(() => fail('Authorization timed out. Reload Accounts before retrying.'), 15 * 60 * 1000)
  const start = ({ url, origin, state, platform, profileId, accountId, getStatus, select }) => {
    if (!active) return
    if (!url || !state || new URL(url).protocol !== 'https:') throw new Error('Invalid authorization URL or state')
    const meta = ['facebook', 'instagram'].includes(platform)
    const type = `sau:${meta ? 'meta' : platform}-oauth`
    const matches = result => result?.state === state && String(result.accountId) === String(accountId)
      && (result.profileId == null || String(result.profileId) === String(profileId))
      && (!result.platform || result.platform === platform)
    const saved = async result => {
      if (!active || !matches(result) || result.status !== 'ok') return false
      finish()
      await onSaved()
      return true
    }
    const verify = async () => {
      if (!active || reading || selecting) return
      reading = true
      try {
        const response = await getStatus(platform, accountId, { silentError: true, timeout: 8000, signal: controller.signal })
        if (!active || selecting) return
        const data = response?.data
        const last = data?.lastRequest
        if (data?.platform !== platform || String(data?.accountId) !== String(accountId) || !matches(last)) return
        if (last.status === 'completed') await saved({ ...last, status: 'ok' })
        else if (['failed', 'error', 'expired', 'canceled', 'cancelled'].includes(last.status)) {
          fail('Authorization was not completed. Check the selected account and try again.')
        } else if (last.status?.startsWith('pending_')) {
          onNotice('Choose the profile or page in the authorization window to finish.')
        }
      } catch {
        if (active) onNotice('Waiting for the server to confirm. Do not authorize twice.')
      } finally { reading = false }
    }
    const schedule = delay => {
      clearTimeout(timer)
      timer = setTimeout(async () => {
        if (!active) return
        if (popup.closed && !selecting) onNotice('Window closed or detached. Checking the result… Cancel if you stopped signing in.')
        await verify()
        if (active) schedule(5000)
      }, delay)
    }
    focus = () => { if (active) schedule(200) }
    handler = async event => {
      if (!active || event.origin !== origin || event.source !== popup) return
      const message = event.data
      const result = message?.data
      if (result?.state !== state) return
      if (meta && message.type === 'sau:meta-oauth-selection') {
        if (selecting || typeof result.selectedId !== 'string' || !result.selectedId) return
        selecting = true
        try {
          const response = await select({ state, selectedId: result.selectedId })
          if (active && (response?.code !== 200 || !(await saved(response.data)))) {
            onNotice('Selection not saved: the account could not be confirmed.')
          }
        } catch {
          if (active) onNotice('Selection not saved: checking the server before retrying.')
        } finally { selecting = false }
      } else if (message.type === type && !selecting) {
        if (message.ok === false) fail('Authorization cancelled or denied. Your existing connection was not replaced.')
        else if (message.ok === true && !result.selectedPage && !result.tokenData) await saved(result)
      }
    }
    window.addEventListener('message', handler)
    window.addEventListener('focus', focus)
    popup.location.replace(url)
    schedule(1500)
  }
  return { start, cancel: finish, fail, active: () => active }
}
