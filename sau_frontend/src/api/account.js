import { http } from '@/utils/request'

// 账号管理相关API
export const accountApi = {
  // 获取有效账号列表（带验证）
  getValidAccounts() {
    return http.get('/getValidAccounts')
  },

  // 获取账号列表（不带验证，快速加载）
  getAccounts() {
    return http.get('/getAccounts')
  },

  // 添加账号
  addAccount(data) {
    return http.post('/account', data)
  },

  // 更新账号
  updateAccount(data) {
    return http.post('/updateUserinfo', data)
  },

  // Delete an account. DELETE (not GET): a read must never mutate, and the
  // server rejects the old GET form with 405. ``type`` names the namespace
  // explicitly so an id present in both tables cannot delete the wrong row.
  deleteAccount(id, type = 'structured') {
    return http.delete('/deleteAccount', { id, type })
  },

  getHealthSummary() {
    return http.get('/accounts/health-summary')
  },

  getRecentEvents(params = {}) {
    return http.get('/accounts/events', params)
  },

  runMaintenance(payload = {}) {
    return http.post('/accounts/maintenance/run', payload)
  },

  getMaintenanceStatus() {
    return http.get('/accounts/maintenance/status')
  },

  // --- New endpoints for the Control Room redesign ---

  // Export decrypted cookies for an account
  exportCookies(accountId) {
    return http.get(`/accounts/${accountId}/export-cookies`)
  },

  // Import cookies (JSON or Netscape format)
  importCookies(platform, account, profile, format, payload) {
    return http.post('/accounts/import-cookies', { platform, account, profile, format, payload })
  },

  // Get all accounts via the new /api/accounts endpoint (returns flat array)
  getAccountsApi() {
    return http.get('/api/accounts')
  },

  // Distinct account groups for the group filter dropdown.
  getAccountGroups() {
    return http.get('/api/accounts/groups')
  },

  // Distinct profiles that own at least one account — used by the profile
  // filter dropdown. Each row carries id, name, slug, and count.
  getAccountProfiles() {
    return http.get('/api/accounts/profiles')
  },

  // Update nickname and/or group via the PATCH endpoint.
  updateAccountMeta(accountId, payload) {
    return http.patch(`/accounts/${accountId}`, payload)
  },

  // Check a single account's connection / cookie validity
  verifyDestination(accountId) {
    return http.post(`/api/accounts/${accountId}/check`, { destination: true }, { timeout: 120000, silentError: true })
  },

  checkConnection(accountId) {
    return http.post(`/accounts/${accountId}/check-connection`)
  },

  // Start a QR/browser login session
  startLogin(platform, account, profile) {
    return http.post('/auth/login/start', { platform, account, profile })
  },

  // Poll login session status
  pollLogin(sessionId) {
    return http.get(`/auth/login/${sessionId}`)
  },

  // Cancel a login session
  cancelLogin(sessionId) {
    return http.post(`/auth/login/${sessionId}/cancel`)
  }
}
