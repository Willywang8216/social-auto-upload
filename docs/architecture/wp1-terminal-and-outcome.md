# WP1 — 失敗終點、發布結果契約、告警死信

狀態：**已實作，待部署**。實作來源為 `SAU-REVIEW-OPUS55-2026-12/` 的 WP1、WP-A1、WP-A16。

## 為什麼要做

2026-12 的稽核指出三件事，它們是同一條鏈上的三個破口：

1. 857/861 個 `needs_review` campaign 的 `last_error` 是 NULL。進入人工複核的列沒有原因，
   所以那份待辦清單從來沒有人處理（LAYOUT #2）。
2. 發布結果靠 adapter 各自的回傳值決定。裸 `True` 代表什麼都沒有說，卻可以被當成「已發布」，
   於是「重複發文」與「靜默漏發」可以同時存在。
3. 告警 outbox 失敗後永遠回到 `pending`（0026 的 CHECK 也不允許其他狀態），
   所以送不出去的告警不會升級、不會被查詢、不會被看見（LAYOUT #6）。

## 改了什麼

| 檔案 | 變更 |
|---|---|
| `sau_core/outcome.py` | 新增 `PublishOutcome`（posted / failed / unknown）與 `Receipt`。posted 必須帶 receipt；unknown 不得 `retry_safe`。 |
| `myUtils/publish_outcome_bridge.py` | 新增 `from_legacy_result()`：把舊 uploader 的 bool / dict / None / 例外轉成三態。裸 `True` → `unknown`，不是 posted。 |
| `myUtils/terminal.py` | 新增 `require_failure_reason()` 與 `REASON_POLICIES`（category → owner / retry_safe / alert）。`prerequisite_auth`、`provider_quota` 等前綴會被正規化。 |
| `myUtils/jobs.py` | `_write_target_state()`（唯一的 target 狀態寫入點）在寫入 `needs_review` / `blocked` / `failed` 前呼叫 `require_failure_reason()`；沒有原因就丟 `MissingFailureReason`，該列不會被改動。 |
| `myUtils/publish_alert_outbox.py` | 新增 `MAX_DELIVERY_ATTEMPTS = 8`；`_finish()` 到達上限時把告警標成 `dead`（`last_error='attempts_exhausted'`），不再無限重試。 |
| `migrations/versions/0032_publish_alert_dead_state.py` | 重建 `publish_alert_outbox`，CHECK 加入 `dead` 與 `attempts_exhausted`；升級時把 `attempts >= 8` 的 pending 列轉成 dead。 |

## 驗證

```
python -m pytest tests/test_publish_outcome_contract.py \
                 tests/test_terminal_reason_enforcement.py \
                 tests/test_publish_alert_dead_state.py -q      # 65 passed

python -m alembic -x url=sqlite:///<tmp>.db upgrade head         # 0001 → 0032 全鏈通過
```

`tests/test_publish_alert_outbox.py` 在這個工作機上有 12 個既有失敗（夾具的
`claim_next_targets()` 回空），**在本次改動前後完全相同**，與本 WP 無關。

## 回滾

- 程式：`git revert <sha>`。三個新模組彼此獨立，`jobs.py` 的改動只有一段插入。
- DB：`alembic downgrade 0031_ops_canary_and_guard`（會把 dead 轉回 pending、把
  `attempts_exhausted` 轉回 `sender_raised`）。dead 列會被刪除，這是刻意的：
  降級後它們無法被表達。

## 還沒做（留給後續 WP）

- `jobs._transition_target()` 的呼叫端仍有傳 `error=None` 的路徑；現在會丟例外。
  部署前應先跑一次 `python -m sau doctor`（或 `scripts/reconcile_publish_state.py`）確認沒有
  這種路徑，否則會從「安靜的壞資料」變成「吵鬧的錯誤」。
- worker 仍接受舊 uploader 的回傳值；`publish_outcome_bridge` 已可用，但接線（WP2/WP3）
  還沒做。也就是說：三態契約目前是**可用的合約**，還不是**唯一的入口**。
