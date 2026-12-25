# Cross-review: `gpt-6.3-astra` (keyruo shim) versus the social inbox design

Date: 2026-12-25. Endpoint: `http://127.0.0.1:8793/v1/chat/completions`, model
`gpt-6.3-astra` (the only model the keyruo proxy serves).

## What was attempted, and what came back

**Attempt 1 — full design review.** The prompt described the capability matrix, the five
tables, `approval.send` and the API, and asked for failure modes by severity. The reply
was a refusal to *implement*: "我这边当前没有可用的工作区读取或命令行工具… 请提供项目文件".

**Attempt 2 — reviewer framing, "do not use tools".** Same refusal, same reason ("当前会话
没有可用的工作区读取或命令执行工具"). The shim carries a fixed Codex-style agent persona; it
treats any design-plus-file-structure prompt as an implementation task it cannot start.

**Attempt 3 — self-contained questions.** A short snippet and three concurrency questions,
each asked without naming a repository, were answered normally. So the model is usable as
a *question answerer*, not as a *design reviewer*, through this proxy.

Conclusion recorded honestly: **this is not a full independent review of the design.** It
is (a) a review of the parts that could be phrased as self-contained questions, and (b) a
manual adversarial pass done while wiring the tests.

## Where the model agreed, and the code already matches

- **Concurrent sends.** It said the two-step "check state, then update" pattern races and
  that the fix is a conditional update: `UPDATE … SET state='sending' WHERE id=? AND
  state='approved'`, then "只有更新了 1 行的 worker 才能继续发送". This is exactly
  `store.claim_draft()`, added after the question was asked, and `tests/test_social_approval.py`
  pins it (`test_claim_is_exclusive_so_two_workers_cannot_both_send`).
- **No external call inside a write transaction.** Each state change commits before the
  provider call, which is what `send()` does.
- **Window arithmetic.** `now < last_inbound_at + 24h`, and "outbound 訊息不應重設這個計時器"
  — `store.record_message()` updates `last_outbound_at` for outbound and only
  `last_inbound_at` for inbound.
- **Idempotency has limits.** It warned that a UNIQUE key cannot make an external side
  effect exactly-once. True, and it is why the draft claim happens *before* the send and
  why a second caller gets the stored result instead of a second message.

## Where I did not adopt its advice

- **Outbox queue / provider-side idempotency keys.** Meta's send endpoints do not accept a
  caller-supplied idempotency key, so an outbox would move the duplicate risk, not remove
  it. Out of scope for M4; noted as the residual risk below.
- **`busy_timeout` and WAL.** Already configured by `myUtils/sqlite_utils.connect()`; no
  change needed.

## Defects this pass found, and what was done

| # | Defect | Fix |
|---|---|---|
| 1 | A refusal raised by `preflight()` (closed window, unsupported platform) happened *before* the `try` that records refusals, so the draft stayed `approved` and the operator saw no reason | `_record_blocked()` is now called for preflight refusals too; test asserts `state == "blocked"` |
| 2 | The Instagram DM adapter omitted `messaging_type`; only Facebook set it | `ig_messaging.py` sets `RESPONSE`, or `MESSAGE_TAG` + tag when a human-agent window is recorded |
| 3 | Two workers could both pass the `state == "approved"` check and both call the provider | `store.claim_draft()` conditional UPDATE; loser returns the stored result or `NOT_APPROVED` |
| 4 | `preflight()` ran *after* the claim, so a spent daily allowance left the draft stuck in `sending` — unretryable, and never recorded as a refusal | preflight now runs before the claim; `test_a_spent_allowance_leaves_the_draft_retryable` |
| 5 | A worker dying mid-send stranded the draft in `sending` forever | `claim_draft()` takes over a claim older than 600 s (`CLAIM_STALE_SECONDS`); `test_a_dead_claim_is_taken_over_but_a_fresh_one_is_not` |
| 6 | The panel shipped an "open publish center" button that called `shell.openExternal` without declaring that permission, so it always failed | replaced with the URL as plain text; the dead handler is gone |

## Residual risk (stated, not hidden)

If the process dies **after** the provider accepts the message and **before**
`mark_draft('sent')`, the draft stays `sending` and the message exists on the platform.
The safe operator action is to inspect the thread on the platform before retrying. A
reconciler that re-reads provider state would close this; it is not in this release, and
the audit line (`outcome=sent` never written) is what makes the gap visible.

## Verification of this document's claims

- `tests/test_social_approval.py` + `tests/test_social_capabilities.py` — 18 tests
  (11 approval, 7 capability), including the claim, stale-claim takeover, window,
  human-agent tag, daily cap and idempotent re-send cases (`18 passed`).
- `tests/test_route_authorization.py` — 24 tests, including the exhaustive route→permission
  table (`24 passed` after regenerating `reports/route-authorization-matrix.csv`).