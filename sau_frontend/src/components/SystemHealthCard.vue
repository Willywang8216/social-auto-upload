<template>
  <el-card class="system-health" shadow="never">
    <div class="sh-head">
      <span class="sh-title">系統健康</span>
      <div class="sh-tags">
        <el-tag
          :type="offloadTagType"
          effect="plain"
          size="small"
        >
          Offload {{ offloadLabel }}
        </el-tag>
        <el-tag type="info" effect="plain" size="small">
          排程 {{ publishCounts.pending ?? '—' }} 待發
        </el-tag>
        <el-tag type="info" effect="plain" size="small">
          成功 {{ publishCounts.succeeded ?? '—' }}
        </el-tag>
        <el-tag
          v-if="Number(publishCounts.failed) > 0"
          type="warning"
          effect="plain"
          size="small"
        >
          失敗 {{ publishCounts.failed }}
        </el-tag>
        <el-tag v-for="status in ['blocked', 'awaiting_delivery', 'needs_review'].filter(s => Number(publishCounts[s]) > 0)" :key="status" :type="publishStatusType(status)" effect="plain" size="small">
          {{ publishStatusLabel(status) }} {{ publishCounts[status] }}
        </el-tag>
      </div>
      <div class="spacer" />
      <span class="sh-time">{{ offload.lastRun || '—' }}</span>
      <el-button size="small" text @click="load" :loading="loading">更新</el-button>
    </div>

    <div class="sh-detail">
      <span>Offload：rc={{ offload.exitCode ?? '—' }} · 本機檔案 {{ offload.localFiles ?? '—' }}</span>
      <span class="dot">·</span>
      <span>傳入佇列：待發 {{ count(inbox.ready) }} / 待確認 {{ count(inbox.pending) }} / 隔離 {{ count(inbox.quarantined) }}</span>
      <span class="dot">·</span>
      <span>每日摘要：{{ digest.lastSent || '—' }}</span>
    </div>
    <div v-if="publishHealth" class="sh-detail">
      <span>已確認送達／全部終態（含取消）：{{ percentage(publishCounts.deliveryRate) }}</span>
      <span>歷史成功率（不含取消）：{{ successRate }}</span>
      <span>已取消：{{ count(publishCounts.cancelled) }}</span>
      <span>停滯任務：{{ publishHealth.staleTargets?.length ?? 0 }}</span>
      <span>需重新連線帳號：{{ count(publishCounts.accountsNeedingReconnect ?? publishHealth.accountsNeedingReconnect?.length) }}</span>
      <span>近期錯誤群組：{{ publishHealth.recentFailures?.length ?? 0 }}</span>
      <span>{{ publishHealth.timestamp || '' }}</span>
    </div>
    <div v-else-if="publishHealthUnavailable" class="sh-detail" role="status">發佈健康摘要暫不可用；不影響既有功能。</div>

    <section v-if="publishHealth" class="sh-supply">
      <strong>未來 24 小時／7 天 · 各品牌可發量</strong>
      <span class="sh-time"> 快照：{{ timestamp(supply?.asOf) }}</span>
      <div v-if="windows.length" class="sh-scroll">
        <table aria-label="各品牌排程目標與可發量">
          <thead><tr>
            <th>品牌</th><th>期間</th><th>已排</th><th>可發</th><th>待核實</th><th>待重連</th>
            <th>缺媒體</th><th>暫停</th><th>待回執</th><th>判讀</th>
          </tr></thead>
          <tbody>
            <tr v-for="row in windows" :key="`${row.profileId}:${row.hours}`">
              <th scope="row">{{ profileNames.get(row.profileId) }} #{{ row.profileId }}</th>
              <td>{{ row.hours === 24 ? '24 小時' : '7 天' }}</td>
              <td>{{ count(row.scheduled) }}</td><td><strong>{{ count(row.ready) }}</strong></td>
              <td>{{ count(row.unverified) }}</td><td>{{ count(row.reconnect) }}</td>
              <td>{{ count(row.missingMedia) }}</td><td>{{ count(row.held) }}</td>
              <td>{{ count(row.awaitingDelivery) }}</td><td>{{ supplyState(row) }}</td>
            </tr>
          </tbody>
        </table>
      </div>
      <p v-else role="status">尚無品牌供給資料，可發量未知；不代表發佈失敗。</p>
      <p v-if="windows.length">兩個期間重疊，請勿相加。待核實不計入可發；可發不是已送達。</p>
      <ul>
        <li v-if="hasReason('unverified')">待核實：請檢查素材來源、帳號與最近預檢時間，等候驗證。</li>
        <li v-if="hasReason('missingMedia') || inbox.quarantined > 0">缺媒體或隔離：核對來源與隔離原因，缺檔請補新素材後再預檢。</li>
        <li v-if="hasReason('held')">暫停：請在發佈佇列檢查限制、分級及人工審核原因。</li>
        <li v-if="hasReason('awaitingDelivery')">待回執：先在佇列核對平台回執，勿重送。</li>
        <li v-if="hasReason('reconnect') || reconnect.length">
          待重連旗標不等於連線已失效。請持有人在帳號管理核對品牌與帳號，逐一重連並驗證；無法恢復時排除或停用並記錄原因。
          <span v-for="item in reconnect" :key="item.id"> {{ identifier(item.platform) }} #{{ item.id }}</span>
        </li>
      </ul>
      <details v-if="reasons.length">
        <summary>佇列預檢原因（跨期間）</summary>
        <p v-for="target in reasons" :key="target.targetId">目標 #{{ target.targetId }} · {{ publishReadinessDetails(target) }}</p>
      </details>
      <div v-if="supply?.history" class="sh-detail">
        <strong>歷史待核對</strong>
        <span>缺少原因：{{ count(supply.history.missingReasons) }}</span>
        <span>狀態矛盾：{{ count(supply.history.contradictions) }}</span>
        <span>空任務：{{ count(supply.history.emptyJobs) }}</span>
      </div>
      <div v-if="operations.length" class="sh-detail">
        <strong>最近作業</strong>
        <span v-for="[name, op] in operations" :key="name">{{ identifier(name) }}：{{ identifier(op?.status) }} · {{ operationTime(op?.at) }}</span>
      </div>
    </section>
  </el-card>
</template>

<script setup>
import { computed, onBeforeUnmount, onMounted, ref } from 'vue'
import { http } from '@/utils/request'
import { publishReadinessDetails, publishStatusLabel, publishStatusType } from '@/utils/publish-status'

const props = defineProps({ profiles: { type: Array, default: () => [] } })
const profileNames = computed(() => new Map(props.profiles.map(p => [p.id, p.name])))

const loading = ref(false)
const offload = ref({})
const inbox = ref({})
const digest = ref({})
const publish = ref({})

const publishHealth = ref(null)
const publishHealthUnavailable = ref(false)
const supply = computed(() => publishHealth.value?.supply)
const windows = computed(() => {
  const rows = supply.value?.windows
  return Array.isArray(rows) ? rows.filter(r => Number.isSafeInteger(r?.profileId) && [24, 168].includes(r.hours))
    .sort((a, b) => a.profileId - b.profileId || a.hours - b.hours) : []
})
const reconnect = computed(() => {
  const items = publishHealth.value?.accountsNeedingReconnect
  return Array.isArray(items) ? items.filter(item => Number.isSafeInteger(item?.id)) : []
})
const reasons = computed(() => {
  const items = publishHealth.value?.readiness?.targets
  return Array.isArray(items) ? items.filter(item => Number.isSafeInteger(item?.targetId) && item.phase !== 'ready') : []
})
const operations = computed(() => Object.entries(supply.value?.operations || {}))
const identifier = value => typeof value === 'string' && /^[\w.-]{1,64}$/.test(value) ? value : '未知'
const timestamp = value => typeof value === 'string' && Number.isFinite(Date.parse(value)) ? value : '時間未知'
const count = value => Number.isSafeInteger(value) && value >= 0 ? value : '—'
const hasReason = key => windows.value.some(row => row[key] > 0)

function operationTime(at) {
  const time = timestamp(at)
  const elapsed = Date.parse(supply.value?.asOf) - Date.parse(time)
  if (!Number.isFinite(elapsed) || elapsed < 0) return time
  const age = elapsed < 3600000 ? `${Math.floor(elapsed / 60000)} 分鐘` : `${Math.floor(elapsed / 3600000)} 小時`
  return `${time}（距快照 ${age}）`
}

function supplyState(row) {
  if (count(row.scheduled) === '—' || count(row.ready) === '—') return '未知'
  if (!row.scheduled && !row.ready) return row.awaitingDelivery ? '等待回執' : '無排程供稿（非故障）'
  if (!row.ready) return '已排但尚不可發'
  return row.ready < row.scheduled ? '部分可發' : '已有可發目標'
}
let controller = null
const publishCounts = computed(() => publishHealth.value?.totals || publish.value.targetsByStatus || {})
function percentage(rate) {
  return Number.isFinite(rate) && rate >= 0 && rate <= 1 ? `${Math.round(rate * 1000) / 10}%` : '—'
}
const successRate = computed(() => {
  const { succeeded, failed, overallSuccessRate } = publishCounts.value
  return succeeded + failed > 0 ? percentage(overallSuccessRate) : '—'
})

const offloadLabel = computed(() => {
  if (offload.value.healthy === true) return '正常'
  if (offload.value.healthy === false) return '失敗'
  return '未知'
})

const offloadTagType = computed(() => {
  if (offload.value.healthy === true) return 'success'
  if (offload.value.healthy === false) return 'danger'
  return 'info'
})

async function load() {
  if (loading.value) return
  loading.value = true
  controller = new AbortController()
  const signal = controller.signal
  const config = { silentError: true, signal, timeout: 10000 }
  const [systemResult, publishResult] = await Promise.allSettled([
    http.get('/api/system/health', undefined, config),
    http.get('/api/publish/health', undefined, config),
  ])
  if (signal.aborted) return
  if (systemResult.status === 'fulfilled') {
    const data = systemResult.value?.data || {}
    offload.value = data.offload || {}
    inbox.value = data.inbox || {}
    digest.value = data.digest || {}
    publish.value = data.publish || {}
  }
  const snapshot = publishResult.status === 'fulfilled' ? publishResult.value?.data : null
  publishHealth.value = snapshot?.totals && typeof snapshot.totals === 'object' && !Array.isArray(snapshot.totals) ? snapshot : null
  publishHealthUnavailable.value = !publishHealth.value
  loading.value = false
}

onMounted(load)
onBeforeUnmount(() => controller?.abort())
</script>

<style scoped>
.system-health {
  margin-bottom: var(--space-4, 16px);
  background: var(--panel);
  border: 1px solid var(--line);
  border-radius: var(--r-lg, 12px);
}
.sh-head {
  display: flex;
  align-items: center;
  gap: 10px;
  flex-wrap: wrap;
}
.sh-title {
  font-weight: 600;
  font-size: 14px;
}
.sh-tags {
  display: flex;
  gap: 6px;
  flex-wrap: wrap;
}
.spacer { flex: 1; }
.sh-time {
  font-size: 12px;
  color: var(--text-2);
  font-variant-numeric: tabular-nums;
}
.sh-detail {
  margin-top: 10px;
  font-size: 12px;
  color: var(--text-2);
  display: flex;
  gap: 6px;
  flex-wrap: wrap;
}
.dot { opacity: 0.5; }
.sh-supply { border-top: 1px solid var(--line); margin-top: 12px; padding-top: 12px; font-size: 13px; }
.sh-scroll { overflow: auto; max-height: 320px; margin-top: 8px; }
.sh-scroll table { border-collapse: collapse; width: 100%; white-space: nowrap; font-variant-numeric: tabular-nums; }
.sh-scroll th, .sh-scroll td { padding: 6px 10px; border-bottom: 1px solid var(--line); text-align: start; }
.sh-scroll thead { position: sticky; top: 0; background: var(--panel); }
.sh-supply ul { padding-left: 18px; line-height: 1.6; }
.sh-supply summary { cursor: pointer; }
</style>
