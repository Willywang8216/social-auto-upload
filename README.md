# SAU — social-auto-upload（本機部署版）

**這份 README 是給 AI agent 與維運者的操作手冊。** 上游開源專案的功能介紹留在文末
[§12](#12-繼承自上游原始專案參考)。兩者衝突時，以本文為準。

---

## 0. 這台機器是什麼

| 項目 | 值 |
|---|---|
| 角色 | **單一操作者的生產系統**，不是多人 SaaS |
| 主機 | `emailserver`（Oracle，`129.150.36.167`，SSH port `242`，user `will`） |
| Repo | `/home/will/social-auto-upload`（`origin` = `Willywang8216/social-auto-upload`） |
| 品牌 | **NW**（`en`）、**SW**（`en`）、**Teaching**（`zh-Hant`）、**Money Systems Lab**（`en`） |
| 對外 | `https://socialupload.iamwillywang.com`；容器內 `127.0.0.1:5409` |
| 資料庫 | **SQLite** `db/database.db`（bind mount 到 `/app/db`），Alembic head `0032_retire_reddit_traces` |
| 執行容器 | `social-auto-upload`（web, gunicorn）、`social-auto-upload-worker`（publisher）、`sau-ops-watcher`（inbox） |
| 內容來源 | **手動**：`GDrive-willywang8216:SAU-Inbox`（rclone）→ watcher → campaign → publish |

**核心心智模型：** 這不是「按一下發文」的工具，是一條 **queue-based 的發布管線**：
`campaign → publish_job → publish_job_target → claim/lease → 前置檢查 → provider → receipt`。
管線唯一的真實來源是 SQLite 裡的 queue；`campaign_posts` 與 `campaigns` 只是它的投影。

---

## 1. 先讀這 10 條（agent 最常踩的坑）

1. **工作目錄必須乾淨。** `git status --porcelain --untracked-files=all` 只要有一個未追蹤檔案，
   release gate 和部署就**全部停止**，而且過去是靜默停止的。要忽略東西請寫
   `.git/info/exclude`，**不要**改 `.gitignore`（那是 tracked 檔，改了就是 dirty）。
2. **不要手動 `docker compose up`、不要手動 build/deploy。** 推 `main`，讓 gate 與 `ci-watch` 做。
3. **任何會改資料庫內容的操作，先做快照**：`sqlite3 db/database.db ".backup backups/<dir>/x.db"`。
4. **不要把 `pending` 當成「有東西可以發」。** 排程存在不代表媒體存在。2026-12-23 有 153 個
   pending，**0 個**的媒體檔還在。
5. **`sau_core/` 已凍結**（`docs/architecture/decision-20261222-strangler-freeze.md`）。
   新行為請寫進既有擁有者模組，不要往 `sau_core` 加東西。
6. **不要 VACUUM。** 每日 VACUUM 已退役；freelist 長期是 0.0%，跑它只是浪費鎖。
7. **SQLite 是 `journal_mode=delete`。** 查詢請用 `sqlite3 -readonly` 或 `?mode=ro`，
   不要留長交易，否則會鎖住生產寫入（會看到 `database is locked`）。
8. **不要刪 `uploader/` 底下任何套件。** 即使某平台「零帳號」，`myUtils/worker.py` 與
   `sau_cli.py` 仍會 import 它們。零帳號 ≠ 死程式碼。
9. **每個 terminal 狀態都要有理由。** 寫入 `last_error` **和** `error_category`。
   `cancelled` 卻沒有 `error_category` 是最糟的狀態（歷史上 2,462 筆）。
10. **告警去重是「每個失敗組合 12 小時一次」**（`repeat_hours` 在 `/etc/vps-critical.json`）。
    不要為了一次性事件去改 recipient 或關掉 monitor。

---

## 2. Repo 地圖

| 路徑 | 角色 | 可以改嗎 |
|---|---|---|
| `myUtils/` | 活的 legacy 領域層（~53k 行）：`worker.py`、`jobs.py`、`prepared_publishers.py`、`queue_doctor.py`、`media_restore.py` … | ✅ 這是主戰場 |
| `sau_app/` | Flask app factory、`extensions.py`（auth/tenancy/限流都在這裡掛）、`blueprints/`（`accounts`、`campaigns`、`media`、`profiles`、`legal`、`static_assets`） | ✅ **新路由住這裡** |
| `sau_backend.py` | 7,364 行 / 143 路由的 monolith | ⚠️ **只能往外搬，不要加新路由**（`tests/test_monolith_budget.py` 會擋） |
| `sau_core/` | 738 行「目標架構」：`contract.py`（claim 規則）、`states.py`、`failure.py`、`timeframe.py`、`routing.py` | 🧊 **凍結**，只讀 |
| `sau_cli.py` | CLI（`sau` 指令）：登入、上傳、`profile create/list/show/delete` | ✅ |
| `uploader/` | 各平台自動化（Playwright / API wrapper） | ✅ 但刪除前先查 import |
| `scripts/` | 62 支維運腳本：`gate-new-revision.sh`、`release_checks.py`、`compact_queue.py`、`purge_*`、`reprep_campaigns.py` … | ✅ 小心，多數是一次性修復工具 |
| `ops/` | **不在 git**：`inbox/`（= Drive 收件匣）、`container-jobs/`、`evidence/`、`verification/` | 🚫 不要 commit |
| `docs/` | 32 份文件，見 [§11](#11-文件索引) | ✅ |
| `tests/` | 256 個測試檔 | ✅ |
| `db/` | `database.db` + Alembic | ⚠️ 只能透過 migration 改 schema |
| `generated/`、`videoFile/` | 媒體（bind mount，**不會因重新部署消失**） | 🚫 不要手動刪 |
| `logs/` | `worker.log`、`ci-watch.log`、`gate-new-revision.log`、`releases/gates/<sha>/`、`queue-doctor/` | 讀 |

---

## 3. Queue 契約（唯一真實來源：`sau_core/contract.py`）

**Target 狀態：** `pending` `retrying` `running` `awaiting_delivery` `succeeded`
`failed` `cancelled` `blocked` `needs_review`
**Job 狀態：** `pending` `running` `awaiting_delivery` `succeeded` `failed` `cancelled`
`blocked` `needs_review`

### Claim 規則（哪些 target 現在可以被 worker 撿走）

1. Target 必須是 `pending` / `retrying` / `awaiting_delivery`。
2. 到期：`next_attempt_at` 為空或已過。
3. **父 job 必須是活的**：`pending` / `running` / `awaiting_delivery`。
   → **這條最會咬人**：job 掛在 `blocked` 時，它的 target 永遠撿不到，卻還算在 `pending` 裡。
4. 排程只 gate「送出」；`awaiting_delivery` 的 receipt poll 不受排程限制。
5. campaign 在 `preparing` / `draft` / `needs_review` 時不可 dispatch。

### 三個不可違反的不變式

- **`succeeded` 的 target 不可重寫**；`published` 的貼文不可撤銷。
- **有 provider receipt 就不可重發。** 結果不確定時是 `awaiting_delivery` 或 `needs_review`，
  永遠不是「重試」。這是為什麼一次五天的憑證中斷沒有產生任何重複貼文。
- **失敗分類決定可重試性**，不是心情。`identity` / `missing` / `integrity` 是 terminal。

### 誰可以寫 target 狀態

有 20 個模組、31 條 `UPDATE publish_job_targets`。**新程式碼請走 `myUtils/jobs.py`**，
不要自己寫 SQL（這是歷史 drifts 的主要來源）。

### 對帳器

`myUtils/queue_doctor.py` 是唯一被授權「修投影」的地方，含三類修復 + 一類偵測
（活 target 掛在非活父 job → 重開）。它是**冪等**的，第二次跑必須是 no-op。

```bash
# 只報告（安全）
docker exec social-auto-upload python -m myUtils.queue_doctor --db /app/db/database.db
# 套用（會寫 journal 到 /app/logs/queue-doctor/）
docker exec social-auto-upload python -m myUtils.queue_doctor --db /app/db/database.db --apply
```

**健康的定義：`planned targets=0 jobs=0 posts=0 campaigns=0`。**

---

## 4. 怎麼上線一個改動（最重要的一節）

### 4.1 動工前

```bash
cd ~/social-auto-upload
git status --porcelain --untracked-files=all   # 必須是空的
git pull --ff-only origin main
```

如果出現未追蹤檔案，先處理掉（移到 `backups/` 或加進 `.git/info/exclude`），
**不要**留著開始改程式。

### 4.2 本地驗證（在容器裡跑，不要在 host 用 production `.env`）

production image **沒有 pytest**；要跑測試得用 gate 的驗證映像，或在 container 裡做
功能驗證：

```bash
# 只讀語法 / import 檢查
docker run --rm --user 1000:1000 -e PYTHONDONTWRITEBYTECODE=1 \
  -v /home/will/social-auto-upload:/app:ro \
  ghcr.io/willywang8216/social-auto-upload:commit-7cdf528 \
  python -m py_compile myUtils/xxx.py
```

功能驗證建議直接呼叫函式（唯讀），例如對 queue / 監控類改動：

```bash
docker run --rm -e PYTHONDONTWRITEBYTECODE=1 \
  -v /home/will/social-auto-upload:/app:ro -v /tmp/t.py:/tmp/t.py:ro \
  ghcr.io/willywang8216/social-auto-upload:commit-7cdf528 python /tmp/t.py
```

> 動到 DB 的驗證請**複製一份 DB** 再跑（`shutil.copyfile`），不要對 production 試驗。

### 4.3 推上去，讓 gate 決定

```bash
git add <files>
git commit -m "fix(scope): 一句話說明為什麼"
git fetch --quiet origin main
git merge-base --is-ancestor origin/main HEAD || { echo "not a fast-forward"; exit 1; }
git push origin main
```

- `gate-new-revision.sh` 每 **30 分鐘**跑一次，對 `origin/main` 跑三組：
  **frontend**、**backend-3.12**、**backend-3.13**。三組都 `exit 0` 才會在
  `logs/releases/gates/<sha>/` 產生 receipts。
- `ci-watch` 每 **2 分鐘**檢查；**有 receipts 才部署**。
- 部署本身會：暫停 claims → 線上 SQLite 快照並驗證可還原 → 在候選映像跑 migration →
  啟動成對的 web/worker → 檢查 readiness 與非 draining heartbeat → 放行 claims。

### 4.4 確認部署

```bash
cd ~/social-auto-upload
tail -12 logs/gate-new-revision.log          # 看三組 exit=0 與 "receipts ready for <sha>"
tail -6  logs/ci-watch.log                   # 看 "Deployed <sha>: matched images, schema, ..."
cat logs/ci-watch.state                      # 應該等於部署的 sha
docker inspect social-auto-upload --format '{{index .Config.Labels "org.opencontainers.image.revision"}}'
docker inspect social-auto-upload-worker --format '{{index .Config.Labels "org.opencontainers.image.revision"}}'
git rev-parse origin/main
```

**四個值（marker / web / worker / origin-main）必須一致。** 不一致就是沒部署完或有人在手動搞。

### 4.5 出事怎麼回滾

**正常做法：程式碼層回滾，讓 gate 重跑一次。**

```bash
git revert <bad-sha> && git push origin main
```

**需要立刻回到上一個已建置的 revision**（同樣會先做快照 + 驗證才切換）：

```bash
scripts/deploy-local.sh --help                       # 先看這版的實際參數
scripts/deploy-local.sh --revision <full-40-hex-sha> --no-build
```

- 參數是 **`--revision` + 完整 40 字元 SHA**，不是 image tag。
- `--no-build` 沿用既有的 `commit-<sha>` 映像；不加會重新建置。
- 它**不做** DB downgrade、不強制 drain，這是刻意的。
- 這是 `ci-watch` 用的同一支腳本，所以它同樣要求乾淨的 source。

**不要**為了繞過 gate 去改 `release_checks.py` 或放寬 CHECKS。

---

## 5. 維運：cron、ops、log、告警

### 5.1 排程（host cron 是唯一 scheduler）

| 排程 | job id | 做什麼 |
|---|---|---|
| 每分鐘 | `will-vps-ops-836d20b4` | `vps-ops.sh watcher`：掃 Drive 收件匣（`/etc/cron.d/sau-inbox-watch`） |
| `*/2` | `will-ci-watch-c8c59672` | 部署監督：有 receipts 就部署 |
| `*/10` | `will-vps-ops-b6fca46f` | `inbox-monitor`：watcher 心跳 watchdog |
| `*/10` | `will-vps-ops-e0f2c857` | `inbox-autopublish`：24h 倒數後自動發布 |
| `*/15` | `will-vps-ops-9cd49121` | `inbox-archive`：發布後歸檔 Drive |
| `*/15` | `will-vps-ops-d2101ee9` | `pipeline-monitor`：發文/offload/review/intake 告警 |
| `*/30` | `will-sau-gate-3ad4e025` | release gate |
| `17 *` | `will-sau-doctor-0926a1` | `queue_doctor --apply` |
| `17,47 *` | `will-offload_to_drive-1ef0c179` | 本機媒體 → Drive |
| `30 4` | `will-notion_schedule-83901aa6` | Notion 長文排程 |
| `30 4` | `will-disk-reclaim-78f6323c` | 磁碟回收 |
| `40 2` / `41 2` | `will-vps-ops-{0f3098b0,7a2f1da2}` | 憑證 / LLM-STT 推上 vault |

全部包在 `/usr/local/sbin/vps-critical run --job <id> -- <command>` 裡。

### 5.2 `vps-ops.sh` 的 7 個 job

`watcher` · `inbox-monitor` · `pipeline-monitor` · `inbox-archive` · `inbox-autopublish` ·
`vault-credentials` · `vault-llm-stt`

路徑：`ops/container-jobs/controllers/<sha>/scripts/vps-ops.sh`（controller 目錄名是 hash，
用 `ls` 找）。

### 5.3 Log 在哪

| Log | 位置 |
|---|---|
| Worker（發布主日誌） | `logs/worker.log` |
| 每個 job 的輸出 | `/var/lib/vps-critical/<uid>/<job>.log`（2 MiB 輪替） |
| 每個 job 的狀態 | `/var/lib/vps-critical/<uid>/<job>.json`（`exit_code` / `success` / `finished_at`） |
| 部署 | `logs/ci-watch.log`、`logs/ci-watch-build-<sha>.log` |
| Gate | `logs/gate-new-revision.log`、`logs/releases/gates/<sha>/` |
| 對帳 | `logs/queue-doctor/queue-doctor-<ts>.jsonl` |
| offload | `logs/offload.log` |
| 容器 | `docker logs social-auto-upload-worker --tail 200` |

### 5.4 告警

```bash
sudo /usr/local/sbin/vps-critical monitor --dry-run   # 看現在會報什麼（不寄信）
```

- 收件人與 `repeat_hours` 在 `/etc/vps-critical.json`。
- 去重鍵 = **失敗組合的 hash**；同一組合最快 `repeat_hours`（預設 12h）才再寄。
- **只寄失敗，不寄恢復。**
- 新的失敗組合會立刻寄一封。
- 系統監控**只看** `jobs[]` 白名單裡的 job。新增 cron job 時要一起加進去，否則它失敗永遠沒人知道
  （`will-ci-watch` 就是這樣死了 9 天）。

---

## 6. 媒體與 provenance（為什麼歷史上大量目標被取消）

```
Drive 收件匣 → watcher 下載 → campaign → media_prep/watermark → artifact(local_path)
   → publish target → claim → media_restore（必要時從遠端取回） → provider
   → 發布後：archive 到 Drive、offload 刪本機檔
```

媒體可能同時存在三處：**本機 `generated/` / `videoFile/`**、**遠端（r2 / S3 / share / rclone）**、
**`file_records` / `campaign_artifacts` 的紀錄**。

### 鐵則

**offload 刪除本機檔案之前，必須存在「可證明的還原對照」**：
`file_records.storage_key` + `storage_backend_id`，或 `campaign_artifacts.public_url` / `remote_path`。

沒有對照就刪 → worker 之後取不回 bytes → `PrerequisiteUnavailable("identity")`
→ 因為 `identity` 是 **terminal**，target 第一次就永久 `blocked`。

> 2026-12-22/23 共 171 個 target 就是這樣死的：本機檔沒了、遠端 404 或根本沒記錄。
> 處置原則是「先證明、再取消，並寫明理由」，不是硬重試。

### 判斷一個 target 還能不能發

```bash
sqlite3 -readonly db/database.db "
SELECT t.id,
       json_extract(j.payload_json,'\$.artifacts[0].local_path') lp,
       COALESCE(json_extract(j.payload_json,'\$.artifacts[0].public_url'),
                json_extract(j.payload_json,'\$.artifacts[0].remote_path')) src
FROM publish_job_targets t JOIN publish_jobs j ON j.id=t.job_id
WHERE t.status='pending';"
```

本機存在 = 可發；不存在但有 `src` = 需 restore；兩者皆無 = 不可發（要有理由地結案）。

---

## 7. 資料庫規則

- **引擎：** SQLite，`journal_mode=delete`（**不是 WAL**，因為備份只複製 `database.db`）。
  代價是併發寫入會撞鎖；這是刻意選擇，不要「順手」改成 WAL。
- **併發：** web + worker + 13 個排程 + 每小時對帳器都在寫同一個檔。`busy_timeout` 各處不同
  （15s / 30s / 60s），別再新增第 21 個 `_connect`（現有 86 處 `sqlite3.connect`）。
- **查詢：** 一律 `sqlite3 -readonly` 或 `file:...?mode=ro`；長查詢前先 `PRAGMA busy_timeout`。
- **寫入前快照：**

  ```bash
  sqlite3 db/database.db ".backup backups/<dir>/database-$(date -u +%Y%m%dT%H%M%S).db"
  sqlite3 backups/<dir>/database-*.db "PRAGMA quick_check;"   # 要回 ok
  ```

- **Schema：** 只透過 Alembic（`migrations/`）。`db/createTable.py` 必須與 Alembic 保持一致
  （有測試鎖住）。目前 head：`0032_retire_reddit_traces`。
- **絕對不要**用舊快照覆蓋比它新的資料庫（會撤銷已發生的 provider 副作用）。

### 常用唯讀查詢

```bash
DB=db/database.db
sqlite3 -header -column $DB "SELECT status, COUNT(*) n FROM publish_job_targets GROUP BY status ORDER BY n DESC;"
sqlite3 -header -column $DB "SELECT status, COUNT(*) n FROM publish_jobs GROUP BY status ORDER BY n DESC;"
sqlite3 -header -column $DB "SELECT * FROM publish_destination_readiness;"     # 目的地授權
sqlite3 -header -column $DB "SELECT * FROM credential_probes;"                # 憑證 canary
sqlite3 $DB "SELECT COUNT(*) FROM publish_job_targets WHERE status='cancelled' AND error_category IS NULL;"  # 不可增長
```

---

## 8. HTTP API 與認證

### 認證

`Authorization: Bearer <token>`，token 來自 `.env` 的 **`SAU_API_TOKENS`**（逗號分隔多組）。
未設定 = open mode（本機已設定）。未帶 token → `401`。
CSRF header（`X-CSRF-Token`）只對 **session cookie** 的呼叫有效，API token 不需要。

> Token 不要寫進程式、log 或 commit。需要時從保管庫取。

### 常用 endpoint

| Method | Path | 說明 |
|---|---|---|
| GET | `/profiles` | 列 profile |
| **POST** | **`/profiles`** | **建 profile**：`{"name","description","settings"}` |
| PATCH | `/profiles/<id>` | 改 `name` / `description` / `settings` |
| DELETE | `/profiles/<id>` | 刪 profile（**必須帶 `-X DELETE`**，否則只是 GET） |
| GET/POST | `/profiles/<id>/accounts` | 該 profile 的帳號 / 新增帳號 |
| GET | `/api/accounts` | 列帳號 |
| GET | `/api/accounts/profiles` | 帳號用的 profile 清單 |
| POST | `/publish-center/submit` | 提交發布任務 |
| POST | `/upload` | 上傳檔案 |
| GET | `/healthz`、`/readyz` | 健康探針 |

```bash
TOK=<你的 token>
BASE=https://socialupload.iamwillywang.com

curl -s -H "Authorization: Bearer $TOK" "$BASE/profiles"

curl -s -X POST "$BASE/profiles" \
  -H "Authorization: Bearer $TOK" -H 'Content-Type: application/json' \
  -d '{"name":"口播開拍包","description":"口播短影音",
       "settings":{"defaultLanguage":"zh-Hant","timezone":"Asia/Taipei"}}'

curl -s -X DELETE -H "Authorization: Bearer $TOK" "$BASE/profiles/11"
```

### 兩個必須知道的 API 缺口

1. **介面沒有「新增 Profile」按鈕。** `POST /profiles` 存在，但 SPA 只把 profile 當下拉選單。
   這是已知的 UI 缺口，不是你的操作錯誤。
2. **`POST /profiles` 只收 `name` / `description` / `settings`。** 品牌欄位
   （`system_prompt`、`writing_style_prompt`、`contact_details`、`default_cta`、
   `default_hashtags`、`default_link`、`watermark_config_id`、`watermark_text`、`bio_links`）
   **API 不吃**，`default_language` / `timezone` 這兩個**資料行**也不吃 —— 只會寫進 `settings_json`。

   實務影響：API 建出來的是**空殼 profile**。語言路由會讀
   `settings.defaultLanguage`（優先於資料行），所以功能上會對，但資料行會停在 `en`，
   之後看報表會誤判。要乾淨就得補 SQL：

   ```sql
   UPDATE profiles SET default_language='zh-Hant', timezone='Asia/Taipei',
          system_prompt='...', default_cta='...' WHERE id=<id>;
   ```

### 重新授權（interactive OAuth）

憑證過期（`dataAccessExpiresAt` 已過）或憑證欄位為 0 筆時，帳號會被標 `_needsReconnect`，
`myUtils/pre_flight.py` 直接 fail-fast（非重試、不燒 retry）。修法只有一條：**重跑一次 OAuth**，
沒有 API 可以代替。

**關鍵事實：callback 是伺服器端落盤的**（`oauth_state.claim` → `finish` 寫 DB），
所以把 `authorizeUrl` 直接貼到瀏覽器開就能完成，**不需要** SPA 的 popup。

```bash
TOK=<token from .env SAU_API_TOKENS, first entry>
# facebook / instagram（provider 都是 meta）
curl -s -X POST "http://127.0.0.1:5409/oauth/meta/start" \
  -H "Authorization: Bearer $TOK" -H 'Content-Type: application/json' \
  -d '{"accountId":58}'
# threads
curl -s -X POST "http://127.0.0.1:5409/oauth/threads/start" \
  -H "Authorization: Bearer $TOK" -H 'Content-Type: application/json' \
  -d '{"accountId":139}'
```

回傳 `{"authorizeUrl": "...", "state": "...", "callbackOrigin": "..."}`。
`state` 的壽命是 `myUtils/oauth_state.py` 的 `OAUTH_TTL_SECONDS` = **15 分鐘**，逾時就重新產生一次。
成功會看到白頁「Authorization saved. You can close this window.」；失敗是 400 並附原因。

**兩個會卡住的情況（已驗過程式碼）**

| 情況 | 現象 | 解法 |
|---|---|---|
| 該 FB 帳號管理多於一個粉專／IG | 轉到 `_render_meta_picker` 選擇頁；它只靠 `window.opener.postMessage` 回傳選擇，單獨開連結會顯示「Return to Accounts and restart authorization」 | 改用 SPA 的 Accounts 頁按重新授權 |
| 解析到 0 個候選（IG 沒綁粉專等） | 400「Authorization was not saved」 | 先修好粉專／IG 的綁定關係 |

授權完成後確認：

```bash
sqlite3 -readonly "$DB" \
  "SELECT id,platform,account_name,json_extract(config_json,'$._needsReconnect') \
   FROM accounts WHERE id IN (58,138,139);"
```

`_needsReconnect` 應為 NULL／消失，且 `config_json` 內有 `accessToken`。

### Cookie 路徑綁 profile slug

`add_account` 用 `resolve_cookie_path(platform, profile.slug, account_name)` 決定 cookie 檔位置。
**把帳號從 A profile 搬到 B profile 會讓 cookie 路徑對不上，等於要重新登入。**
所以「先掛在別的 profile、之後再搬」不是免費的。

---

## 9. 驗證與健康檢查

```bash
cd ~/social-auto-upload

# 1) 工作目錄與 release 前置
git status --porcelain --untracked-files=all          # 空
python3 scripts/release_checks.py --root . clean      # 印出 40 字元 sha
python3 ops/container-jobs/controllers/*/ci-watch-supervisor.py --check-only

# 2) 部署一致性（四個值要相同）
cat logs/ci-watch.state; git rev-parse origin/main
docker inspect social-auto-upload        --format '{{index .Config.Labels "org.opencontainers.image.revision"}}'
docker inspect social-auto-upload-worker --format '{{index .Config.Labels "org.opencontainers.image.revision"}}'

# 3) 服務健康
curl -s -o /dev/null -w '%{http_code}\n' http://127.0.0.1:5409/readyz
docker ps --format '{{.Names}} {{.Status}}' | grep social-auto-upload

# 4) Queue 一致性
docker exec social-auto-upload python -m myUtils.queue_doctor --db /app/db/database.db
sqlite3 db/database.db "SELECT COUNT(*) FROM publish_jobs j WHERE j.status NOT IN ('pending','running','awaiting_delivery')
  AND EXISTS (SELECT 1 FROM publish_job_targets t WHERE t.job_id=j.id AND t.status IN ('pending','retrying','awaiting_delivery'));"
  # 必須是 0：活 target 掛在非活父 job = 永遠發不出去

# 5) 監控與告警
sudo /usr/local/sbin/vps-critical monitor --dry-run    # 只該看到真實問題
sudo journalctl -u cron --since "-20 min" | grep "failed, exit"

# 6) Worker 心跳（要 < 10 分鐘）
sqlite3 db/database.db "SELECT worker_id, heartbeat_at FROM worker_heartbeats ORDER BY heartbeat_at DESC LIMIT 1;"
```

**健康的樣子：** 目錄乾淨、四個 sha 一致、`readyz` 200、queue_doctor 全 0、
`pending` 為 0 或有可發的媒體、告警只剩真實問題、心跳是新的。

---

## 10. 不要做的事

- ❌ 手動 `docker compose up -d` / 手動 tag 映像部署（會被 gate 拒絕，或造成 sha 漂移）
- ❌ 改 `.gitignore` 來「讓目錄變乾淨」（會製造新的 dirty）
- ❌ 放寬 gate / 跳過 receipts / 改 `release_checks.py`
- ❌ 對 `succeeded` 或 `published` 的資料做任何重寫
- ❌ 大規模重試 `blocked` / `failed`（先證明媒體存在）
- ❌ 刪 `uploader/*`、`videoFile/_library/`、`ops/inbox/watch.py`
- ❌ 對 production DB 跑 `VACUUM`、長交易、或 `UPDATE` 而不先快照
- ❌ 把 `.env`、token、cookie、`ops/` 提交進 git
- ❌ 在 host 上用 production `.env` 跑測試套件

---

## 11. 文件索引

| 主題 | 文件 |
|---|---|
| 架構現況 / 改版決策 | `docs/architecture/current-state.md`、`revamp-20261201.md`、`decision-20261222-strangler-freeze.md` |
| VPS 佈局與容器化驗證 | `docs/vps-operations-layout.md` |
| 發布可靠性（SLO / canary / 對帳） | `docs/scheduled-publication-reliability.md` |
| 失敗復原 | `docs/failed-publication-recovery.md` |
| 媒體儲存不變式 | `docs/media-storage-pipeline.md` |
| Pipeline 監控與歸檔 | `docs/pipeline-monitoring.md` |
| Drive 收件匣檔名慣例 | `docs/gdrive-filename-convention.md` |
| Notion 欄位對映 | `docs/notion-field-mapping.md` |
| 平台限制（單一真實來源） | `docs/platform-posting-limits.md` + `myUtils/platform_limits.py` |
| API | `docs/api-reference.md`、`docs/api-rate-limits.md` |
| CLI | `docs/CLI.md` |
| MCP（給 agent 的原生工具） | `docs/mcp.md` |
| Agent bootstrap prompt | `docs/agent-bootstrap.md` |
| CI / gate 細節 | `docs/ci-watch.md` |
| 2026-12 稽核報告 | 見 repo 外的 `SAU-AUDIT-2026-12-22.md` |

---

## 12. 繼承自上游（原始專案參考）

以下保留上游開源專案 `dreammis/social-auto-upload` 的說明，供平台能力對照。
**本部署實際只啟用**：bluesky、twitter、telegram、threads、facebook、instagram、
tiktok、youtube、nw_sw_blog、teaching_blog（見 `accounts` 表）。其餘平台的上傳器仍在
repo 內且被 `worker.py` import，但沒有帳號。

### 平台支援對照

| 平台 | 登入 | 影片 | 圖文 | 長文 | 定時 | API 發佈 | 備註 |
|---|---|---|---|---|---|---|---|
| TikTok | ✅ | ✅ | — | — | ✅ | ✅ | Content Posting API，支援 Direct Post、chunk 上傳 |
| YouTube | ✅ | ✅ | — | — | ❌ | — | 瀏覽器自動化（Studio），支援播放清單 / 可見性 |
| Twitter / X | ✅ | ✅ | — | — | ✅ | ✅ | OAuth API |
| Facebook | ✅ | ✅ | — | — | ✅ | ✅ | Graph API，長效 token 自動延長 |
| Instagram | ✅ | ✅ | ✅ | — | ✅ | ✅ | Graph API |
| Threads | ✅ | ✅ | — | — | ✅ | ✅ | Threads API |
| Telegram | ✅ | — | ✅ | ✅ | ✅ | ✅ | MTProto 或 Bot API；單帳號多 `chatIds` fan-out |
| Bluesky | ✅ | ✅ | ✅ | ✅ | ✅ | ✅ | AT Protocol，成人內容 self-label |
| 抖音 / 小紅書 / 快手 / B站 / 視頻號 / 百家號 | ✅ | ✅ | 部分 | — | ✅ | — | 瀏覽器自動化，**本部署未使用** |
| Medium / Substack | ✅ | — | — | ✅ | 部分 | — | 瀏覽器自動化 |
| **Reddit** | — | — | — | — | — | — | **2026-12-11 已退役**（程式、資料、OAuth 全部移除） |

### 安裝與快速開始（自建環境用）

```bash
cp conf.example.py conf.py
cp .env.example .env
docker compose up -d
open http://localhost:5409          # Web UI
```

```bash
uv sync --extra web                 # CLI
sau profile create --name "Acme Corp"
sau douyin login --account <account_name> --profile acme-corp
sau douyin upload-video --account <account_name> --file videos/demo.mp4 --title "標題"
```

> ⚠️ 上面是**上游專案**的起手式。在本機（production）請不要用 `docker compose up` 起服務，
> 走 [§4](#4-怎麼上線一個改動最重要的一節) 的 gate 流程。

### MCP 伺服器（給 AI agent）

```bash
sau skill install          # 冪等註冊到 Claude Desktop / Cursor / Claude Code
sau skill install --dry-run
sau-mcp                    # stdio
SAU_MCP_TRANSPORT=http SAU_MCP_HOST=0.0.0.0 SAU_MCP_PORT=8765 sau-mcp   # HTTP
```

`whoami` 確認工作區，`accounts_health` 看各平台有幾個 `ready`。
MCP 與 UI 共用同一個 SQLite，UI 的變更在下一次 list/get 就可見，不需重啟。
詳見 `docs/mcp.md`。

### 平台發佈限制（2026）

以 `myUtils/platform_limits.py` 為**單一真實來源**（由 `tests/test_platform_limits.py` 鎖定）。
逐平台備註與來源見 `docs/platform-posting-limits.md`。

| 平台 | 內文上限 | 單圖 | 影片檔 | 影片長度 | 圖/篇 |
|---|---|---|---|---|---|
| X / Twitter | 280（Premium 25,000） | 5 MB | 512 MB 免費 / 8 GB API | 140s 免費 / 20min API | 4 |
| Bluesky | 300 graphemes / 3,000 bytes | 2 MB | 300 MB | 600s | 10 |
| Facebook | 63,206 | 30 MB | 4 GB | 241min | 2–10 |
| Instagram | 2,200 | 8 MB | 300 MB | 900s | 2–10 |
| Threads | 500 | 8 MB | 1 GB | 300s | 2–20 |
| TikTok | 4,000 App / 2,200 API | 20 MB | 4 GB | 600s App / 3,600s Web | 1–35 |
| YouTube | 標題 100 / 說明 5,000 | 縮圖 2 MB | 256 GB / 12h | 43,200s | — |
| Telegram | 4,096 | — | 2 GB / 4 GB Premium | 無硬性 | 10 |

> 平台限制會變動；發佈前以官方文件為準。

### 授權

上游為 MIT License。本 fork 的營運設定（`.env`、`ops/`、品牌資料）不屬於開源授權範圍。
