# NOTES — what could not be determined, and why

Scope: read-only analysis of the two live Notion databases for
`social-auto-upload` (`/home/will/social-auto-upload`), 2026-11-29.
Nothing was written to Notion; nothing was edited inside the repo.

## Method (so the numbers can be reproduced)

* `GET /v1/databases/{id}` for both databases (`Notion-Version: 2022-06-28`).
* `POST /v1/databases/{id}/query` (read) for **every** row of both databases
  (49 + 106), reducing each property to a comparable value; no page content was
  stored.
* Block text read for **20 pages** per database (`10 Blogs` + `10 YT trans`),
  bounded to block types and character counts.
* `NotionAccessor.fetch_pending_rows()` executed once per database and status to
  observe what the scheduler actually sees (`content` is empty — see the plan).
* Token: read from `/home/will/social-auto-upload/.env` (`NOTION_TOKEN`), never
  printed. Integration has read access to both databases.
* The 導演台 pages (`拍攝與發佈順序｜Nakedwill 導演台`, `拍攝順序｜Sexualwill…`) and
  the NW `Site Settings / Intro | … platform master list` page were read for
  their first 25 blocks only (2.5 kB), which is where the ordering rules and the
  platform inventory are.

## Cannot determine (and why)

1. **Public URL pattern.** `_nw_sw_blog_file_path`
   (`myUtils/prepared_publishers.py:4482`) writes
   `content/posts/<slug>.mdx` (en) and `content/posts/zh/<slug>.mdx` (zh), so
   the recommendation assumes `https://<site>/posts/<slug>`. The actual route is
   defined in the `sexualwill_static` GitHub repo, which is not on this host and
   was **not** inspected. `nakedwill.com` is verified (the Site Settings page
   body lists it); `sexualwill.com` comes from the publisher's docstring, not
   from a live fetch. Confirm before creating the `Public URL` formula.
2. **Series identity for SW `Ep.08`–`Ep.11`.** Those four rows (`Film order`
   8.1, 9, 10, 11) carry no series prefix in the title, and the
   `拍攝順序｜Sexualwill` page was only read up to block 25 of a 76-item list. The
   page says 遊行裸露 was renumbered to 1.1–7.2 on 2026-10-11, which is exactly
   why those integers collide with `性病防治 Ep.01/02` — but which series the
   `Ep.08`–`Ep.11` rows belong to is only in the operator's head.
3. **Whether `Film order` is global or per series.** The live data is
   contradictory: 遊行裸露 occupies 1.1–7.2, 性病防治 10–13, 開放關係 14–18,
   房中術 55–59, INSIDE 73–84 — a global sequence — yet 9/10/11 appear twice. The
   plan recommends *per-`Series`* meaning, which makes today's values valid
   without renumbering 95 rows, but that is an interpretation, not a fact.
4. **Whether `YT trans` belongs on a blog at all.** `Types` separates
   `YT trans` (100 rows) from `Blogs` (18). The transcripts read like publishable
   articles (11 k–35 k chars, headings, `code` blocks) but nothing states a
   destination; the 導演台 pages are filming schedules. Left empty in `Platforms`
   until the operator decides.
5. **Notion API limits that only a write would reveal.** Property creation was
   never attempted (read-only rule), so two claims stay untested: whether
   `PATCH /v1/databases/{id}` accepts a `formula` property on this
   `Notion-Version`, and whether a `status` property's options can be edited via
   the API (they cannot on several versions). Both are flagged as risks in the
   plan; the audit treats `Public URL` as advisory for this reason.
6. **Token write scope.** Reading works; whether the integration may *update*
   the database was not tested (it would be a write). Verify before step 2 of the
   migration, otherwise the `PATCH` will 403.
7. **Views and column order.** The API returns properties in creation order, not
   in the order the operator sees them, and views are not exposed by the API. So
   "the operator will see the new properties in the right view" cannot be
   verified from here — reorder the views by hand after step 2.
8. **Intent behind the `草搞` spelling.** It is the live option name and is
   hard-coded as `STATUS_DRAFT` (`myUtils/notion_posting.py:31`). Whether the
   operator wants it corrected to `草稿` is a decision, not a fact; renaming it
   without changing that constant breaks the draft path.
9. **The three `🗑️` rows** (SW `Prompts`: `🗑️ URLs`,
   `🗑️ 原始素材｜…（不公開）`, `🗑️ 📅 內容作戰計畫…`). They read as "discard / do
   not publish", but a title emoji is not a property and there is no archive
   state; the plan does not invent one — `Platforms` empty plus `Types` keeps
   them harmless.
10. **Whether NW `Category` options `Art` and `Knowledge` are obsolete.** Zero
    rows use them; dropping a select option is destructive, so they were left
    alone.
11. **Row churn during the read.** Counts are a snapshot; `last_edited_time` was
    collected but not compared across calls, so a concurrent edit by the operator
    could have changed a row between the schema read and the row read.
12. **`keyword`/`meta` on SW.** They do not exist there. Whether SW should get
    them (SEO parity) is a product decision, not a schema gap the pipeline
    requires, so the audit treats them as out of scope.

## Deviations and environment surprises

* **Python on the VPS is 3.14.4**, not 3.12 as stated in the brief. The audit
  script is written to run on both (no 3.12-only syntax at import time).
* **`~/social-auto-upload` resolves to `/home/will/social-auto-upload`** (not
  `/root/...`); `$HOME` is `/home/will`.
* **The repo was not touched**: no file created, edited or `git` command run
  inside `/home/will/social-auto-upload`. All scripts ran from
  `/tmp/sau-stage/` with `SAU_REPO_ROOT` pointing at the checkout.
* **No pytest run** (no working venv, as instructed). Validation was done by
  executing the audit against the live API and against two saved fixtures
  (see the plan, §7).
* `schema-snapshot.json` deliberately contains **no page text**: property
  definitions, option lists, per-property fill counts and the `Types` × `publish`
  cross-tab. Row titles appear only as short quotes inside the plan document
  where the argument needs one.
* The NW database title is stored as `"Nakedwill Blog\n"` (trailing newline).
  Harmless, but any comparison against the literal string will miss.

## Not staged here

The probe scripts used to read the API (`probe_schema.py`, `probe_taxonomy.py`,
`probe_settings.py`, `probe_accessor.py`) stayed in `/tmp/sau-stage/`, outside
the deliverables, because they duplicate what `scripts/audit_notion_schema.py`
does and they contain no logic the repo needs.
