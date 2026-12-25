# Social inbox: what each platform actually allows

Researched 2026-12-25 with EXA (`web_search_exa` over `https://mcp.exa.ai/mcp`, four
results per query). Each claim below is marked **verified** (read in the vendor's own
documentation this session) or **unverified** (assumed, and therefore not relied on by
code that would send something).

The point of this file is to keep the capability matrix honest: a platform that has no
interface must be a row saying so, not a runtime surprise.

## Threads — replies yes, DMs no · **verified**

The API reference lists exactly these endpoint groups: Publishing, Media retrieval,
Reply management, User, Locations, Location search, Insights, oEmbed, Debug. There is no
messaging group, no conversation-inbox group, and no endpoint that sends a private
message.

- Reply management covers *reading* replies and conversations, hiding/unhiding them, and
  approving/ignoring pending replies — plus publishing a reply.
- Source: https://developers.facebook.com/documentation/threads/reference

Consequence: `capabilities.threads.reply = True`, `.dm = False`, and
`adapter_for("threads", "dm")` raises `UNSUPPORTED` before a token is read.

## Instagram / Facebook — 24h window, `human_agent` extends to 7 days · **verified**

Meta's Human Agent feature page states the tag "extends the 24-hour response window to
7 days (since the last message or in-thread action from the user)" and that it "requires
successful completion of the App Review process" and business verification.

- Source: https://developers.facebook.com/documentation/development/features-reference/human-agent
- Instagram sending: https://developers.facebook.com/documentation/instagram-platform/instagram-api-with-instagram-login/messaging-api
  (sends from an Instagram **professional** account)

Consequence: the window is computed as `last_inbound_at + 24h`; a closed window produces
`NEEDS_HUMAN_AGENT` with `tag_hint: "human_agent"` and the message is **not** sent. A
human-agent window can be recorded explicitly (`social_windows.human_agent_until`), and
only then does the payload carry `messaging_type=MESSAGE_TAG, tag=HUMAN_AGENT`.

App Review is a deployment fact, not a code fact. When Instagram rejects the call, the
adapter raises, `approval.send` records the draft as `failed`, and the API answers
`TRANSPORT_ERROR` (502) with the provider's message. The matrix still carries
`dm_requires_app_review` so an operator knows why it may fail; nothing in the code
pretends the message was queued.

## Dcard — no public API · **verified (absence)**

No official developer programme, API documentation or terms covering third-party API
access was found. What exists is:

- an **archived** community SDK documenting internal endpoints under
  `https://www.dcard.tw/_api/...` (forums, posts, notifications, `me`), last maintained
  years ago — https://github.com/peter279k/dcard-sdk (Status: ARCHIVED);
- a Dcard-hosted "Bridge API Tester" campaign page that calls `v2/` endpoints *as the
  logged-in user* — https://www.dcard.tw/native-campaign-pages/... (a campaign page, not
  a developer contract).

Both are private endpoints behind Cloudflare with no stability or permission guarantee.

Consequence: `dcard.publish/reply/dm = False`, `myUtils/social/adapters/dcard.py` has an
empty `SUPPORTED_KINDS` and refuses every call. Dcard automation is deliberately not
built; a read-only draft helper would be a separate, flagged decision.

## X — replies implemented, DM not · **unverified**

DM sending is documented as an enterprise-tier capability, but this session did not open
the X developer pricing/plan page, so it is recorded as unverified. The consequence is
deliberately conservative: `twitter.dm = False`, reason "enterprise-tier only", and no
adapter exists. Replies use the v2 tweets endpoint with OAuth 1.0a user context, which the
repository already holds credentials for.

## YouTube — replies implemented, DM impossible · **partly verified**

`commentThreads`/`comments.insert` is used for replies under the existing
`youtube.force-ssl` grant. Quota cost per insert was **not** verified this session; the
adapter therefore returns the provider's error verbatim instead of guessing.

YouTube has no direct-message interface of any kind → `dm = False`.

## TikTok / Telegram / Bluesky · **unverified, therefore narrow**

- TikTok comment endpoints need scopes this deployment does not hold → `reply = False`.
- Telegram bot messaging exists in the publishing path but is not wired into this inbox
  → `dm = False` with a stated reason, rather than a half-working sender.
- Bluesky replies need a per-account AT Protocol session; not wired → `reply = False`.

## What this means for the operator

Only Facebook and Instagram can receive a DM from this inbox, and only inside the 24-hour
window (or a recorded human-agent window). Everything else is reply-only or read-only, and
the API answers `UNSUPPORTED` with the reason instead of failing later.