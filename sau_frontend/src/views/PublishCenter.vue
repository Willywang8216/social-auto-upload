<template>
  <div class="publish-center">
    <details @toggle="healthOpen = $event.target.open">
      <summary>發佈健康與可發量（24 小時／7 天）</summary>
      <SystemHealthCard v-if="healthOpen" :profiles="profilesStore.profiles" />
    </details>
    <!-- Header: template controls -->
    <el-card class="pc-card pc-card--header" shadow="never">
      <div class="pc-header-row">
        <div class="pc-header-left">
          <el-select
            v-model="selectedTemplateId"
            placeholder="載入範本"
            clearable
            filterable
            style="width: 280px"
            @change="onTemplateSelected"
          >
            <el-option
              v-for="template in templatesStore.templates"
              :key="template.id"
              :label="template.name"
              :value="template.id"
            />
          </el-select>
          <el-button type="primary" plain @click="showSaveTemplateDialog">
            另存為範本
          </el-button>
          <el-button @click="resetForm">重置</el-button>
          <router-link to="/template-management" class="pc-link">範本管理</router-link>
        </div>
        <div class="pc-header-right">
          <el-tag v-if="loadedTemplateName" type="info">已套用：{{ loadedTemplateName }}</el-tag>
        </div>
      </div>
    </el-card>

    <!-- 1. Media -->
    <el-card class="pc-card" shadow="never">
      <template #header>
        <div class="pc-section-header">
          <h3>1. 媒體素材</h3>
          <span class="pc-subtle">可上傳一個或多個圖片 / 影片</span>
        </div>
      </template>
      <el-upload
        drag
        multiple
        :auto-upload="false"
        :show-file-list="false"
        :on-change="handleFileSelect"
        accept="image/*,video/*"
      >
        <el-icon class="el-icon--upload"><UploadFilled /></el-icon>
        <div class="el-upload__text">拖曳檔案到此或<em>點擊上傳</em></div>
        <template #tip>
          <div class="el-upload__tip">支援多檔上傳。單媒體平台 (Tencent / TikTok / YouTube …) 若上傳多個檔案，會自動拆成多則貼文、每 {{ STAGGER_MINUTES }} 分鐘間隔發佈。</div>
        </template>
      </el-upload>
      <!-- Upload progress -->
      <div v-if="uploadingFiles.length > 0" class="pc-upload-progress-list">
        <div v-for="uf in uploadingFiles" :key="uf.name" class="pc-upload-progress-item">
          <span class="pc-upload-filename">{{ uf.name }}</span>
          <el-progress
            :percentage="uf.percent"
            :stroke-width="8"
            :status="uf.percent >= 100 ? 'success' : ''"
            style="flex: 1;"
          />
        </div>
      </div>
      <el-button class="pc-mb-8" link @click="openMaterialLibrary">從素材庫挑選</el-button>
      <div v-if="mediaFiles.length > 0" class="pc-media-list">
        <div v-for="(file, idx) in mediaFiles" :key="file.path + idx" class="pc-media-item">
          <div class="pc-media-preview">
            <video
              v-if="isVideo(file.path)"
              :src="file.publicUrl || ('/getFile?filename=' + encodeURIComponent(file.path))"
              preload="metadata"
              muted
              class="pc-media-thumb"
            />
            <img
              v-else
              :src="file.publicUrl || ('/getFile?filename=' + encodeURIComponent(file.path))"
              class="pc-media-thumb"
              alt=""
            />
          </div>
          <div class="pc-media-info">
            <el-tag :type="isVideo(file.path) ? 'success' : 'primary'" size="small">{{ isVideo(file.path) ? '影片' : '圖片' }}</el-tag>
            <span class="pc-media-name">{{ file.name }}</span>
            <span v-if="isVideo(file.path) && videoDurations[file.path] !== undefined" class="pc-media-duration">
              <template v-if="videoDurations[file.path] !== null">{{ formatDuration(videoDurations[file.path]) }}</template>
              <template v-else>...</template>
            </span>
          </div>
          <el-button text type="danger" size="small" @click="removeMedia(idx)">移除</el-button>
        </div>
        <!-- TikTok duration limit warning -->
        <el-alert
          v-if="tiktokMaxDuration && videoDurationWarnings.length > 0"
          :title="`以下影片超過 TikTok 限制的 ${tiktokMaxDuration} 秒：` + videoDurationWarnings.map(w => `${w.name} (${Math.round(w.duration)}s)`).join('、')"
          type="error"
          :closable="false"
          show-icon
          style="margin-top: 8px;"
        />
        <div v-if="tiktokMaxDuration" class="pc-duration-hint">
          TikTok 影片長度限制：{{ tiktokMaxDuration }} 秒
        </div>
      </div>
    </el-card>

    <!-- 2. Profiles -->
    <el-card class="pc-card" shadow="never">
      <template #header>
        <div class="pc-section-header">
          <h3>2. 目標 Profile</h3>
          <span class="pc-subtle">可複選；每個 profile 會用各自的 AI 設定與系統提示</span>
        </div>
      </template>
      <el-checkbox-group v-model="selectedProfileIds">
        <el-checkbox
          v-for="profile in profilesStore.profiles"
          :key="profile.id"
          :label="profile.id"
        >
          {{ profile.name }}
        </el-checkbox>
      </el-checkbox-group>
      <div v-if="selectedProfileIds.length === 0" class="pc-help">尚未選擇任何 profile</div>
      <div v-for="profileId in selectedProfileIds" :key="`accts-${profileId}`" class="pc-profile-accounts">
        <div class="pc-profile-title">{{ findProfile(profileId)?.name }} 的帳號（請自行勾選）：</div>
        <el-checkbox-group v-model="selectedAccountIds">
          <el-checkbox
            v-for="account in accountsForProfile(profileId)"
            :key="account.id"
            :label="account.id"
            :disabled="needsReconnect(account)"
          >
            <div class="pc-account-option">
              <img
                v-if="accountAvatar(account)"
                :src="accountAvatar(account)"
                class="pc-account-avatar"
                alt=""
                @error="(e) => e.target.style.display = 'none'"
              />
              <span>{{ account.account_name }} ({{ account.platform }})</span>
              <span v-if="needsReconnect(account)">需由持有人在帳號管理重新連線並驗證，再重選品牌</span>
            </div>
          </el-checkbox>
        </el-checkbox-group>
        <span v-if="accountLoads[profileId] === 'loading'" role="status">正在載入帳號…</span>
        <span v-else-if="accountLoads[profileId] === 'error'" role="alert">
          帳號載入失敗 <el-button size="small" @click="loadAccounts(profileId)">重試此品牌</el-button>
        </span>
        <span v-else-if="!accountsForProfile(profileId).length" class="pc-help">此品牌沒有啟用的帳號</span>
      </div>
    </el-card>

    <!-- 3. Processing options -->
    <el-card class="pc-card" shadow="never">
      <template #header>
        <div class="pc-section-header">
          <h3>3. 處理選項</h3>
        </div>
      </template>
      <div class="pc-options-grid">
        <el-checkbox v-model="options.watermark">套用浮水印（圖片與影片）</el-checkbox>
        <el-checkbox v-model="options.intro">加入片頭（影片）</el-checkbox>
        <el-checkbox v-model="options.outro">加入片尾（影片）</el-checkbox>
        <el-checkbox v-model="options.linkInFirstComment">連結放第一則留言（支援的平台）</el-checkbox>
        <el-checkbox v-if="hasTiktokSelected && !isTiktokSandbox" v-model="options.tiktokDirectPost">
          直接發佈到 TikTok（跳過草稿）
        </el-checkbox>
        <el-alert
          v-if="isTiktokSandbox"
          title="TikTok 開發模式：影片將直接發佈到個人檔案（草稿功能需通過 App 審核後才能使用）"
          type="info"
          show-icon
          :closable="false"
          style="margin-top: 8px;"
        />
        <el-alert
          v-if="hasTiktokSelected && options.watermark"
          type="warning"
          show-icon
          :closable="false"
          style="margin-top: 8px;"
        >
          TikTok 不允許促銷浮水印，發佈到 TikTok 的內容將不會套用浮水印。
          <a href="https://developers.tiktok.com/doc/content-sharing-guidelines" target="_blank" rel="noopener" style="color: #409eff; margin-left: 4px;">
            查看規範
          </a>
        </el-alert>
      </div>
      <el-divider />
      <div class="pc-screenshots">
        <el-checkbox v-model="options.screenshots.enabled">從影片擷取截圖</el-checkbox>
        <div v-if="options.screenshots.enabled" class="pc-screenshots-row">
          <span>張數：</span>
          <el-input-number v-model="options.screenshots.count" :min="1" :max="20" />
          <span class="pc-subtle">指定時間（逗號分隔 HH:MM:SS，留空為隨機）：</span>
          <el-input
            v-model="options.screenshots.timestampsRaw"
            placeholder="如 00:05, 00:30, 01:15"
            style="width: 280px"
          />
        </div>
        <div class="pc-subtle pc-mt-4">
          檔名格式：<code>原始檔名_YYYYMMDD-HHMMSS_screenshotN.jpg</code>
        </div>
      </div>
    </el-card>

    <el-card class="pc-card" shadow="never">
      <template #header><div class="pc-section-header"><h3>4. 排程</h3></div></template>
      <el-radio-group v-model="schedule.mode">
        <el-radio label="now">立即發佈</el-radio>
        <el-radio label="schedule">排程發佈</el-radio>
      </el-radio-group>
      <div v-if="schedule.mode === 'schedule'" class="pc-mt-8">
        <el-date-picker v-model="schedule.startAt" type="datetime" placeholder="首則貼文時間（UTC+08:00）"
          format="YYYY-MM-DD HH:mm" value-format="YYYY-MM-DD[T]HH:mm:00" style="width: 280px" />
        <span class="pc-subtle pc-ml-8">UTC+08:00，未來 90 天內。單媒體拆分每則間隔 {{ STAGGER_MINUTES }} 分鐘。</span>
        <p role="status">{{ timing.error || timing.label }}</p>
      </div>
    </el-card>

    <!-- Brief -->
    <el-card class="pc-card" shadow="never">
      <template #header>
        <div class="pc-section-header">
          <h3>5. 貼文簡介</h3>
          <span class="pc-subtle">告訴 AI 這篇貼文要傳達什麼</span>
        </div>
      </template>
      <el-input
        v-model="brief"
        type="textarea"
        :rows="4"
        placeholder="例：宣傳新品發佈活動，強調限定折扣與時間，鼓勵留言互動"
      />
      <div class="pc-actions">
        <el-button
          type="primary"
          :loading="generating"
          :disabled="!canGeneratePreviews || submitting"
          @click="generatePreviews"
        >
          生成各帳號草稿
        </el-button>
        <span class="pc-help" role="status">{{ previewError || inputError || '變更素材、品牌、帳號、選項、排程或簡介會清除草稿，請重新生成。' }}</span>
      </div>
    </el-card>

    <!-- Per-profile drafts -->
    <el-card v-if="previews.length > 0" class="pc-card" shadow="never">
      <template #header>
        <div class="pc-section-header">
          <h3>6. 各帳號草稿</h3>
          <span class="pc-subtle">可逐一編輯，或點選「重新生成」要求 AI 改寫</span>
        </div>
      </template>
      <el-collapse v-model="expandedProfiles">
        <el-collapse-item
          v-for="profile in previews"
          :key="profile.profileId"
          :name="profile.profileId"
        >
          <template #title>
            <strong>{{ profile.profileName }}</strong>
            <span class="pc-subtle pc-ml-8">{{ profile.accounts.length }} 個帳號</span>
          </template>
          <div v-for="account in profile.accounts" :key="account.accountId" class="pc-account-draft">
            <div class="pc-account-head">
              <el-tag :type="account.supportsMultiMedia ? 'success' : 'warning'">{{ account.platform }}</el-tag>
              <span class="pc-account-name">{{ account.accountName }}</span>
              <span class="pc-subtle">
                {{ countChars(account.draft.message) }}
                <template v-if="account.maxChars">/ {{ account.maxChars }}</template>
              </span>
              <el-button
                size="small"
                :loading="regeneratingKey === draftKey(profile.profileId, account.accountId)"
                :disabled="!!regeneratingKey || submitting"
                @click="regenerateAccount(profile, account)"
              >
                重新生成
              </el-button>
              <el-tag v-if="!account.supportsMultiMedia && mediaFiles.length > 1" type="info" size="small">
                {{ mediaFiles.length }} 則貼文，每 {{ STAGGER_MINUTES }} 分鐘
              </el-tag>
            </div>
            <div v-if="account.platform !== 'tiktok'" class="pc-draft-field">
              <el-text size="small" type="info">標題：</el-text>
              <el-input
                v-model="account.draft.title"
                placeholder="輸入標題"
                :maxlength="150"
                show-word-limit
                size="small"
              />
            </div>
            <div class="pc-draft-field">
              <el-text size="small" type="info">{{ account.platform === 'tiktok' ? '標題 / 說明文字：' : '說明文字：' }}</el-text>
              <el-input
                v-model="account.draft.message"
                type="textarea"
                :rows="4"
                :maxlength="account.maxChars || undefined"
              />
            </div>
            <div v-if="account.supportsFirstComment && options.linkInFirstComment" class="pc-first-comment">
              <span class="pc-subtle">第一則留言：</span>
              <el-input v-model="account.draft.firstComment" placeholder="貼文連結等資訊" />
            </div>
            <!-- Reddit subreddits selector -->
            <div v-if="account.platform === 'reddit'" class="pc-draft-field">
              <el-text size="small" type="info">Subreddits：</el-text>
              <el-select
                v-model="account.draft.subreddits"
                multiple
                filterable
                allow-create
                default-first-option
                placeholder="Enter subreddit names (e.g. videos, funny)"
                size="small"
                style="width: 100%"
              >
                <el-option
                  v-for="sub in (account.configSubreddits || [])"
                  :key="sub"
                  :label="'r/' + sub"
                  :value="sub"
                />
              </el-select>
              <el-text size="small" type="info" style="margin-top:4px;display:block">
                Type a subreddit name and press Enter to add. These override the account defaults.
              </el-text>
            </div>
            <!-- Telegram chat ids selector (multi-target) -->
            <div v-else-if="account.platform === 'telegram'" class="pc-draft-field">
              <el-text size="small" type="info">目標 chats（單一 bot 一次發送至多個）：</el-text>
              <el-select
                v-model="account.draft.chatIds"
                multiple
                filterable
                allow-create
                default-first-option
                :loading="telegramTargetsLoading"
                placeholder="搜尋目標名稱，Enter 可直接新增"
                size="small"
                style="width: 100%"
                @visible-change="(open) => open && loadTelegramTargets()"
              >
                <!-- Account-default targets first (named), then every chat the
                     account can post to (groups I'm in + channels I admin). -->
                <el-option
                  v-for="(chatId, index) in (account.configChatIds || [])"
                  :key="'cfg-' + chatId"
                  :label="(account.configChatTitles || [])[index] || chatId"
                  :value="chatId"
                />
                <el-option
                  v-for="t in telegramTargets"
                  :key="'all-' + (t.chatId || t.username)"
                  :label="t.title ? `${t.title}${t.username ? ' (@' + t.username + ')' : ''} · ${t.kind}` : (t.chatId || t.username)"
                  :value="t.chatId || t.username"
                />
              </el-select>
              <el-text size="small" type="info" style="margin-top:4px;display:block">
                預設為此帳號目標；下拉可搜尋你加入的所有群組 / 管理的頻道，勾選後即改發選中目標。
              </el-text>
            </div>
            <!-- TikTok per-post settings (audit compliance) -->
            <TikTokPostSettings
              v-if="account.platform === 'tiktok'"
              :model-value="tiktokPostSettings[account.accountId] || {}"
              :creator-info="tiktokCreatorInfo[account.accountId] || null"
              :account-avatar="getAccountAvatar(account.accountId)"
              :is-photo-post="!mediaFiles.some(f => isVideo(f.path))"
              :media-files="mediaFiles"
              @update:model-value="tiktokPostSettings[account.accountId] = $event"
              @validity-change="tiktokSettingsValidity[account.accountId] = $event"
            />
          </div>
        </el-collapse-item>
      </el-collapse>
    </el-card>

    <el-dialog :model-value="!!approval" title="確認本次發佈內容" width="min(640px, 95vw)"
      @update:model-value="open => { if (!open) approval = null }">
      <div v-if="approval" class="pc-recap">
        <strong>{{ approval.time }}</strong>
        <p>素材（依序）：</p>
        <ol><li v-for="(name, i) in approval.media" :key="i">{{ name }}</li></ol>
        <p>簡介：{{ approval.payload.brief || '—' }}</p>
        <p>處理：{{ approval.processing }}</p>
        <section v-for="profile in approval.profiles" :key="profile.profileId">
          <strong>{{ profile.profileName }} #{{ profile.profileId }} · 分級：{{ profile.contentRating || '未知' }}</strong>
          <div v-for="account in profile.accounts" :key="account.accountId" class="pc-profile-accounts">
            <strong>{{ account.platform }} · {{ account.accountName }} #{{ account.accountId }}</strong>
            <p v-if="account.draft.title">{{ account.draft.title }}</p>
            <p>{{ account.draft.message || '（無說明文字）' }}</p>
            <p v-if="account.draft.hashtags?.length">{{ account.draft.hashtags }}</p>
            <p v-if="account.draft.firstComment">第一則留言：{{ account.draft.firstComment }}</p>
            <p v-if="account.platform === 'telegram'">Chats：{{ account.draft.chatIds?.join?.('、') || '帳號預設' }}</p>
            <p v-if="account.platform === 'reddit'">Subreddits：{{ account.draft.subreddits?.join?.('、') || '帳號預設' }}</p>
            <p v-if="account.platform === 'tiktok'">TikTok：{{ tiktokSummary(approval.payload.tiktokPostSettings[account.accountId]) }}</p>
            <p v-if="!account.supportsMultiMedia && approval.media.length > 1">拆分 {{ approval.media.length }} 則，每 {{ STAGGER_MINUTES }} 分鐘一則</p>
          </div>
        </section>
      </div>
      <template #footer>
        <span v-if="timing.error" role="alert">{{ timing.error }}</span>
        <el-button @click="approval = null">返回修改</el-button>
        <el-button type="primary" :disabled="!canSubmit" @click="submitAfterTiktokReview">確認並送出</el-button>
      </template>
    </el-dialog>

    <!-- 7. Publish -->
    <el-card class="pc-card pc-card--footer" shadow="never">
      <el-alert
        v-if="hasPostLimitWarning"
        title="TikTok 帳號即將達到每日發佈上限，建議儘快發佈"
        type="warning"
        show-icon
        :closable="false"
        style="margin-bottom: 12px;"
      />
      <div class="pc-footer-row">
        <el-tooltip
          :disabled="canSubmit"
          :content="disabledReason"
          placement="top"
        >
          <el-button :loading="submitting" type="success" size="large" :disabled="!canSubmit" @click="submit">
            {{ schedule.mode === 'now' ? '核對立即發佈內容' : '核對排程內容' }}
          </el-button>
        </el-tooltip>
        <el-button size="large" :disabled="submitting" @click="resetForm">取消</el-button>
      </div>
      <div v-if="submitResult" class="pc-submit-result">
        <el-alert
          :title="submitDisplay.message"
          :type="submitDisplay.type"
          :closable="false"
          show-icon
        />
        <p v-if="submitResult.submissionId" class="pc-subtle">提交編號：{{ submitResult.submissionId }}</p>
        <p v-if="submitResult.error" class="pc-subtle">{{ submitResult.error }}</p>
        <router-link to="/jobs" class="pc-link">檢查發佈佇列（確認結果前請勿重複發佈）</router-link>
        <div v-for="campaignId in submitResult.campaignIds || []" :key="campaignId" class="pc-jobs-list">
          <span>準備 #{{ campaignId }} · </span>
          <el-tag :type="publishStatusType(preparations[campaignId]?.status || 'preparing')" size="small">
            {{ publishStatusLabel(preparations[campaignId]?.status || 'preparing') }}
          </el-tag>
          <span class="pc-subtle pc-ml-8">{{ preparations[campaignId]?.progressLabel || '正在取得準備進度' }}</span>
          <p v-if="campaignFailureReason(preparations[campaignId])" class="pc-subtle">原因：{{ campaignFailureReason(preparations[campaignId]) }}</p>
          <p class="pc-subtle" role="status">{{ pollingStatusText(preparationPolling[campaignId]) }}</p>
          <el-button v-if="['error', 'paused', 'stopped'].includes(preparationPolling[campaignId]?.status)" size="small" @click="startPreparationPolling(campaignId)">更新準備狀態</el-button>
        </div>
        <el-alert
          v-if="hasTiktokSelected && submitResult.jobs?.length"
          title="TikTok 內容可能需要幾分鐘的處理時間才會在平台上顯示。"
          type="info"
          show-icon
          :closable="false"
          style="margin-top: 8px;"
        />
        <div v-if="submittedJobs.length" class="pc-jobs-list">
          <div v-for="job in submittedJobs" :key="job.id">
            <router-link :to="`/jobs?job=${job.id}`" class="pc-link">Job #{{ job.id }}</router-link>
            <span class="pc-subtle pc-ml-8">{{ job.platform }} — {{ job.totalTargets ?? '—' }} target(s)</span>
            <el-tag :type="publishStatusType(job.status)" size="small" style="margin-left: 8px;">{{ publishStatusLabel(job.status) }}</el-tag>
            <p v-if="publishActionHint(job.status)" class="pc-subtle">{{ publishActionHint(job.status) }}</p>
            <p v-if="job.payload?.publishReadiness" class="pc-subtle">{{ publishReadinessDetails(job.payload.publishReadiness) }}</p>
            <p v-for="target in (job.targets || []).filter(t => targetReliabilityDetails(t))" :key="target.id" class="pc-subtle">
              #{{ target.id }} · {{ publishStatusLabel(target.status) }} · {{ targetReliabilityDetails(target) }}
            </p>
            <p class="pc-subtle" role="status">{{ pollingStatusText(jobsStore.pollingByJobId[job.id]) }}</p>
            <el-button v-if="['error', 'paused', 'stopped'].includes(jobsStore.pollingByJobId[job.id]?.status)" size="small" @click="jobsStore.startPolling(job.id)">更新狀態（不重送）</el-button>
          </div>
        </div>
      </div>
    </el-card>

    <!-- Save template dialog -->
    <el-dialog v-model="saveTemplateDialogVisible" title="另存為範本" width="520px">
      <el-form label-position="top">
        <el-form-item label="名稱" required>
          <el-input v-model="saveTemplateForm.name" />
        </el-form-item>
        <el-form-item label="說明">
          <el-input v-model="saveTemplateForm.description" type="textarea" :rows="2" />
        </el-form-item>
        <el-form-item label="儲存哪些設定">
          <el-checkbox-group v-model="saveTemplateForm.includedSettings">
            <el-checkbox label="profileIds">所選 Profiles</el-checkbox>
            <el-checkbox label="accountIds">所選帳號</el-checkbox>
            <el-checkbox label="watermark">浮水印開關</el-checkbox>
            <el-checkbox label="intro">片頭開關</el-checkbox>
            <el-checkbox label="outro">片尾開關</el-checkbox>
            <el-checkbox label="linkInFirstComment">連結放留言</el-checkbox>
            <el-checkbox label="screenshots">截圖設定</el-checkbox>
            <el-checkbox label="schedule">排程設定</el-checkbox>
          </el-checkbox-group>
        </el-form-item>
      </el-form>
      <template #footer>
        <el-button @click="saveTemplateDialogVisible = false">取消</el-button>
        <el-button type="primary" :loading="saving" @click="saveTemplate">儲存</el-button>
      </template>
    </el-dialog>

    <!-- Material library dialog -->
    <el-dialog v-model="materialLibraryVisible" title="素材庫" width="640px">
      <el-table :data="materialsList" max-height="420" @selection-change="onMaterialSelectionChange">
        <el-table-column type="selection" width="48" />
        <el-table-column prop="filename" label="檔名" />
        <el-table-column prop="filesize" label="大小 (MB)" width="120">
          <template #default="scope">{{ materialSizeLabel(scope?.row) }}</template>
        </el-table-column>
      </el-table>
      <template #footer>
        <el-button @click="materialLibraryVisible = false">取消</el-button>
        <el-button type="primary" @click="addMaterialsFromLibrary">加入</el-button>
      </template>
    </el-dialog>

    <!-- TikTok Review Modal -->
    <TikTokReviewModal
      v-if="tiktokReviewAccountId"
      :key="tiktokReviewAccountId"
      v-model:visible="tiktokReviewVisible"
      :creator-info="tiktokCreatorInfo[tiktokReviewAccountId] || null"
      :account-avatar="getAccountAvatar(tiktokReviewAccountId)"
      :media-preview-url="mediaFiles.length > 0 ? (mediaFiles[0].publicUrl || ('/getFile?filename=' + encodeURIComponent(mediaFiles[0].path))) : ''"
      :is-video="mediaFiles.length > 0 && isVideo(mediaFiles[0].path)"
      :title="tiktokPostSettings[tiktokReviewAccountId]?.title || ''"
      :privacy-level="tiktokPostSettings[tiktokReviewAccountId]?.privacyLevel || ''"
      :allow-comment="tiktokPostSettings[tiktokReviewAccountId]?.allowComment || false"
      :allow-duet="tiktokPostSettings[tiktokReviewAccountId]?.allowDuet || false"
      :allow-stitch="tiktokPostSettings[tiktokReviewAccountId]?.allowStitch || false"
      :content-disclosure-enabled="tiktokPostSettings[tiktokReviewAccountId]?.contentDisclosureEnabled || false"
      :your-brand="tiktokPostSettings[tiktokReviewAccountId]?.yourBrand || false"
      :branded-content="tiktokPostSettings[tiktokReviewAccountId]?.brandedContent || false"
      :consent-checked="tiktokPostSettings[tiktokReviewAccountId]?.consentChecked || false"
      :publishing="tiktokReviewPublishing"
      :creator-info-loading="tiktokCreatorInfoLoading"
      @update:title="updateTiktokReviewField('title', $event)"
      @update:privacy-level="updateTiktokReviewField('privacyLevel', $event)"
      @update:allow-comment="updateTiktokReviewField('allowComment', $event)"
      @update:allow-duet="updateTiktokReviewField('allowDuet', $event)"
      @update:allow-stitch="updateTiktokReviewField('allowStitch', $event)"
      @update:content-disclosure-enabled="updateTiktokReviewField('contentDisclosureEnabled', $event)"
      @update:your-brand="updateTiktokReviewField('yourBrand', $event)"
      @update:branded-content="updateTiktokReviewField('brandedContent', $event)"
      @update:consent-checked="updateTiktokReviewField('consentChecked', $event)"
      @publish="onTiktokReviewPublish"
    />
  </div>
</template>

<script setup>
import { computed, onBeforeUnmount, onMounted, reactive, ref, watch } from 'vue'
import { ElMessage } from 'element-plus'
import SystemHealthCard from '@/components/SystemHealthCard.vue'
import { matchesPreview, publishSchedule } from '@/utils/publish-center-logic'
import { UploadFilled } from '@element-plus/icons-vue'

import { useProfilesStore } from '@/stores/profiles'
import { usePublishTemplatesStore } from '@/stores/publish-templates'
import { getToken } from '@/utils/auth'
import { buildApiUrl } from '@/utils/api-url'
import { publishCenterApi } from '@/api/publish-center'
import { materialApi } from '@/api/material'
import { materialSizeBytes, materialSizeLabel } from '@/utils/format-bytes'
import { tiktokApi } from '@/api/tiktok'
import TikTokPostSettings from '@/components/TikTokPostSettings.vue'
import TikTokReviewModal from '@/components/TikTokReviewModal.vue'
import { useJobsStore } from '@/stores/jobs'
import { campaignsApi } from '@/api/campaigns'
import { createPoller, pollingStatusText } from '@/utils/polling'
import { campaignFailureReason, needsPublishAction, isTerminalJobStatus, publishStatusLabel, publishStatusType, publishActionHint, publishReadinessDetails, targetReliabilityDetails } from '@/utils/publish-status'
import { createPublishSubmitter, campaignPreparation, lastSubmission, rememberSubmission, submissionPresentation } from '@/utils/publish-submission'

const STAGGER_MINUTES = 5

const profilesStore = useProfilesStore()
const templatesStore = usePublishTemplatesStore()
const jobsStore = useJobsStore()
const healthOpen = ref(false)
const submitPublication = createPublishSubmitter((payload) => publishCenterApi.submit(payload, { silentError: true }))

const uploadAction = buildApiUrl('/upload')
const authHeaders = computed(() => {
  const token = getToken()
  return token ? { Authorization: `Bearer ${token}` } : {}
})

const mediaFiles = ref([]) // [{path, name, size}]
const videoDurations = reactive({}) // path -> durationSec (null while loading)
const uploadingFiles = reactive([]) // [{name, percent}]
const selectedProfileIds = ref([])
const selectedAccountIds = ref([])
const profileAccountCache = reactive({}) // profileId -> [account]
const telegramTargets = ref([]) // every chat the operator's TG account can post to
const telegramTargetsLoading = ref(false)
let telegramTargetsFetched = false

async function loadTelegramTargets() {
  if (telegramTargetsFetched) return
  telegramTargetsLoading.value = true
  try {
    const res = await fetch(buildApiUrl('/api/telegram/available-targets'), { headers: authHeaders.value })
    const json = await res.json()
    if (json?.code === 200) {
      telegramTargets.value = json.data || []
      telegramTargetsFetched = true
    }
  } catch (e) {
    // Non-fatal: the config targets still show; user can type a chat id manually.
    console.error('Failed to load Telegram targets', e)
  } finally {
    telegramTargetsLoading.value = false
  }
}

const options = reactive({
  watermark: true,
  intro: true,
  outro: true,
  linkInFirstComment: false,
  tiktokDirectPost: true,
  screenshots: {
    enabled: false,
    count: 3,
    timestampsRaw: '',
  },
})

// True when any selected account is on TikTok. Drives the visibility of
// the "Direct post (skip draft)" toggle in section 3, which TikTok's app
// review specifically wants demonstrated alongside an explicit user
// confirmation modal.
const hasTiktokSelected = computed(() => {
  for (const profileId of selectedProfileIds.value) {
    const accounts = profileAccountCache[profileId] || []
    for (const account of accounts) {
      if (account.platform === 'tiktok' && selectedAccountIds.value.includes(account.id)) {
        return true
      }
    }
  }
  return false
})

const isTiktokSandbox = computed(() => {
  for (const profileId of selectedProfileIds.value) {
    const accounts = profileAccountCache[profileId] || []
    for (const account of accounts) {
      if (account.platform === 'tiktok' && selectedAccountIds.value.includes(account.id) && account.isSandbox) {
        return true
      }
    }
  }
  return false
})
watch(isTiktokSandbox, sandbox => {
  if (sandbox) options.tiktokDirectPost = true
}, { flush: 'sync' })

const brief = ref('')
const previews = ref([]) // [{profileId, profileName, accounts: [...]}]
const expandedProfiles = ref([])
const generating = ref(false)
const regeneratingKey = ref(null)

const schedule = reactive({ mode: 'now', startAt: null })
const clock = ref(Date.now())
const timing = computed(() => publishSchedule(schedule, clock.value))
const previewError = ref('')
const approval = ref(null)
let revision = 0
let previewVersion = 0
let mediaVersion = 0
let libraryVersion = 0
let clockTimer

const submitting = ref(false)
const submitResult = ref(null)

const saveTemplateDialogVisible = ref(false)
const saveTemplateForm = reactive({
  name: '',
  description: '',
  includedSettings: ['profileIds', 'accountIds', 'watermark', 'intro', 'outro', 'linkInFirstComment', 'screenshots', 'schedule'],
})
const saving = ref(false)
const selectedTemplateId = ref(null)
const loadedTemplateName = ref('')

const materialLibraryVisible = ref(false)
const materialsList = ref([])
const selectedMaterials = ref([])

// TikTok per-post settings and creator info
const tiktokCreatorInfo = reactive({}) // accountId -> creator info response
const tiktokPostSettings = reactive({}) // accountId -> per-post settings
const tiktokSettingsValidity = reactive({}) // accountId -> boolean

// TikTok review modal state
const tiktokReviewVisible = ref(false)
const tiktokReviewAccountId = ref(null)
const tiktokReviewPublishing = ref(false)
const tiktokCreatorInfoLoading = ref(false)
const reviewedTiktok = new Set()
const creatorRequests = new Map()

function ensureTiktokSettings(accountId) {
  if (!tiktokPostSettings[accountId]) {
    tiktokPostSettings[accountId] = {
      title: '',
      privacyLevel: null,
      allowComment: false,
      allowDuet: false,
      allowStitch: false,
      contentDisclosureEnabled: false,
      yourBrand: false,
      brandedContent: false,
      consentChecked: false,
    }
  }
}

function updateTiktokReviewField(field, value) {
  if (tiktokReviewVisible.value && tiktokReviewAccountId.value) {
    if (field !== 'consentChecked') tiktokPostSettings[tiktokReviewAccountId.value].consentChecked = false
    ensureTiktokSettings(tiktokReviewAccountId.value)
    tiktokPostSettings[tiktokReviewAccountId.value][field] = value
    // Auto-switch privacy if branded content + SELF_ONLY
    if (field === 'brandedContent' && value && tiktokPostSettings[tiktokReviewAccountId.value].privacyLevel === 'SELF_ONLY') {
      tiktokPostSettings[tiktokReviewAccountId.value].privacyLevel = 'PUBLIC_TO_EVERYONE'
    }
  }
}

async function openTiktokReview(accountId) {
  ensureTiktokSettings(accountId)
  // Inline settings consent never substitutes for the per-creator review.
  tiktokPostSettings[accountId].consentChecked = false
  tiktokReviewAccountId.value = accountId
  tiktokReviewVisible.value = true
  // Always fetch fresh creator info when opening the modal (TikTok requirement)
  tiktokCreatorInfoLoading.value = true
  try {
    await fetchSingleTiktokCreatorInfo(accountId)
  } finally {
    if (tiktokReviewAccountId.value === accountId && !creatorRequests.has(accountId)) tiktokCreatorInfoLoading.value = false
  }
}

async function onTiktokReviewPublish() {
  const id = tiktokReviewAccountId.value
  if (!tiktokReviewVisible.value || tiktokCreatorInfoLoading.value || tiktokReviewPublishing.value || !canSubmit.value
    || !tiktokCreatorInfo[id] || tiktokCreatorInfo[id]._error || !tiktokPostSettings[id]?.consentChecked) return
  tiktokReviewPublishing.value = true
  try {
    reviewedTiktok.add(id)
    tiktokReviewVisible.value = false

    // Check if there are more unreviewed TikTok accounts
    const nextAccountId = getNextUnreviewedTiktokAccount()
    if (nextAccountId !== null) {
      // Open review for next account
      await openTiktokReview(nextAccountId)
    } else {
      showRecap()
    }
  } finally {
    tiktokReviewPublishing.value = false
  }
}

function getNextUnreviewedTiktokAccount() {
  for (const profileId of selectedProfileIds.value) {
    const accounts = profileAccountCache[profileId] || []
    for (const account of accounts) {
      if (account.platform === 'tiktok' && selectedAccountIds.value.includes(account.id)) {
        if (!reviewedTiktok.has(account.id)) {
          return account.id
        }
      }
    }
  }
  return null
}

// The worker's job/target snapshots are authoritative for provider delivery.
// Preparation has no job yet, so follow the existing campaign read API first.
const preparations = reactive({})
const preparationPolling = reactive({})
const preparationPollers = new Map()
const trackedJobs = new Set()
let trackingDisposed = false
const submittedJobs = computed(() => (submitResult.value?.jobs || []).map((job) => jobsStore.jobsById[job.id] || job))
const submitDisplay = computed(() => {
  const campaignIds = submitResult.value?.campaignIds || []
  const data = {
    ...submitResult.value, jobs: submittedJobs.value,
    campaigns: campaignIds.map((id) => preparations[id] || { id, status: 'preparing' }),
  }
  // A single ready campaign must not hide another campaign still preparing or
  // unavailable. Drop the receipt status only after all live snapshots arrive.
  if (data.jobs.length && data.jobs.every((job) => jobsStore.jobsById[job.id])
    && campaignIds.every((id) => preparations[id] && preparations[id].status !== 'preparing')) data.status = undefined
  return submissionPresentation(data)
})

function trackJobs(jobs) {
  if (trackingDisposed || !submitResult.value) return
  const merged = new Map((submitResult.value.jobs || []).map((job) => [String(job.id), job]))
  for (const job of jobs) {
    merged.set(String(job.id), { ...merged.get(String(job.id)), ...job })
    if (!trackedJobs.has(String(job.id))) {
      trackedJobs.add(String(job.id))
      jobsStore.startPolling(job.id)
    }
  }
  submitResult.value.jobs = [...merged.values()]
  rememberSubmission(submitResult.value)
}

function startPreparationPolling(campaignId) {
  if (trackingDisposed) return
  if (!preparationPollers.has(campaignId)) {
    preparationPollers.set(campaignId, createPoller(
      (signal) => campaignsApi.getCampaign(campaignId, { signal, silentError: true }),
      {
        interval: 2500,
        onState: (state) => { preparationPolling[campaignId] = state },
        onResult: (response) => {
          const campaign = campaignPreparation(response, campaignId)
          preparations[campaignId] = campaign
          trackJobs(campaign.jobs)
          if (needsPublishAction(campaign.status)) return 'paused'
          if (isTerminalJobStatus(campaign.status) || (campaign.status !== 'preparing' && campaign.jobs.length)) return 'completed'
        },
      }
    ))
  }
  preparationPollers.get(campaignId).start()
}

function trackSubmission() {
  if (!submitResult.value || trackingDisposed) return
  trackJobs(submitResult.value.jobs || [])
  for (const id of submitResult.value.campaignIds || []) startPreparationPolling(id)
}

function stopTracking() {
  preparationPollers.forEach((poller) => poller.stop())
  preparationPollers.clear()
  trackedJobs.forEach((id) => jobsStore.stopPolling(id))
  trackedJobs.clear()
  Object.keys(preparations).forEach((id) => delete preparations[id])
  Object.keys(preparationPolling).forEach((id) => delete preparationPolling[id])
}

onBeforeUnmount(() => {
  trackingDisposed = true
  clearInterval(clockTimer)
  previewVersion++
  mediaVersion++
  libraryVersion++
  accountRequests.clear()
  creatorRequests.clear()
  stopTracking()
})

onMounted(async () => {
  clockTimer = setInterval(() => {
    if (schedule.mode === 'schedule') clock.value = Date.now()
  }, 1000)
  submitResult.value = lastSubmission()
  trackSubmission()
  try {
    await profilesStore.refreshProfiles()
    await templatesStore.refresh()
  } catch (err) {
    // Errors handled by axios interceptor
  }
})

function isVideo(path) {
  return /\.(mp4|mov|avi|mkv|webm|m4v)$/i.test(path || '')
}

function countChars(text) {
  return (text || '').length
}

async function fetchVideoDuration(path) {
  if (videoDurations[path] !== undefined) return
  videoDurations[path] = null // loading
  try {
    const res = await tiktokApi.getVideoInfo(path)
    const data = res?.data?.data || res?.data || {}
    videoDurations[path] = data.duration_sec ?? null
  } catch {
    videoDurations[path] = null
  }
}

function formatDuration(sec) {
  if (sec === null || sec === undefined) return ''
  const m = Math.floor(sec / 60)
  const s = Math.round(sec % 60)
  return m > 0 ? `${m}:${String(s).padStart(2, '0')}` : `${s}s`
}

// TikTok max duration from creator_info (computed from all selected TikTok accounts)
const tiktokMaxDuration = computed(() => {
  let min = Infinity
  for (const profileId of selectedProfileIds.value) {
    const accounts = profileAccountCache[profileId] || []
    for (const account of accounts) {
      if (account.platform === 'tiktok' && selectedAccountIds.value.includes(account.id)) {
        const info = tiktokCreatorInfo[account.id]
        const max = info?.max_video_post_duration_sec || info?.data?.max_video_post_duration_sec
        if (max && max < min) min = max
      }
    }
  }
  return min === Infinity ? null : min
})

const videoDurationWarnings = computed(() => {
  const max = tiktokMaxDuration.value
  if (!max) return []
  const warnings = []
  for (const f of mediaFiles.value) {
    if (!isVideo(f.path)) continue
    const dur = videoDurations[f.path]
    if (dur !== null && dur !== undefined && dur > max) {
      warnings.push({ name: f.name, duration: dur, max })
    }
  }
  return warnings
})

function isBlogPlatform(platform) {
  return ['teaching_blog', 'nw_sw_blog'].includes(platform)
}

function findProfile(profileId) {
  return profilesStore.profiles.find((p) => p.id === profileId) || null
}

function accountsForProfile(profileId) {
  return profileAccountCache[profileId] || []
}

function accountAvatar(account) {
  // Extract avatar URL from account config (stored during OAuth)
  const cfg = account.config || account.accountConfig || {}
  return cfg.avatarUrl || cfg.avatar_url || cfg.profileImageUrl || ''
}

function getAccountAvatar(accountId) {
  for (const profileId of selectedProfileIds.value) {
    const accounts = profileAccountCache[profileId] || []
    const found = accounts.find(a => a.id === accountId)
    if (found) return accountAvatar(found)
  }
  return ''
}

// Invalidate reviewed state when selection changes
function invalidateTiktokReviewState() {
  for (const accountId of Object.keys(tiktokPostSettings)) {
    if (tiktokPostSettings[accountId]?.consentChecked) {
      tiktokPostSettings[accountId].consentChecked = false
    }
  }
}

const accountLoads = reactive({})
const accountRequests = new Map()
let selectionVersion = 0

function needsReconnect(account) {
  return [true, 1, '1', 'true'].includes(account.config?._needsReconnect ?? account.needsReconnect)
}

function loadAccounts(id) {
  if (!selectedProfileIds.value.includes(id)) return
  if (accountRequests.has(id)) return accountRequests.get(id)
  accountLoads[id] = 'loading'
  const request = Promise.resolve().then(() => profilesStore.fetchAccountsForProfile(id, { enabled: true }, { cache: false }))
    .then(rows => {
      if (accountRequests.get(id) !== request) return
      if (!Array.isArray(rows)) throw new Error('Invalid accounts')
      profileAccountCache[id] = rows.filter(a => a?.id && a.enabled !== false && a.enabled !== 0
        && (a.profileId ?? a.profile_id ?? id) === id)
      accountLoads[id] = 'loaded'
    }).catch(() => {
      if (accountRequests.get(id) === request) accountLoads[id] = 'error'
    }).finally(() => {
      if (accountRequests.get(id) === request) accountRequests.delete(id)
    })
  accountRequests.set(id, request)
  return request
}

function eligibleIds(ids) {
  const eligible = selectedProfileIds.value.flatMap(accountsForProfile).filter(a => !needsReconnect(a)).map(a => a.id)
  return [...new Set(ids.filter(id => eligible.includes(id)))]
}

function onProfileSelectionChanged() {
  selectionVersion++
  for (const id of Object.keys(accountLoads)) {
    if (selectedProfileIds.value.some(selected => String(selected) === id)) continue
    accountRequests.delete(Number(id))
    delete accountLoads[id]
    delete profileAccountCache[id]
  }
  selectedAccountIds.value = eligibleIds(selectedAccountIds.value)
  for (const id of selectedProfileIds.value) {
    if (!accountLoads[id]) loadAccounts(id)
  }
}
watch(selectedProfileIds, onProfileSelectionChanged, { deep: true, flush: 'sync' })

function fetchTiktokCreatorInfo() {
  for (const profileId of selectedProfileIds.value) {
    const accounts = profileAccountCache[profileId] || []
    for (const account of accounts) {
      if (account.platform === 'tiktok' && selectedAccountIds.value.includes(account.id)) {
        const accountId = account.id
        ensureTiktokSettings(accountId)
        if (!tiktokCreatorInfo[accountId] && !creatorRequests.has(accountId)) {
          fetchSingleTiktokCreatorInfo(accountId)
        }
      }
    }
  }
}

// Always fetch fresh creator info (for modal use - no caching)
async function fetchSingleTiktokCreatorInfo(accountId) {
  const token = Symbol()
  creatorRequests.set(accountId, token)
  let info
  try {
    const resp = await tiktokApi.getCreatorInfo(accountId)
    info = resp?.data || resp || { _error: '無法取得 TikTok 資訊' }
  } catch {
    info = { _error: '無法取得 TikTok 資訊' }
  }
  if (creatorRequests.get(accountId) !== token) return
  creatorRequests.delete(accountId)
  if (selectedAccountIds.value.includes(accountId)) tiktokCreatorInfo[accountId] = info
}

function removeMedia(index) {
  mediaFiles.value.splice(index, 1)
}

const MULTIPART_THRESHOLD = 50 * 1024 * 1024 // 50MB
const MAX_FILE_SIZE = 500 * 1024 * 1024 // 500MB

async function handleFileSelect(uploadFile) {
  const file = uploadFile.raw
  if (!file) return
  if (file.size === 0) {
    ElMessage.error('不能上傳空檔案')
    return
  }
  if (file.size > MAX_FILE_SIZE) {
    ElMessage.error(`檔案 ${file.name} 超過 500MB 限制 (${(file.size / 1024 / 1024).toFixed(1)}MB)`)
    return
  }

  const version = mediaVersion
  uploadingFiles.push({ name: file.name, percent: 0 })

  try {
    const token = getToken()
    const apiBase = buildApiUrl('')
    const authHeaders = token ? { Authorization: `Bearer ${token}` } : {}

    let key, public_url

    if (file.size >= MULTIPART_THRESHOLD) {
      // ── Large file: multipart upload with per-part presigned URLs ──
      const initResp = await fetch(`${apiBase}/upload/multipart/init`, {
        method: 'POST',
        headers: { 'Content-Type': 'application/json', ...authHeaders },
        body: JSON.stringify({
          filename: file.name,
          content_type: file.type || 'application/octet-stream',
          size: file.size,
        }),
      })
      const initData = await initResp.json()
      if (initData.code !== 200) throw new Error(initData.msg || 'Multipart init failed')

      const { upload_id, key: k, part_size, part_count, public_url: pu } = initData.data
      key = k
      public_url = pu

      // Split file into parts and get presigned URLs
      const partNumbers = Array.from({ length: part_count }, (_, i) => i + 1)
      const presignResp = await fetch(`${apiBase}/upload/multipart/presign`, {
        method: 'POST',
        headers: { 'Content-Type': 'application/json', ...authHeaders },
        body: JSON.stringify({ key, upload_id, part_numbers: partNumbers }),
      })
      const presignData = await presignResp.json()
      if (presignData.code !== 200) throw new Error(presignData.msg || 'Presign failed')
      const partUrls = presignData.data.urls

      // Upload each part with retry logic, progress tracking, and proxy fallback
      const completedParts = []
      let bytesUploaded = 0
      const MAX_RETRIES = 3

      // Helper: upload a single blob via XHR with progress
      function uploadPartXhr(url, blob, method, extraHeaders, onProgress) {
        return new Promise((resolve, reject) => {
          const xhr = new XMLHttpRequest()
          xhr.open(method, url, true)
          xhr.timeout = 300000
          for (const [k, v] of Object.entries(extraHeaders || {})) xhr.setRequestHeader(k, v)
          xhr.upload.onprogress = onProgress
          xhr.onload = () => {
            if (xhr.status >= 200 && xhr.status < 300) {
              // For PUT, ETag is in response header; for POST proxy, it's in JSON body
              const etagHeader = xhr.getResponseHeader('ETag')
              if (etagHeader) return resolve(etagHeader)
              try {
                const data = JSON.parse(xhr.responseText)
                if (data.code === 200 && data.data?.etag) return resolve(data.data.etag)
                reject(new Error(data.msg || `Upload failed: ${xhr.status}`))
              } catch { reject(new Error(`Upload failed: ${xhr.status}`)) }
            } else {
              reject(new Error(`Upload failed: ${xhr.status}`))
            }
          }
          xhr.onerror = () => reject(new Error('Network error'))
          xhr.send(blob)
        })
      }

      for (let i = 0; i < part_count; i++) {
        const partNum = i + 1
        const start = i * part_size
        const end = Math.min(start + part_size, file.size)
        const blob = file.slice(start, end)
        const partSize = end - start

        const onProgress = (e) => {
          if (e.lengthComputable) {
            const uf = uploadingFiles.find(f => f.name === file.name)
            if (uf) uf.percent = Math.round(((bytesUploaded + e.loaded) / file.size) * 100)
          }
        }

        let etag = null
        let lastError = null

        for (let attempt = 0; attempt < MAX_RETRIES; attempt++) {
          if (attempt > 0) {
            // Exponential backoff: 1s, 2s, 4s
            await new Promise(r => setTimeout(r, 1000 * Math.pow(2, attempt - 1)))
          }

          // Try direct upload to DO Spaces first
          try {
            etag = await uploadPartXhr(partUrls[partNum], blob, 'PUT', { 'Content-Type': 'application/octet-stream' }, onProgress)
            break
          } catch (directErr) {
            lastError = directErr
            console.warn(`Part ${partNum} attempt ${attempt + 1} direct failed:`, directErr.message)
          }

          // Fallback: upload part through backend proxy
          const formData = new FormData()
          formData.append('file', blob, `part-${partNum}`)
          formData.append('key', key)
          formData.append('upload_id', upload_id)
          formData.append('part_number', String(partNum))

          try {
            etag = await uploadPartXhr(`${apiBase}/upload/multipart/part-proxy`, formData, 'POST', token ? { Authorization: `Bearer ${token}` } : {}, onProgress)
            break
          } catch (proxyErr) {
            lastError = proxyErr
            console.warn(`Part ${partNum} attempt ${attempt + 1} proxy failed:`, proxyErr.message)
          }
        }

        if (!etag) {
          throw new Error(`Part ${partNum} failed after ${MAX_RETRIES} attempts: ${lastError?.message}`)
        }

        completedParts.push({ PartNumber: partNum, ETag: etag })
        bytesUploaded += partSize
      }

      // Complete multipart upload
      const completeResp = await fetch(`${apiBase}/upload/multipart/complete`, {
        method: 'POST',
        headers: { 'Content-Type': 'application/json', ...authHeaders },
        body: JSON.stringify({ key, upload_id, parts: completedParts, size: file.size }),
      })
      const completeData = await completeResp.json()
      if (completeData.code !== 200) throw new Error(completeData.msg || 'Complete failed')

    } else {
      // ── Small file: try direct upload, fall back to proxy ──
      const presignResp = await fetch(`${apiBase}/upload/direct`, {
        method: 'POST',
        headers: { 'Content-Type': 'application/json', ...authHeaders },
        body: JSON.stringify({
          filename: file.name,
          content_type: file.type || 'application/octet-stream',
        }),
      })
      const presignData = await presignResp.json()
      if (presignData.code !== 200) throw new Error(presignData.msg || 'Failed to get upload URL')
      const { upload_url, public_url: pu, key: k, content_type: signedContentType } = presignData.data
      key = k
      public_url = pu

      // Try direct upload
      let uploadSuccess = false
      try {
        await new Promise((resolve, reject) => {
          const xhr = new XMLHttpRequest()
          xhr.open('PUT', upload_url, true)
          if (signedContentType) xhr.setRequestHeader('Content-Type', signedContentType)
          xhr.upload.onprogress = (e) => {
            if (e.lengthComputable) {
              const uf = uploadingFiles.find(f => f.name === file.name)
              if (uf) uf.percent = Math.round((e.loaded / e.total) * 100)
            }
          }
          xhr.onload = () => (xhr.status >= 200 && xhr.status < 300) ? resolve() : reject(new Error(`Upload failed: ${xhr.status}`))
          xhr.onerror = () => reject(new Error('Direct upload failed'))
          xhr.timeout = 600000
          xhr.send(file)
        })
        uploadSuccess = true

        // Register the file in file_records so it appears in 素材庫
        fetch(`${apiBase}/upload/register`, {
          method: 'POST',
          headers: { 'Content-Type': 'application/json', ...authHeaders },
          body: JSON.stringify({ filename: file.name, key, public_url, size: file.size }),
        }).catch(() => {}) // fire-and-forget
      } catch (directErr) {
        console.warn('Direct upload failed, falling back to proxy:', directErr.message)
      }

      // Fallback: proxy upload
      if (!uploadSuccess) {
        const formData = new FormData()
        formData.append('file', file)
        await new Promise((resolve, reject) => {
          const xhr = new XMLHttpRequest()
          xhr.open('POST', `${apiBase}/upload/file`, true)
          xhr.upload.onprogress = (e) => {
            if (e.lengthComputable) {
              const uf = uploadingFiles.find(f => f.name === file.name)
              if (uf) uf.percent = Math.round((e.loaded / e.total) * 100)
            }
          }
          xhr.onload = () => {
            try {
              const data = JSON.parse(xhr.responseText)
              if (xhr.status >= 200 && xhr.status < 300 && data.code === 200) resolve(data)
              else reject(new Error(data.msg || `Upload failed: ${xhr.status}`))
            } catch { reject(new Error(`Upload failed: ${xhr.status}`)) }
          }
          xhr.onerror = () => reject(new Error('Network error during upload'))
          xhr.timeout = 600000
          if (token) xhr.setRequestHeader('Authorization', `Bearer ${token}`)
          xhr.send(formData)
        })
      }
    }

    // Add to media files list
    if (version !== mediaVersion) return
    mediaFiles.value.push({ path: key, name: file.name, size: file.size, publicUrl: public_url })

    const idx = uploadingFiles.findIndex(f => f.name === file.name)
    if (idx !== -1) uploadingFiles.splice(idx, 1)

    if (isVideo(file.name)) fetchVideoDuration(key)

  } catch (err) {
    if (version !== mediaVersion) return
    ElMessage.error(`上傳失敗: ${err.message}`)
    const idx = uploadingFiles.findIndex(f => f.name === file.name)
    if (idx !== -1) uploadingFiles.splice(idx, 1)
  }
}

function onUploadSuccess(response, file) {
  // Legacy handler — kept for backward compatibility
  let path = null
  if (typeof response?.data === 'string') {
    path = response.data
  } else if (typeof response === 'string') {
    path = response
  } else if (response?.data?.filepath) {
    path = response.data.filepath
  }
  if (!path) {
    ElMessage.error('檔案上傳成功但無法解析路徑')
    return
  }
  mediaFiles.value.push({ path, name: file.name, size: file.size })
  if (isVideo(path)) {
    fetchVideoDuration(path)
  }
}

function onUploadError() {
  ElMessage.error('檔案上傳失敗')
  uploadingFiles.length = 0
}

function onUploadProgress(event, file) {
  const existing = uploadingFiles.find(f => f.name === file.name)
  if (existing) {
    existing.percent = Math.round(event.percent)
  } else {
    uploadingFiles.push({ name: file.name, percent: Math.round(event.percent) || 0 })
  }
}

async function openMaterialLibrary() {
  const version = ++libraryVersion
  materialsList.value = []
  selectedMaterials.value = []
  materialLibraryVisible.value = true
  try {
    const response = await materialApi.getAllMaterials()
    if (version !== libraryVersion) return
    materialsList.value = response?.data || []
  } catch (err) {
    if (version !== libraryVersion) return
    materialsList.value = []
  }
}

function onMaterialSelectionChange(rows) {
  selectedMaterials.value = rows
}

function addMaterialsFromLibrary() {
  const existingPaths = new Set(mediaFiles.value.map(f => f.path))
  let skipped = 0
  for (const material of selectedMaterials.value) {
    const path = material.filepath || material.file_path || material.filename
    if (existingPaths.has(path)) {
      skipped++
      continue
    }
    mediaFiles.value.push({
      path,
      name: material.filename,
      size: materialSizeBytes(material),
    })
    // Fetch video duration for TikTok validation
    if (isVideo(material.filename)) fetchVideoDuration(path)
    existingPaths.add(path)
  }
  if (skipped > 0) {
    ElMessage.warning(`已跳過 ${skipped} 個重複檔案`)
  }
  selectedMaterials.value = []
  materialLibraryVisible.value = false
}

const targets = computed(() => new Map(selectedProfileIds.value.map(id => [id,
  new Map(accountsForProfile(id).filter(a => selectedAccountIds.value.includes(a.id) && !needsReconnect(a)).map(a => [a.id, a])),
])))
const inputError = computed(() => {
  if (!targets.value.size || targets.value.size !== selectedProfileIds.value.length
    || [...targets.value].some(([id, accounts]) => !findProfile(id) || !accounts.size || accountLoads[id] !== 'loaded')) {
    return '請為每個品牌勾選至少一個可用帳號，或取消選擇該品牌'
  }
  const ids = [...targets.value.values()].flatMap(accounts => [...accounts.keys()])
  if (new Set(ids).size !== ids.length || ids.length !== selectedAccountIds.value.length) return '請重新核對品牌與帳號'
  if (uploadingFiles.length) return '請等待素材上傳完成'
  if (!mediaFiles.value.length || mediaFiles.value.some(file => !file.path?.trim())) return '請先選擇有效素材'
  return timing.value.error || ''
})
const canGeneratePreviews = computed(() => !inputError.value)

// Check if any selected TikTok account has reached its post limit
const hasPostLimitReached = computed(() => {
  for (const profileId of selectedProfileIds.value) {
    const accounts = profileAccountCache[profileId] || []
    for (const account of accounts) {
      if (account.platform === 'tiktok' && selectedAccountIds.value.includes(account.id)) {
        const info = tiktokCreatorInfo[account.id]
        if (!info) continue
        const remaining = info?.remaining_post_count ?? info?.data?.remaining_post_count
        if (remaining !== undefined && remaining !== null && remaining <= 0) {
          return true
        }
      }
    }
  }
  return false
})

// Check if any selected TikTok account is approaching its post limit (<=2 remaining)
const hasPostLimitWarning = computed(() => {
  for (const profileId of selectedProfileIds.value) {
    const accounts = profileAccountCache[profileId] || []
    for (const account of accounts) {
      if (account.platform === 'tiktok' && selectedAccountIds.value.includes(account.id)) {
        const info = tiktokCreatorInfo[account.id]
        if (!info) continue
        const remaining = info?.remaining_post_count ?? info?.data?.remaining_post_count
        if (remaining !== undefined && remaining !== null && remaining > 0 && remaining <= 2) {
          return true
        }
      }
    }
  }
  return false
})

// Check if any TikTok account has disclosure enabled but no option selected
const hasDisclosureIncomplete = computed(() => {
  for (const profileId of selectedProfileIds.value) {
    const accounts = profileAccountCache[profileId] || []
    for (const account of accounts) {
      if (account.platform === 'tiktok' && selectedAccountIds.value.includes(account.id)) {
        const settings = tiktokPostSettings[account.id]
        if (settings?.contentDisclosureEnabled && !settings.yourBrand && !settings.brandedContent) {
          return true
        }
      }
    }
  }
  return false
})

// Check if all TikTok accounts have valid settings (privacy selected, disclosure valid)
const tiktokSettingsAllValid = computed(() => {
  for (const profileId of selectedProfileIds.value) {
    const accounts = profileAccountCache[profileId] || []
    for (const account of accounts) {
      if (account.platform === 'tiktok' && selectedAccountIds.value.includes(account.id)) {
        const valid = tiktokSettingsValidity[account.id]
        const settings = tiktokPostSettings[account.id]
        if (valid !== true || !settings?.consentChecked || !settings.title?.trim() || !settings.privacyLevel) return false
      }
    }
  }
  return true
})

const canSubmit = computed(
  () => !submitting.value && !generating.value && !regeneratingKey.value && canGeneratePreviews.value
    && matchesPreview(previews.value, targets.value) && tiktokSettingsAllValid.value
    && !hasPostLimitReached.value && !hasDisclosureIncomplete.value && !videoDurationWarnings.value.length
)

// Dynamic tooltip message explaining why the publish button is disabled
const disabledReason = computed(() => {
  if (hasPostLimitReached.value) return '此 TikTok 帳號已達發佈上限，請稍後再試'
  if (hasDisclosureIncomplete.value) return '您需要說明您的內容是推廣自己、第三方，或兩者皆是。'
  if (inputError.value) return inputError.value
  if (previews.value.length === 0) return '請先生成各帳號草稿'
  if (!tiktokSettingsAllValid.value) return '請完成各 TikTok 帳號的標題、隱私、揭露及同意設定'
  return '請檢查所有必填欄位'
})

function clearReview() {
  revision++
  approval.value = null
  reviewedTiktok.clear()
  tiktokReviewVisible.value = false
  tiktokReviewAccountId.value = null
  invalidateTiktokReviewState()
}

watch(schedule, () => { clock.value = Date.now() }, { flush: 'sync' })

function invalidatePreview() {
  previewVersion++
  generating.value = false
  regeneratingKey.value = null
  previewError.value = ''
  previews.value = []
  // The previews watcher clears all reviews synchronously.
}

// Synchronous invalidation catches edits even if reverted in the same tick.
watch([selectedProfileIds, selectedAccountIds, mediaFiles, brief, options, schedule, () => uploadingFiles.length],
  invalidatePreview, { deep: true, flush: 'sync' })
watch(previews, clearReview, { deep: true, flush: 'sync' })
watch(tiktokPostSettings, () => {
  revision++
  approval.value = null
}, { deep: true, flush: 'sync' })
watch(selectedAccountIds, () => {
  selectionVersion++
  for (const id of creatorRequests.keys()) if (!selectedAccountIds.value.includes(id)) creatorRequests.delete(id)
  for (const id of Object.keys(tiktokCreatorInfo)) if (!selectedAccountIds.value.includes(Number(id))) delete tiktokCreatorInfo[id]
  fetchTiktokCreatorInfo()
}, { deep: true, flush: 'sync' })

function buildOptionsPayload() {
  const screenshots = options.screenshots
  const raw = (screenshots.timestampsRaw || '').trim()
  let timestamps = null
  if (raw) {
    timestamps = raw.split(',').map((s) => s.trim()).filter(Boolean)
  }
  return {
    watermark: options.watermark,
    intro: options.intro,
    outro: options.outro,
    linkInFirstComment: options.linkInFirstComment,
    tiktokDirectPost: options.tiktokDirectPost,
    screenshots: {
      enabled: screenshots.enabled,
      count: screenshots.count,
      timestamps,
    },
  }
}

function previewInputs() {
  return {
    profileIds: [...selectedProfileIds.value],
    selectedAccountIds: [...selectedAccountIds.value],
    mediaFilePaths: mediaFiles.value.map(file => file.path),
    brief: brief.value,
    options: buildOptionsPayload(),
  }
}

async function generatePreviews() {
  clock.value = Date.now()
  if (!canGeneratePreviews.value || submitting.value || trackingDisposed) return
  invalidatePreview()
  const version = previewVersion
  generating.value = true
  try {
    const response = await publishCenterApi.preview(previewInputs())
    if (version !== previewVersion) return
    const profiles = response?.data?.profiles
    if (!matchesPreview(profiles, targets.value)) {
      const dropped = Array.isArray(profiles) && profiles.flatMap(p => p?.droppedAccounts || []).filter(Boolean)
      previewError.value = dropped?.length
        ? `素材分級不適用於 ${dropped.map(a => `${a.platform} #${a.accountId}`).join('、')}，請調整目標或素材後重新生成。`
        : '草稿與選取的品牌或帳號不一致，請重選並重新生成。'
      return
    }
    previews.value = profiles
    // Initialize Reddit subreddits from account config defaults
    for (const profile of previews.value) {
      for (const account of profile.accounts) {
        if (account.platform === 'reddit' && !account.draft?.subreddits) {
          if (!account.draft) account.draft = {}
          account.draft.subreddits = [...(account.configSubreddits || [])]
        } else if (account.platform === 'telegram' && !account.draft?.chatIds) {
          if (!account.draft) account.draft = {}
          account.draft.chatIds = [...(account.configChatIds || [])]
        }
      }
    }
    expandedProfiles.value = previews.value.map((p) => p.profileId)
  } catch {
    if (version === previewVersion) previewError.value = '草稿載入失敗，請重新生成。'
  } finally {
    if (version === previewVersion) generating.value = false
  }
}

function draftKey(profileId, accountId) {
  return `${profileId}:${accountId}`
}

async function regenerateAccount(profile, account) {
  if (regeneratingKey.value || submitting.value || !previews.value.includes(profile) || !profile.accounts.includes(account)) return
  clearReview()
  const version = previewVersion
  const originalRevision = revision
  const key = draftKey(profile.profileId, account.accountId)
  regeneratingKey.value = key
  try {
    const response = await publishCenterApi.regenerate({
      profileId: profile.profileId,
      accountId: account.accountId,
      brief: brief.value,
      options: buildOptionsPayload(),
    })
    if (version !== previewVersion || originalRevision !== revision) return
    const draft = response?.data?.draft
    if (draft && typeof draft === 'object' && !Array.isArray(draft)) {
      // Preserve user-edited fields when merging AI draft
      const preserved = {}
      if (account.draft?.title) preserved.title = account.draft.title
      if (account.draft?.firstComment) preserved.firstComment = account.draft.firstComment
      if (account.draft?.subreddits) preserved.subreddits = account.draft.subreddits
      if (account.draft?.chatIds) preserved.chatIds = account.draft.chatIds
      account.draft = { ...draft, ...preserved }
    }
  } catch {
    if (version === previewVersion) previewError.value = '重新生成失敗，已保留原有草稿。'
  } finally {
    if (version === previewVersion) regeneratingKey.value = null
  }
}

function buildAccountDraftsPayload() {
  const out = {}
  for (const profile of previews.value) {
    for (const account of profile.accounts) {
      out[account.accountId] = account.draft
    }
  }
  return out
}

function buildTiktokPostSettingsPayload() {
  const out = {}
  for (const profileId of selectedProfileIds.value) {
    const accounts = profileAccountCache[profileId] || []
    for (const account of accounts) {
      if (account.platform === 'tiktok' && selectedAccountIds.value.includes(account.id)) {
        const settings = tiktokPostSettings[account.id]
        if (settings) {
          out[account.id] = {
            title: settings.title || '',
            privacyLevel: settings.privacyLevel,
            disableComment: !settings.allowComment,
            disableDuet: !settings.allowDuet,
            disableStitch: !settings.allowStitch,
            contentDisclosure: settings.contentDisclosureEnabled ? {
              enabled: true,
              yourBrand: settings.yourBrand,
              brandedContent: settings.brandedContent,
            } : null,
          }
        }
      }
    }
  }
  return out
}

function tiktokSummary(settings) {
  const disclosure = settings.contentDisclosure
  const promotion = [disclosure?.yourBrand && '自有品牌', disclosure?.brandedContent && '付費合作'].filter(Boolean)
  const interactions = [!settings.disableComment && '留言', !settings.disableDuet && '合拍', !settings.disableStitch && '拼貼'].filter(Boolean)
  return `${settings.title} · ${settings.privacyLevel} · 允許互動：${interactions.join('、') || '無'} · 推廣：${promotion.join('、') || '無'}`
}

async function submit() {
  clock.value = Date.now()
  if (!canSubmit.value || approval.value || tiktokReviewVisible.value || trackingDisposed) return
  reviewedTiktok.clear()
  const next = getNextUnreviewedTiktokAccount()
  if (options.tiktokDirectPost && next !== null) return openTiktokReview(next)
  showRecap()
}

function currentPayload() {
  return {
    ...previewInputs(),
    schedule: publishSchedule(schedule).payload,
    accountDrafts: buildAccountDraftsPayload(),
    tiktokPostSettings: buildTiktokPostSettingsPayload(),
  }
}

function showRecap() {
  clock.value = Date.now()
  if (!canSubmit.value || trackingDisposed) return
  const payload = currentPayload()
  const opts = payload.options
  const processing = [opts.watermark && '浮水印（TikTok 除外）', opts.intro && '片頭', opts.outro && '片尾',
    opts.linkInFirstComment && '連結放第一則留言',
    opts.screenshots.enabled && `截圖 ${opts.screenshots.count} 張（${opts.screenshots.timestamps?.join('、') || '隨機'}）`,
    hasTiktokSelected.value && (opts.tiktokDirectPost ? 'TikTok 直接發佈' : 'TikTok 草稿'),
  ].filter(Boolean).join('、') || '無'
  approval.value = JSON.parse(JSON.stringify({ revision, payload, processing, time: timing.value.label,
    media: mediaFiles.value.map(file => {
      const key = file.path.split(/[?#]/)[0].split(/[\\/]/).pop()
      return file.name && file.name !== key ? `${file.name}（${key}）` : key
    }), profiles: previews.value }))
}

async function submitAfterTiktokReview() {
  clock.value = Date.now()
  const snapshot = approval.value
  if (!snapshot || trackingDisposed || !canSubmit.value || snapshot.revision !== revision
    || (options.tiktokDirectPost && getNextUnreviewedTiktokAccount() !== null)
    || JSON.stringify(snapshot.payload) !== JSON.stringify(currentPayload())) return
  approval.value = null
  stopTracking()
  submitting.value = true
  submitResult.value = null
  try {
    const data = await submitPublication(snapshot.payload, () => {
      if (trackingDisposed || snapshot.revision !== revision || publishSchedule(schedule).error) {
        throw new Error('內容或時間已變更，請重新核對。')
      }
    })
    submitResult.value = data
    trackSubmission()
  } catch (err) {
    submitResult.value = {
      status: err?.uncertain ? 'uncertain' : 'rejected',
      error: err?.message || '送出失敗',
      submissionId: err?.submissionId,
      jobs: [], campaignIds: [],
    }
  } finally {
    submitting.value = false
  }
}

function showSaveTemplateDialog() {
  saveTemplateForm.name = ''
  saveTemplateForm.description = ''
  saveTemplateDialogVisible.value = true
}

async function saveTemplate() {
  if (!saveTemplateForm.name.trim()) {
    ElMessage.warning('請輸入名稱')
    return
  }
  saving.value = true
  try {
    await templatesStore.create({
      name: saveTemplateForm.name,
      description: saveTemplateForm.description,
      includedSettings: saveTemplateForm.includedSettings,
      config: {
        profileIds: selectedProfileIds.value,
        accountIds: selectedAccountIds.value,
        watermark: options.watermark,
        intro: options.intro,
        outro: options.outro,
        linkInFirstComment: options.linkInFirstComment,
        screenshots: { ...options.screenshots },
        schedule: { ...schedule },
      },
    })
    saveTemplateDialogVisible.value = false
    ElMessage.success('已儲存範本')
  } finally {
    saving.value = false
  }
}

async function onTemplateSelected(templateId) {
  selectionVersion++
  if (!templateId) {
    loadedTemplateName.value = ''
    return
  }
  const template = templatesStore.templates.find((t) => t.id === templateId)
  if (!template) return
  const include = new Set(template.includedSettings || [])
  const config = template.config || {}
  if (include.has('profileIds') && Array.isArray(config.profileIds)) {
    selectedProfileIds.value = [...new Set(config.profileIds.filter(id => findProfile(id)))]
  }
  if (include.has('accountIds') && Array.isArray(config.accountIds)) {
    selectedAccountIds.value = []
  }
  if (include.has('watermark')) options.watermark = !!config.watermark
  if (include.has('intro')) options.intro = !!config.intro
  if (include.has('outro')) options.outro = !!config.outro
  if (include.has('linkInFirstComment')) options.linkInFirstComment = !!config.linkInFirstComment
  if (include.has('screenshots') && config.screenshots) {
    Object.assign(options.screenshots, config.screenshots)
  }
  if (include.has('schedule') && config.schedule) {
    Object.assign(schedule, config.schedule)
  }
  loadedTemplateName.value = template.name
  if (include.has('accountIds') && Array.isArray(config.accountIds)) {
    const version = selectionVersion
    await Promise.all(accountRequests.values())
    if (version === selectionVersion && !trackingDisposed) selectedAccountIds.value = eligibleIds(config.accountIds)
  }
}

function resetForm() {
  if (submitting.value) return
  stopTracking()
  mediaVersion++
  libraryVersion++
  uploadingFiles.length = 0
  materialLibraryVisible.value = false
  selectedMaterials.value = []
  materialsList.value = []
  mediaFiles.value = []
  selectedProfileIds.value = []
  selectedAccountIds.value = []
  options.watermark = true
  options.intro = true
  options.outro = true
  options.linkInFirstComment = false
  options.tiktokDirectPost = true
  options.screenshots.enabled = false
  options.screenshots.count = 3
  options.screenshots.timestampsRaw = ''
  brief.value = ''
  previews.value = []
  expandedProfiles.value = []
  schedule.mode = 'now'
  schedule.startAt = null
  submitResult.value = null
  selectedTemplateId.value = null
  loadedTemplateName.value = ''
  // Clear TikTok state
  Object.keys(tiktokCreatorInfo).forEach(k => delete tiktokCreatorInfo[k])
  Object.keys(tiktokPostSettings).forEach(k => delete tiktokPostSettings[k])
  Object.keys(tiktokSettingsValidity).forEach(k => delete tiktokSettingsValidity[k])
}
</script>

<style scoped>
.publish-center {
  padding: 16px;
  max-width: 1100px;
  margin: 0 auto;
  display: flex;
  flex-direction: column;
  gap: 14px;
}
.pc-recap {
  overflow-wrap: anywhere;
  white-space: pre-wrap;
  max-height: 55vh;
  overflow-y: auto;
}
.pc-card {
  border-radius: 8px;
}
.pc-card--header :deep(.el-card__body),
.pc-card--footer :deep(.el-card__body) {
  padding: 14px 18px;
}
.pc-header-row {
  display: flex;
  justify-content: space-between;
  align-items: center;
  gap: 12px;
}
.pc-header-left {
  display: flex;
  align-items: center;
  gap: 10px;
}
.pc-section-header {
  display: flex;
  align-items: baseline;
  gap: 10px;
}
.pc-section-header h3 {
  margin: 0;
  font-size: 16px;
}
.pc-subtle {
  color: var(--text-3, #888);
  font-size: 12px;
}
.pc-help {
  color: var(--text-3, #b0b0b0);
  font-size: 12px;
  margin-top: 4px;
}
.pc-mb-8 {
  margin-bottom: 8px;
}
.pc-mt-4 {
  margin-top: 4px;
}
.pc-mt-8 {
  margin-top: 8px;
}
.pc-ml-8 {
  margin-left: 8px;
}
.pc-media-list {
  margin-top: 12px;
  display: flex;
  flex-direction: column;
  gap: 6px;
}
.pc-media-item {
  display: flex;
  align-items: center;
  gap: 10px;
  padding: 6px 10px;
  background: var(--raised, #f7f7f7);
  border-radius: 6px;
}
.pc-media-preview {
  flex-shrink: 0;
}
.pc-media-thumb {
  width: 80px;
  height: 45px;
  object-fit: cover;
  border-radius: 4px;
  background: #000;
}
.pc-media-info {
  display: flex;
  align-items: center;
  gap: 8px;
  flex: 1;
  min-width: 0;
}
.pc-media-name {
  flex: 1;
  overflow: hidden;
  text-overflow: ellipsis;
  white-space: nowrap;
}
.pc-media-duration {
  color: var(--text-2, #606266);
  font-size: 12px;
  font-variant-numeric: tabular-nums;
  flex-shrink: 0;
}
.pc-duration-hint {
  margin-top: 6px;
  font-size: 12px;
  color: var(--text-3, #909399);
}
.pc-upload-progress-list {
  margin-top: 10px;
  display: flex;
  flex-direction: column;
  gap: 6px;
}
.pc-upload-progress-item {
  display: flex;
  align-items: center;
  gap: 10px;
}
.pc-upload-filename {
  font-size: 13px;
  color: var(--text-2, #606266);
  min-width: 120px;
  overflow: hidden;
  text-overflow: ellipsis;
  white-space: nowrap;
}
.pc-profile-accounts {
  margin-top: 12px;
  padding: 8px 10px;
  background: var(--raised, #fafafa);
  border-radius: 6px;
}
.pc-profile-title {
  font-weight: 500;
  margin-bottom: 4px;
}
.pc-account-option {
  display: inline-flex;
  align-items: center;
  gap: 6px;
}
.pc-account-avatar {
  width: 24px;
  height: 24px;
  border-radius: 50%;
  object-fit: cover;
  flex-shrink: 0;
}
.pc-options-grid {
  display: grid;
  grid-template-columns: repeat(2, 1fr);
  gap: 6px 14px;
}
.pc-screenshots {
  display: flex;
  flex-direction: column;
  gap: 6px;
}
.pc-screenshots-row {
  display: flex;
  align-items: center;
  gap: 8px;
  flex-wrap: wrap;
}
.pc-actions {
  margin-top: 10px;
  display: flex;
  align-items: center;
  gap: 10px;
}
.pc-account-draft {
  border-top: 1px solid var(--line, #f0f0f0);
  padding: 10px 0;
}
.pc-account-head {
  display: flex;
  align-items: center;
  gap: 10px;
  margin-bottom: 6px;
  flex-wrap: wrap;
}
.pc-account-name {
  font-weight: 500;
}
.pc-first-comment {
  margin-top: 6px;
  display: flex;
  align-items: center;
  gap: 8px;
}
.pc-tiktok-title-hint {
  margin-bottom: 4px;
}
.pc-draft-field {
  margin-bottom: 8px;
}
.pc-draft-field .el-text {
  display: block;
  margin-bottom: 2px;
}
.pc-footer-row {
  display: flex;
  gap: 10px;
}
.pc-submit-result {
  margin-top: 12px;
}
.pc-jobs-list {
  margin-top: 8px;
}
.pc-link {
  color: var(--el-color-primary);
  text-decoration: none;
}
</style>
