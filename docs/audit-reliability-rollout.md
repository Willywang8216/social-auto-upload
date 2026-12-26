# SAU 稽核修復：交付與上線檢查

適用於從 `ca3fbf137dfe` 建立的 `fix/audit-reliability-20261226`。此文件說明本機候選版本，不是正式部署收據。Social Inbox 的配套版本為 0.1.1；外掛與主程式分開交付。

## 變更對照

|編號|實作位置|驗收重點|
|---|---|---|
|R1|`myUtils/social/{approval,store}.py`、`sau_app/blueprints/social.py`|同一草稿只有一個發送權，核准、收件人、品牌、帳號、種類及正文一致；同日並行請求占用額度。遠端呼叫不持有寫鎖，成功回執與訊息、紀錄一起提交。|
|R2–R3|PI-Desktop Social Inbox 0.1.1|跨品牌或對話時忽略過期回應。每次新意圖使用新 key；保存後改字要重新確認。非 JSON、過大、截斷、429、部分讀取失敗不能顯示成功。|
|R4–R5|`myUtils/submissions.py`、`sau_backend.py`、`sau_frontend/src/views/PublishCenter.vue`|拒絕空選擇及失效排程，已知重連旗標不可新送。預覽、目的地與已確認的送出快照綁定。選擇器為 UTC+8，送出明確 UTC 時間；新提交預設最多 90 天，後端 `SAU_PUBLISH_HORIZON_DAYS` 為準。已存在的提交先重播原收據，不重建。|
|R6|`myUtils/jobs.py`、`myUtils/worker.py`|取消、失敗、草稿或未準備的活動不做新發送；原生與備援路徑都在準備後重驗。受限目的地不准用 SFW 標籤覆寫衝突媒體。待回執不套用新提交的額度或分級規則。|
|R7|`myUtils/jobs.py`、`myUtils/supply.py`|一般取消補分類及原因，保留已存在的診斷及 checkpoint。歷史矛盾、空 job 和原因缺口只讀展示，不能當作可重送名單。|
|R8|`myUtils/pipeline_monitor.py`|按進件實際等待時間與倒數期限辨識品牌積壓；空匣為資訊，隔離和心跳過期分流。磁碟門檻參數傳到實際檢查。`--status` 不執行憑證更新或通知，但仍可能執行讀取型探測。|
|N1、N3|`scripts/offsite_backup.py`、`scripts/ops_watchdog.py` 及相關 shell 入口|詳見[異地還原與發版手冊](ops-reliability.md)。未配置前不得把備份、演練或通知視為可用。不啟用舊的明文上傳或自我移除排程。|
|N2|`myUtils/{publish_admission,publish_health,supply,inbox_archive,media_restore}.py`、`SystemHealthCard.vue`|顯示 24h／168h 重疊窗口、未核實、缺媒體、重連、暫停及待回執。指紋與驗證時間隨入列／分段寫入；證據超過 15 分鐘或已提前失效算待核實，列表不發網路請求重新驗檔。歸檔在搬移前記來源、目的地、大小、SHA-256，搬移後再核對檔案和說明。|
|O1–O3|`myUtils/jobs.py`、`myUtils/stage_timing.py`、`tests/test_target_write_budget.py`|在既有精確引用條件前提供主鍵定位；不更改凍結核心或新增索引。收斂帳號刪除、平移及準備復原的寫入；限制新增旁路 SQL。可選階段計時只記類別、結果及耗時。|

## 上線前

1. 確認未混入無關檔案，從乾淨的隔離 checkout 驗證變更。不要把環境、資料庫、素材、測試收據或舊私密資料提交至公開倉庫。此批不要求新 DB migration。Linux 仍須用候選 SHA 進行完整 frontend、Python 3.12/3.13 與映像 gate；本機定向測試不可替代。
2. 檢查異地目的地、`age` 公鑰與獨立私鑰保管、設定託管、還原映像和警報接收者。舊分享上傳腳本曾內嵌憑證；應由擁有人撤換，刪除新版本字串不能清掉舊歷史。先做影子檢查，確認保留空間可讀。保留既有收件、gate 和部署排程，不要退役 `watcher --once`。
3. 先暫停人工使用 Social 送出，確認沒有未決草稿。使用正常發版程序，驗證部署標記、web/worker revision、健康端點、worker 心跳，以及 `supply` 回傳。**後端先上、再載入外掛 0.1.1**。舊版 HTTP 送出未提供四個 `expected_*` 欄位會被拒絕；不可針對舊客戶端移除檢查。只使用核准的測試對象試發。
4. 以供應商紀錄核對任何 `sending`、`unknown` 或傳輸後失聯狀態。這些狀態不依時間自動接管。不要直接修改 DB 或重建同一段文字繞過限制；保留 attempt、平台回執及人工處理紀錄。確定未送達前，不重送。人工重連或排除帳號後，逐品牌核對可發量。隔離項先查來源；空匣沒有發文需求時不需重啟。
5. 先在隔離資料上確認歸檔目的地可回傳 SHA-256 和穩定識別；只有大小或 MD5 時保留原項並報錯。確認修復目錄支援硬連結；未核對前保留 `.prior` 和 journal。每日備份僅含一份媒體樣本，另行保護全部媒體原件。正式異地下載、解密、還原與時間量測都要獨立留證。

## 本機驗證結果

Windows、Python 3.12.10、隔離 SQLite 與模擬平台。以下只計六組不重疊的完整通過結果，不把除錯時的單項重跑、其他重疊套件或子案例加入合計。

|範圍|通過數|
|---|---:|
|媒體、歸檔、復原與計時|163|
|供料監控、可發性及 Social API|140|
|Worker、回執、租約、發文邊界與寫入規則|128|
|發布中心、入列、原始及備援驗證|132|
|排程平移、時區、準備條件與依賴|42|
|維運、備份演練、部署與驗證腳本|47|
|Python 定向測試合計|652|

Vue Vitest 20 檔 231 項、發布就緒 Node 13 項、Social 外掛 Node 14 項通過。Vite production build 成功。`scripts/release_checks.py static` 掃描 651 個 Python 檔案，0 錯誤。Docker 指定的 uv 0.12.7 能從鎖檔匯出依賴，不代表 Docker 映像已建置。0.1.1 安裝包內 5 檔與來源逐一相符。

上述不是完整 Linux gate。`tests/test_vps_operations.py` 使用 Linux `fcntl`，Windows 無法執行。未執行正式 OAuth、真實外送、異地傳輸、還原或排程安裝。舊版與新版外掛不能交替送出；先依上方順序部署後端。

## 驗證及回退

- 建議先用 `SAU_STAGE_TIMING_SAMPLE_RATE=0.01` 小量取樣，依 `lock_wait`、`download`、`encode`、`prep`、`provider`、`poll` 各自統計 P50/P95。時間可能重疊，不能相加。取消環境變數或設為 0 即停。未加快外部 API，也沒有調高 worker 併發。
- 合成 SQLite 查詢（6,613 targets、6,507 posts、1,342 campaigns，每八個活動一個 preparing；排序及預熱條件相同，先暖機再測 12 次）：0、153、1,000 筆待發時，主鍵提示前後結果及順序相同。153 筆 P95 約 18.30 → 0.95 ms；1,000 筆約 118.39 → 5.12 ms。只隔離比較 WHERE 條件，非全流程吞吐或正式站保證。
- 監控要區分 `overallSuccessRate`（歷史成功／成功與失敗）與 `deliveryRate`（有確認的送達／所有成功、失敗、取消）。24h 是 168h 的子集。零排程不代表故障，待核實不代表必然缺檔。歷史彙總可能因既有整理而異，不能直接用來重新發布。
- 退回時先保留待對帳紀錄與最後良好備份，Social 保持唯讀，透過現有 gate 和排空程序回退應用映像；不得自動回滾 DB、重播已送出內容、刪除回執或重啟舊明文備份。若僅新監控設定出錯，先改用影子模式，不關閉既有監控。
