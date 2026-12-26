import { webcrypto } from 'node:crypto'
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import { createPinia, setActivePinia } from 'pinia'
import PublishCenter from '../PublishCenter.vue'
import { useJobsStore } from '@/stores/jobs'
import { flush, mount, textContent } from '@/components/__tests__/test-renderer'

const api = vi.hoisted(() => ({
  submit: vi.fn(), campaign: vi.fn(), job: vi.fn(), toast: vi.fn(), accounts: vi.fn(),
  preview: vi.fn(), regenerate: vi.fn(), creator: vi.fn(),
}))
vi.mock('@/api/publish-center', () => ({ publishCenterApi: api }))
vi.mock('@/utils/request', () => ({ http: {} }))
vi.mock('@/api/campaigns', () => ({ campaignsApi: { getCampaign: api.campaign } }))
vi.mock('@/api/jobs', () => ({ jobsApi: { get: api.job } }))
vi.mock('@/api/material', () => ({ materialApi: {} }))
vi.mock('@/api/tiktok', () => ({ tiktokApi: { getCreatorInfo: api.creator } }))
vi.mock('@/utils/auth', () => ({ getToken: () => '' }))
vi.mock('element-plus', () => ({ ElMessage: { error: api.toast, success: api.toast }, ElMessageBox: {} }))
vi.mock('@/components/TikTokPostSettings.vue', () => ({ default: { render: () => null } }))
vi.mock('@/components/TikTokReviewModal.vue', () => ({ default: { render: () => null } }))
vi.mock('@/stores/profiles', () => ({ useProfilesStore: () => ({
  profiles: [{ id: 1, name: 'Alpha' }, { id: 2, name: 'Beta' }],
  refreshProfiles: async () => {}, fetchAccountsForProfile: api.accounts,
}) }))
vi.mock('@/stores/publish-templates', () => ({ usePublishTemplatesStore: () => ({ templates: [], refresh: async () => {} }) }))

let view, store
const preview = (message = 'draft', platform = 'facebook') => ({ data: { profiles: [{
  profileId: 1, profileName: 'Alpha', contentRating: 'SFW',
  accounts: [{ accountId: 11, platform, accountName: 'Example', draft: { message } }],
}] } })
beforeEach(() => {
  vi.useFakeTimers()
  vi.resetAllMocks()
  const session = new Map()
  vi.stubGlobal('crypto', webcrypto)
  vi.stubGlobal('window', { sessionStorage: {
    getItem: (key) => session.get(key) ?? null,
    setItem: (key, value) => session.set(key, value),
  } })
  setActivePinia(createPinia())
  store = useJobsStore()
  api.accounts.mockImplementation(async id => [{ id: id * 11, platform: 'facebook' }])
  api.preview.mockImplementation(async () => preview())
  api.job.mockImplementation(async (id) => ({ code: 200, data: { id, status: 'awaiting_delivery', targets: [] } }))
})
afterEach(() => {
  view?.unmount()
  view = null
  store.$dispose()
  vi.clearAllTimers()
  vi.useRealTimers()
  vi.unstubAllGlobals()
})
async function open(ready = true) {
  view = mount(PublishCenter)
  await flush()
  if (ready) {
    const state = view.state
    state.selectedProfileIds = [1]
    await flush()
    state.selectedAccountIds = [11]
    state.mediaFiles = [{ name: 'one.png', path: 'one.png' }]
    await state.generatePreviews()
    await state.submit()
    expect(state.approval).not.toBeNull()
  }
  return view.state
}

describe('PublishCenter reliability wiring', () => {
  it.each([undefined, { code: 200, data: {} }])('submitAfterTiktokReview never announces success for %j', async (response) => {
    api.submit.mockResolvedValue(response)
    const state = await open()
    await state.submitAfterTiktokReview()
    await flush()
    expect(state.submitting).toBe(false)
    expect(state.submitResult.status).toBe('uncertain')
    expect(state.submitDisplay.type).toBe('warning')
    expect(textContent(view.root)).toContain('送出結果尚未確認')
    expect(textContent(view.root)).not.toContain('送出成功')
    expect(api.job).not.toHaveBeenCalled()
    expect(api.toast).not.toHaveBeenCalled() // inline error owns presentation
  })

  it('reuses the key after an ambiguous failure and component reload, without bypassing review states', async () => {
    let key
    api.submit.mockImplementationOnce(async (payload) => {
      key = payload.submissionId
      throw Object.assign(new Error('response lost'), { code: 'ECONNABORTED' })
    }).mockImplementationOnce(async (payload) => {
      expect(payload.submissionId).toBe(key)
      return { code: 200, data: { jobs: [{ id: 10, status: 'needs_review' }], status: 'needs_review' } }
    })
    api.job.mockResolvedValue({ code: 200, data: { id: 10, status: 'needs_review', targets: [] } })
    const state = await open()
    await state.submitAfterTiktokReview()
    view.unmount()
    const reloaded = await open()
    expect(reloaded.submitResult.submissionId).toBe(key)
    expect(reloaded.submitResult.status).toBe('uncertain')
    await reloaded.submitAfterTiktokReview()
    await flush()
    expect(reloaded.submitDisplay.type).toBe('warning')
    expect(textContent(view.root)).toContain('需人工確認')
    expect(textContent(view.root)).toContain('勿直接重試')
    expect(store.pollingByJobId[10].status).toBe('paused')
    expect(api.submit.mock.calls.every(([, config]) => config.silentError)).toBe(true)
  })

  it('rejects double clicks and follows asynchronous preparation into provider-pending jobs', async () => {
    api.submit.mockResolvedValue({ code: 200, data: { campaignIds: [7], jobs: [], status: 'preparing' } })
    api.campaign.mockResolvedValueOnce({ code: 200, data: { id: 7, status: 'preparing', posts: [{ status: 'preparing' }] } })
      .mockResolvedValue({ code: 200, data: { id: 7, status: 'queued', jobs: [{ id: 10 }], posts: [{ status: 'ready' }] } })
    const state = await open()
    await Promise.all([state.submitAfterTiktokReview(), state.submitAfterTiktokReview()])
    await flush()
    expect(api.submit).toHaveBeenCalledOnce()
    expect(state.preparations[7].progressLabel).toBe('已準備 0 / 1 個貼文')
    expect(state.submitDisplay.type).toBe('info')
    await vi.advanceTimersByTimeAsync(2500)
    expect(state.submittedJobs[0].id).toBe(10)
    expect(textContent(view.root)).toContain('等待平台確認')
    expect(state.submitDisplay.type).not.toBe('success')
    expect(state.preparationPolling[7].status).toBe('completed')
  })

  it('does not report success while another campaign is still unavailable', async () => {
    api.submit.mockResolvedValue({ code: 200, data: { campaignIds: [7, 8], jobs: [], status: 'preparing' } })
    api.campaign.mockImplementation(async (id) => {
      if (id === 8) throw Object.assign(new Error('offline'), { code: 'ERR_NETWORK' })
      return { data: { id: 7, status: 'queued', jobs: [{ id: 10 }] } }
    })
    api.job.mockResolvedValue({ data: { id: 10, status: 'succeeded', targets: [] } })
    const state = await open()
    await state.submitAfterTiktokReview()
    await flush()
    expect(state.submittedJobs[0].status).toBe('succeeded')
    expect(state.preparationPolling[8].status).toBe('backoff')
    expect(state.submitDisplay.type).not.toBe('success')
    expect(state.submitDisplay.message).toContain('準備')
  })

  it('cancels preparation on unmount and ignores late jobs', async () => {
    let resolve
    api.submit.mockResolvedValue({ code: 200, data: { campaignIds: [7], jobs: [], status: 'preparing' } })
    api.campaign.mockReturnValue(new Promise((done) => { resolve = done }))
    const state = await open()
    await state.submitAfterTiktokReview()
    const signal = api.campaign.mock.calls[0][1].signal
    view.unmount()
    view = null
    expect(signal.aborted).toBe(true)
    resolve({ data: { id: 7, status: 'queued', jobs: [{ id: 10 }] } })
    await vi.advanceTimersByTimeAsync(10000)
    expect(api.job).not.toHaveBeenCalled()
    expect(api.campaign).toHaveBeenCalledOnce()
  })

  it('renders a needs_review preparation last_error from the actual campaign response shape', async () => {
    api.submit.mockResolvedValue({ code: 200, data: { campaignIds: [7], jobs: [], status: 'preparing' } })
    api.campaign.mockResolvedValue({ code: 200, data: { id: 7, status: 'needs_review',
      last_error: '帳號需重新連線 token=private-preparation-token', posts: [{ status: 'needs_review' }],
    } })
    const state = await open()
    await state.submitAfterTiktokReview()
    await flush()
    expect(state.preparations[7].lastError).toContain('帳號需重新連線')
    expect(state.preparationPolling[7].status).toBe('paused')
    expect(state.submitDisplay.type).toBe('warning')
    expect(textContent(view.root)).toContain('原因：帳號需重新連線')
    expect(textContent(view.root)).toContain('需人工確認')
    expect(textContent(view.root)).not.toContain('private-preparation-token')
    expect(api.job).not.toHaveBeenCalled()
  })
})

describe('PublishCenter review and stale work', () => {
  it('loads independently, distinguishes empty and error, retries one brand without default selection', async () => {
    api.accounts.mockRejectedValueOnce(new Error('offline')).mockResolvedValueOnce([])
    const state = await open(false)
    state.selectedProfileIds = [1, 2]
    await flush()
    expect(textContent(view.root)).toContain('重試此品牌')
    expect(textContent(view.root)).toContain('此品牌沒有啟用的帳號')
    await state.loadAccounts(1)
    expect(api.accounts).toHaveBeenCalledTimes(3)
    expect(state.selectedAccountIds).toEqual([])
    await state.generatePreviews()
    await state.submitAfterTiktokReview()
    expect(api.preview).not.toHaveBeenCalled()
    expect(api.submit).not.toHaveBeenCalled()
  })

  it('prunes removed accounts immediately and ignores a stale load across re-selection', async () => {
    let resolve
    api.accounts.mockReturnValueOnce(new Promise(done => { resolve = done }))
    const state = await open(false)
    state.selectedProfileIds = [1, 2]
    await flush()
    state.selectedAccountIds = [22]
    state.selectedProfileIds = [2]
    state.selectedProfileIds = [1, 2]
    await flush()
    resolve([{ id: 99 }])
    await flush()
    expect(state.accountsForProfile(1).map(a => a.id)).toEqual([11])
    expect(state.selectedAccountIds).toEqual([22])
    state.selectedProfileIds = [1]
    expect(state.selectedAccountIds).toEqual([])
  })

  it('filters foreign, disabled and reconnect accounts from templates and ignores late template results', async () => {
    const state = await open(false)
    state.templatesStore.templates = [{ id: 3, includedSettings: ['profileIds', 'accountIds'],
      config: { profileIds: [1, 404], accountIds: [11, 12, 13, 14, 22] } }]
    api.accounts.mockResolvedValue([{ id: 11 }, { id: 12, enabled: false }, { id: 13, profile_id: 2 },
      { id: 14, config: { _needsReconnect: true } }])
    const pending = state.onTemplateSelected(3)
    state.selectedProfileIds = [2]
    await pending
    expect(state.selectedAccountIds).toEqual([])
    await state.onTemplateSelected(3)
    expect(state.selectedProfileIds).toEqual([1])
    expect(state.selectedAccountIds).toEqual([11])
  })

  it.each(['brief', 'media', 'account', 'profile', 'option', 'schedule'])('invalidates preview and recap on %s change', async field => {
    const state = await open()
    if (field === 'brief') state.brief = 'changed'
    if (field === 'media') state.mediaFiles[0].path = 'two.png'
    if (field === 'account') state.selectedAccountIds = []
    if (field === 'profile') state.selectedProfileIds = []
    if (field === 'option') state.options.screenshots.enabled = true
    if (field === 'schedule') state.schedule.mode = 'schedule'
    expect(state.previews).toEqual([])
    expect(state.approval).toBeNull()
    await state.submitAfterTiktokReview()
    expect(api.submit).not.toHaveBeenCalled()
  })

  it('ignores stale previews, rechecks edited drafts, and only submits the explicitly confirmed snapshot', async () => {
    const state = await open()
    let resolve
    api.preview.mockReturnValueOnce(new Promise(done => { resolve = done }))
    const pending = state.generatePreviews()
    state.mediaFiles = [{ name: 'two.png', path: 'two.png' }]
    await state.generatePreviews()
    resolve(preview('obsolete'))
    await pending
    expect(api.preview.mock.calls.at(-1)[0].mediaFilePaths).toEqual(['two.png'])
    await state.submit()
    expect(state.approval.payload.accountDrafts[11].message).toBe('draft')
    state.previews[0].accounts[0].draft.message = 'edited'
    await state.submitAfterTiktokReview()
    expect(api.submit).not.toHaveBeenCalled()
    await state.submit()
    await flush()
    expect(textContent(view.root)).toContain('edited')
    expect(textContent(view.root)).toContain('確認並送出')
    const approved = state.approval.payload
    await state.submitAfterTiktokReview()
    expect(api.submit.mock.calls[0][0]).toEqual({ ...approved, submissionId: expect.any(String) })
  })

  it('does not post if the approved intent changes during asynchronous key generation', async () => {
    const state = await open()
    const pending = state.submitAfterTiktokReview()
    state.brief = 'different'
    await pending
    expect(api.submit).not.toHaveBeenCalled()
    expect(state.submitResult.status).toBe('rejected')
    expect(window.sessionStorage.getItem('sau.publish-submission.v1.last')).toBeNull()
  })

  it('ignores the late preview after reset even if the same inputs are selected again', async () => {
    const state = await open()
    let resolve
    api.preview.mockReturnValueOnce(new Promise(done => { resolve = done }))
    const pending = state.generatePreviews()
    state.resetForm()
    state.selectedProfileIds = [1]
    await flush()
    state.selectedAccountIds = [11]
    state.mediaFiles = [{ name: 'one.png', path: 'one.png' }]
    resolve(preview('stale'))
    await pending
    expect(state.previews).toEqual([])
    expect(state.canSubmit).toBe(false)
  })

  it('rejects partial or mismatched destinations and does not overwrite edits during regeneration', async () => {
    const state = await open()
    let resolve
    api.regenerate.mockReturnValueOnce(new Promise(done => { resolve = done }))
    const profile = state.previews[0]
    const work = state.regenerateAccount(profile, profile.accounts[0])
    profile.accounts[0].draft.message = 'manual'
    resolve({ data: { draft: { message: 'obsolete' } } })
    await work
    expect(profile.accounts[0].draft.message).toBe('manual')
    const wrong = preview()
    wrong.data.profiles[0].accounts[0].accountId = 22
    api.preview.mockResolvedValueOnce(wrong)
    await state.generatePreviews()
    expect(state.canSubmit).toBe(false)
    const partial = preview()
    partial.data.profiles[0].accounts = []
    partial.data.profiles[0].droppedAccounts = [{ accountId: 11, platform: 'facebook' }]
    api.preview.mockResolvedValueOnce(partial)
    await state.generatePreviews()
    expect(state.previewError).toContain('分級')
    await state.submit()
    await state.submitAfterTiktokReview()
    expect(api.submit).not.toHaveBeenCalled()
  })

  it('checks wall-clock time again after confirmation, including the UTC+8 day boundary', async () => {
    vi.setSystemTime(new Date('2026-01-01T15:59:00Z'))
    const state = await open()
    state.schedule.mode = 'schedule'
    expect(state.canSubmit).toBe(false)
    state.schedule.startAt = '2026-01-02T00:00:00'
    await state.generatePreviews()
    await state.submit()
    expect(state.approval.payload.schedule.startAt).toBe('2026-01-01T16:00:00.000Z')
    vi.setSystemTime(new Date('2026-01-01T16:00:00Z'))
    await state.submitAfterTiktokReview()
    expect(state.canSubmit).toBe(false)
    expect(api.submit).not.toHaveBeenCalled()
  })

  it('requires fresh direct TikTok review in addition to inline consent and final recap', async () => {
    api.accounts.mockResolvedValue([{ id: 11, platform: 'tiktok' }])
    api.creator.mockResolvedValue({ data: { remaining_post_count: 4 } })
    api.preview.mockResolvedValue(preview('post', 'tiktok'))
    const state = await open(false)
    state.selectedProfileIds = [1]
    await flush()
    state.selectedAccountIds = [11]
    state.mediaFiles = [{ name: 'test.png', path: 'test.png' }]
    await state.generatePreviews()
    Object.assign(state.tiktokPostSettings[11], { title: 'test', privacyLevel: 'SELF_ONLY', consentChecked: true })
    state.tiktokSettingsValidity[11] = true
    await state.submit()
    expect(api.creator).toHaveBeenCalledTimes(2)
    expect(state.tiktokReviewVisible).toBe(true)
    expect(state.tiktokPostSettings[11].consentChecked).toBe(false)
    await state.onTiktokReviewPublish()
    expect(state.approval).toBeNull()
    state.updateTiktokReviewField('consentChecked', true)
    await state.onTiktokReviewPublish()
    expect(state.approval.payload.tiktokPostSettings[11].privacyLevel).toBe('SELF_ONLY')
    expect(api.submit).not.toHaveBeenCalled()
    state.brief = 'changed'
    expect(state.tiktokPostSettings[11].consentChecked).toBe(false)
    await state.submitAfterTiktokReview()
    expect(api.submit).not.toHaveBeenCalled()
  })
})
