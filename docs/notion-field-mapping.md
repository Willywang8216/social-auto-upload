# Notion field mapping: Nakedwill Blog / Sexualwill Blog → multi-platform fan-out

Status: proposal, nothing applied. Everything below was read from the live
databases at **2026-11-29T03:52Z** with `GET /v1/databases/{id}` and
`POST /v1/databases/{id}/query` (read) only; no property, page or database was
created, changed or deleted. Machine copy of the raw property lists:
`schema-snapshot.json`. Gap report: `scripts/audit_notion_schema.py`.

| | Nakedwill Blog (NW) | Sexualwill Blog (SW) |
|---|---|---|
| database id | `6cffcdc6586f82c79b85812a928b4286` (`6cffcdc6-586f-82c7-9b85-812a928b4286`) | `8c7fcdc6586f8294a86a01e9074e9f1d` (`8c7fcdc6-586f-8294-a86a-01e9074e9f1d`) |
| rows | 49 | 106 |
| properties | 9 | 7 |
| constant in code | `notion_posting.NW_DB_ID` (`myUtils/notion_posting.py:35`) | `notion_posting.SW_DB_ID` (`:36`) |
| blog persona / account | `nakedwill` / account 112, profile 1 (`BLOG_ACCOUNTS`, `:39`) | `sexualwill` / account 113, profile 3 |

---

## 1. Current schema (exact names, exact types)

### Nakedwill Blog — 9 properties

| property | type | options / detail | filled |
|---|---|---|---|
| `publish` | `status` | `草搞`, `完成未發佈`, `完成已發佈`; groups To-do / In progress / Complete | 49/49 |
| `Name` | `title` | the only title property | 49/49 |
| `Types` | `select` | `Prompts`, `Site Settings`, `YT trans`, `Blogs` | 49/49 |
| `Category` | `select` | `Psychology`, `outdoor adventure`, `Health`, `General Topics`, `Art`, `Exercise`, `Knowledge`, `Advocacy and Education`, `Nudist lifestyle and wellness` (Art and Knowledge unused) | 49/49 |
| `Film order` | `number` | values 1–3 and 101–111 | 14/49 |
| `Featureimg` | `files` | Notion-hosted S3 (`prod-files-secure.s3.us-west-2.amazonaws.com`) | 33/49 |
| `keyword` | `rich_text` | SEO keywords, max 91 chars observed | 21/49 |
| `meta` | `rich_text` | SEO meta, max 217 chars observed | 19/49 |
| `Created` | `created_time` | computed by Notion, not writable | 49/49 |

### Sexualwill Blog — 7 properties

| property | type | options / detail | filled |
|---|---|---|---|
| `publish` | `status` | same three options, same groups | 106/106 |
| `Name` | `title` | the only title property | 106/106 |
| `Types` | `select` | same four options | 106/106 |
| `Category` | `select` | `Fetishes`, `Sexual Health`, `Miscellaneous`, `My Sexual Explorations`, `General Topics` (all five in use) | 106/106 |
| `Film order` | `number` | 1…84, **15 fractional** (1.1–8.1), **3 duplicated integers** (9, 10, 11) | 95/106 |
| `Featureimg` | `files` | same S3 host | 66/106 |
| `Created` | `created_time` | computed | 106/106 |

SW has **no** `keyword` and **no** `meta`; the two databases are not symmetric and
any reader that assumes `keyword` exists silently gets `""` on SW.

Both databases keep their article body in **page blocks**, not in a property
(see §2), and the DB title of NW is stored with a trailing newline
(`"Nakedwill Blog\n"`) — cosmetic, but compare titles stripped.

---

## 2. Row taxonomy (all 155 rows)

### Publish status

| status | NW | SW |
|---|---|---|
| `草搞` (draft; note the typo for 草稿 — it is what the option is called) | 40 | 58 |
| `完成未發佈` (finished, unpublished — what the scheduler queries) | **0** | **0** |
| `完成已發佈` (finished, published) | 9 | 48 |

**Neither database has a single row in `完成未發佈`**, so
`tools/notion_schedule.py` finds nothing to schedule today even when the token,
the option spelling and the query all work. A green run there means "no work",
not "healthy pipeline".

### `Types` × status

| Types | NW | SW |
|---|---|---|
| `Blogs` | 17 (9 已發佈, 8 草搞) | 1 (草搞) |
| `YT trans` | 21 (all 草搞) | 79 (47 已發佈, 32 草搞) |
| `Prompts` | 8 (all 草搞) | 24 (1 已發佈, 23 草搞) |
| `Site Settings` | 3 (all 草搞) | 2 (all 草搞) |

`Prompts` and `Site Settings` are operator scaffolding (episode briefs, the
"導演台" ordering pages, the platform master list). `accessors.SKIP_TYPES`
(`tools/notion/accessors.py:228`) marks exactly these two as never publishable —
but only `scripts/index_notion_history.py:151` calls `is_publishable()`;
`tools/notion_schedule.py` never does, so a scaffolding row that reaches
`完成未發佈` **would be scheduled as a blog post**.

### `Featureimg` and `Film order`

| | NW | SW |
|---|---|---|
| `Featureimg` set | 33/49 — Blogs 17/17, YT trans 9/21, Prompts 7/8, Site Settings 0/3 | 66/106 — YT trans 46/79, Prompts 20/24, Blogs 0/1, Site Settings 0/2 |
| `Film order` set | 14/49, all `YT trans` (`🎬 Day 01/04/07` = 1,2,3; `X 直播系列 EP01–EP11` = 101–111) | 95/106 (`YT trans` 75, `Prompts` 20) |
| fractional values | 0 | 15 (`1.1 … 7.2`, `8.1`) |

The 17 NW `Blogs` rows — the rows that the blog publisher actually consumes —
have **no `Film order` at all**, so the episode guard has nothing to compare and
their publish order is decided purely by slot assignment.

### Where the article body lives

Sampled 20 pages (10 `Blogs` + 10 `YT trans` per DB), block text only:

| database / type | blocks | characters |
|---|---|---|
| NW `Blogs` | 64–111 | 21 113–45 531 |
| NW `YT trans` | 42–56 | 13 524–16 891 |
| SW `Blogs` (the single row) | 273 (incl. 8 `image` blocks) | 41 676 |
| SW `YT trans` | 49–187 | 11 302–35 406 |

No row stores its body in a property: NW `keyword` (≤91 chars) and `meta`
(≤217 chars) are SEO metadata. Consequence, measured through the live accessor:
`fetch_pending_rows()` returns `content` of **0 characters for every SW row** and
at most **28 characters for NW** (that is the `keyword` string, because
`_extract_body` at `accessors.py:214` returns the first non-empty `rich_text`).
`tools/notion_schedule.py:130` then enqueues `message=""`, and
`publish_nw_sw_blog_sync` fails at delivery with *"NW/SW Blog publish requires a
message (MDX body)"* (`myUtils/prepared_publishers.py:4588`). `fetch_page_text()`
exists (`accessors.py:171`) and the index CLI uses it
(`scripts/index_notion_history.py:159`) — the scheduler does not.

### Title shape (the only place language lives today)

| | NW | SW |
|---|---|---|
| contains CJK **and** Latin | 26 | 71 |
| Latin only | 23 | 0 |
| CJK only | 0 | 7 |
| uses fullwidth `｜` as a separator | 24 | 72 |
| uses ASCII pipe | 4 | 1 |

Prefixes such as `Blog | …` and `Intro | …` are labels, not a second language,
and four NW titles use the ASCII pipe — so "split on the bar" is not a safe
language rule.

### Other de-facto markup that has no property

Three SW `Prompts` titles start with `🗑️` (one also says `（不公開）`): the
operator is encoding "do not publish this" in the title. `Site Settings` rows
hold the real platform inventory (`nakedwill.com`, Instagram, YouTube, X, TikTok,
Pinterest, Reddit, Medium, the subreddit list, bios for family-safe vs adult
platforms). Neither signal is machine-readable.

---

## 3. What the fan-out needs vs what exists

Legend: **have** = an existing property already carries it; **new** = add a
property; **derive** = computable, must not be stored twice.

| # | Need per row | Today | Action | Why / anchor |
|---|---|---|---|---|
| 1 | stable id | `page.id` → `page_id` (`accessors.py:141`) | **have** | already the idempotency key `notion-{page_id}` and the target `notion:{page_id}` (`notion_posting.py:184-189`) |
| 2 | public URL | nothing; `page.url` is the *Notion* URL | **new** `Slug` + **derive** `Public URL` | frontmatter needs `slug`/`translationKey` (`prepared_publishers.py:4435`); `_slugify_title` (`:4233`) reduces a CJK-only title to the literal `"post"` — SW has 7 such rows |
| 3 | content language (zh/en) | nothing; titles are bilingual in 97/155 rows | **new** `Locales` | feeds `draft.locales` (`_nw_sw_blog_locales`, `:4349`); `myUtils/content_language.py` documents why title-based detection is unsound ("the title is generated in the target account's language") |
| 4 | rating (NSFW/SFW) | nothing; frontmatter hardcodes `audience: "18+"` for both brands (`:4440`) | **new** `Rating` | the fan-out must know which platforms may receive the row; the site cannot tell NW (family-safe surfaces) from SW |
| 5 | per-language title | `Name` with `｜` (24 NW / 72 SW) | **new** `Title en`, `Title zh` | `_nw_sw_blog_title_for` (`:4529`) splits `draft.title`/`Name` on `｜`; ASCII-pipe and labelled titles break it. Notion allows one `title` property, so these must be `rich_text` |
| 6 | per-language copy | body in blocks; `keyword`/`meta` are metadata | **new** `Description en`, `Description zh`; body stays in blocks | frontmatter `description` per locale (`:4684`); a `rich_text` object caps at 2 000 chars, so a 21 k–45 k body cannot live in a property |
| 7 | series identity | `Category` (a *genre*) doubles as series key (`notion_ordering.series_key`, `:47`) | **new** `Series` | three SW series share `Sexual Health` (性病防治, 房中術, 男性乳頭) and three share `General Topics`; SW already has 3 duplicate `(Category, Film order)` pairs |
| 8 | episode number | `Film order` (the operator's own source of truth) | **have**, fix the reader | `notion_ordering.film_order` (`:41-44`) returns `int(value)`: 1.1 and 1.2 both become 1, and the error message quotes the truncated number |
| 9 | thumbnail | `Featureimg` (`files`) | **have** | `ensure_thumbnail` (`notion_thumbnails.py:213`) already letterboxes it to 1280×720; the URL is signed and expires, so it must be fetched during the same read |
| 10 | media reference **or** explicit text-only | nothing | **new** `Content kind` + `Media` | all 155 rows are text; without a marker, "Media empty" cannot distinguish "text only" from "not filled in yet" |
| 11 | target platforms | nothing (`Types` only says Blogs / YT trans / scaffolding) | **new** `Platforms` (+ `Manual platforms`) | `myUtils/profiles.py:35-56` defines 21 ids; only `nw_sw_blog` (`BLOG_PLATFORM`) is wired today |
| 12 | NSFW per-platform copy (OnlyFans / Fansly / JustForFans / Patreon) | nothing | **new** `NSFW blurb` + `Platform overrides` | four separate blobs would be 90 % identical and rot; one canonical blurb plus sparse per-platform overrides stays consistent. Patreon is automated (`uploader/patreon_uploader`), the other three are manual |

### What the pipeline cannot express today, and which property fixes it

| today's symptom | root cause | fixed by |
|---|---|---|
| a Chinese-only title publishes as `content/posts/post.mdx`, overwriting the previous one | `_slugify_title` falls back to `"post"` | `Slug` |
| the second locale silently gets the first locale's title | language split is a regex over `Name` | `Title en` / `Title zh` |
| language routing has no input and defaults to "allow" | nothing declares the row's language | `Locales` |
| every Notion blog job fails with "requires a message" | body is read from properties, not blocks | code change (`fetch_page_text`) — no property needed, but `Content kind` must not claim the body is in a property |
| an NSFW row can be routed to a family-safe account | no rating | `Rating` |
| two unrelated SW series raise `EpisodeOrderError` on each other | series key is `Category` | `Series` |
| 1.1 and 1.2 are indistinguishable to the guard | `int()` truncation | code change + existing `Film order` |
| a `Prompts` row can be scheduled as an article | only `Types` gates, and the scheduler never calls `is_publishable` | `Platforms` (empty = never publish) |
| a row cannot be sent to two platforms with different copy | no per-platform target, no override copy | `Platforms`, `Manual platforms`, `NSFW blurb`, `Platform overrides` |
| "no media" and "media not entered yet" look identical | no marker | `Content kind` |

---

## 4. The properties to add

Notion has **no per-property default value** for these types (only a `status`
property has a default option), so the "default" column is the value the
backfill in §5 step 3 should write — not something the API can set. Creating them
does not touch a single existing option or value.

### Core (required by the scheduler and the blog publisher)

| property | type | default / backfill | why |
|---|---|---|---|
| `Slug` | `rich_text` | transliterated ASCII slug; unique per DB | replaces `_slugify_title` guessing; becomes `slug` + `translationKey` |
| `Locales` | `multi_select` (`en`, `zh`) | derived from the title script (see §5 step 3) | becomes `draft.locales`; `en` is the publisher's fallback |
| `Rating` | `select` (`SFW`, `NSFW`) | NW rows `SFW`, SW rows `NSFW`, then review | gates which accounts/platforms may receive the row |
| `Title en` | `rich_text` | the Latin half of `Name`, else empty | per-locale title; `Name` stays the operator's working title |
| `Title zh` | `rich_text` | the CJK half of `Name`, else empty | same |
| `Series` | `select`, options created on first use | one of the series named in the 導演台 pages | series identity; unblocks a correct episode guard |
| `Content kind` | `select` (`Text only`, `Video`, `Images`, `Carousel`) | `Text only` for all 155 rows | explicit text-only marker |
| `Platforms` | `multi_select` (the 21 `SUPPORTED_PLATFORMS` ids) | `nw_sw_blog` for `Blogs` rows; empty elsewhere until decided | automation targets; **empty = never schedule** |
| `Description en` | `rich_text` (≤ 400 chars recommended) | empty; write per row | frontmatter/meta description per locale |
| `Description zh` | `rich_text` | empty | same |

### Extended (needed for the full fan-out)

| property | type | default | why |
|---|---|---|---|
| `Media` | `files` | empty (all rows are `Text only`) | video/image reference for `Video`/`Images`/`Carousel` rows |
| `Manual platforms` | `multi_select` (`OnlyFans`, `Fansly`, `JustForFans`) | empty | platforms with no uploader: they must be listed, never enqueued |
| `NSFW blurb` | `rich_text` | empty; required when `Rating = NSFW` and `Manual platforms` is set | one canonical adult description |
| `Platform overrides` | `rich_text` | empty | only where one platform needs different wording, `OF: …` / `Fansly: …` paragraphs |
| `Tags` | `multi_select` | seeded from `keyword` where present | frontmatter `tags` currently comes from account config (`:4606`) |
| `Public URL` | `formula` | **derived, do not store** | `Slug` + the site domain; advisory in the audit because the API may refuse to create formulas |

Deliberately **not** added:

* an `Episode` number — `Film order` already is that, and the 導演台 pages say
  "要改順序就改 Film order"; a second number would drift;
* a `Language` `select` — `Locales` covers it and a `zh+en` option would make the
  publisher guess again;
* an `Is published` checkbox — `publish` already carries that state;
* four per-platform description fields — see `NSFW blurb`.

### API payloads (not executed)

`PATCH /v1/databases/{id}` with `Notion-Version: 2022-06-28`. Run once per
database; the only difference is the `Public URL` domain.

```json
{
  "properties": {
    "Slug": { "rich_text": {} },
    "Locales": { "multi_select": { "options": [
      { "name": "en", "color": "blue" },
      { "name": "zh", "color": "red" }
    ] } },
    "Rating": { "select": { "options": [
      { "name": "SFW", "color": "green" },
      { "name": "NSFW", "color": "red" }
    ] } },
    "Title en": { "rich_text": {} },
    "Title zh": { "rich_text": {} },
    "Description en": { "rich_text": {} },
    "Description zh": { "rich_text": {} },
    "Series": { "select": { "options": [] } },
    "Content kind": { "select": { "options": [
      { "name": "Text only", "color": "gray" },
      { "name": "Video", "color": "purple" },
      { "name": "Images", "color": "orange" },
      { "name": "Carousel", "color": "yellow" }
    ] } },
    "Platforms": { "multi_select": { "options": [
      { "name": "nw_sw_blog", "color": "blue" },
      { "name": "youtube", "color": "red" },
      { "name": "instagram", "color": "pink" },
      { "name": "facebook", "color": "blue" },
      { "name": "threads", "color": "gray" },
      { "name": "twitter", "color": "default" },
      { "name": "bluesky", "color": "blue" },
      { "name": "tiktok", "color": "default" },
      { "name": "reddit", "color": "orange" },
      { "name": "medium", "color": "default" },
      { "name": "substack", "color": "orange" },
      { "name": "patreon", "color": "red" },
      { "name": "telegram", "color": "blue" },
      { "name": "discord", "color": "purple" },
      { "name": "douyin", "color": "default" },
      { "name": "kuaishou", "color": "orange" },
      { "name": "xiaohongshu", "color": "red" },
      { "name": "tencent", "color": "blue" },
      { "name": "bilibili", "color": "blue" },
      { "name": "baijiahao", "color": "default" },
      { "name": "teaching_blog", "color": "gray" }
    ] } },
    "Media": { "files": {} },
    "Manual platforms": { "multi_select": { "options": [
      { "name": "OnlyFans", "color": "blue" },
      { "name": "Fansly", "color": "purple" },
      { "name": "JustForFans", "color": "orange" }
    ] } },
    "NSFW blurb": { "rich_text": {} },
    "Platform overrides": { "rich_text": {} },
    "Tags": { "multi_select": { "options": [] } },
    "Public URL": { "formula": { "expression": "if(empty(prop(\"Slug\")), \"\", concat(\"https://nakedwill.com/posts/\", prop(\"Slug\")))" } }
  }
}
```

For SW use `https://sexualwill.com/posts/` in the formula. `if(empty(…))` can be
rewritten as `if(prop("Slug") == "", …)` if the workspace rejects `empty()`.
If the API refuses to create a `formula` property (it has been refused in some
versions), create `Public URL` in the UI — the audit treats it as advisory.

---

## 5. Migration, in order

1. **Snapshot and baseline.** `python3 scripts/audit_notion_schema.py --rows`
   (expect exit 2, 22 gaps) and keep `schema-snapshot.json`. Do this before any
   edit so a regression is visible.
2. **Add the properties** from §4 in one `PATCH` per database. Nothing is
   renamed, no option is removed, no page is touched. `publish`, `Types`,
   `Category`, `Film order`, `Featureimg` and `Name` keep their exact names and
   types — see §6.
3. **Backfill, database by database** (no code change needed for any of these):
   * `Locales` — title has CJK and Latin → `en` + `zh`; CJK only → `zh`; else
     `en`. Live split today: NW 26 / 0 / 23 (zh+en / zh / en), SW 71 / 7 / 28.
   * `Rating` — every SW row `NSFW`, every NW row `SFW`, then review the NW rows
     about sex (e.g. "兩個人的新嗜好：從「為什麼同志活動總跟性有關」…").
   * `Content kind` — `Text only` for all 155 rows. The only other asset today is
     `Featureimg`, an image, which stays the thumbnail.
   * `Series` — from the two 導演台 pages: NW `Reaction Week`, `X 直播系列`,
     `生育選擇`; SW `遊行裸露`, `Reaction Week`, `性病防治`, `開放關係`, `房中術`,
     `性、快感與權力`, `男性乳頭`, `INSIDE`, `CNC`, `Circumcision`. Leave a
     standalone piece empty. **Do not leave a numbered row empty**: SW rows
     `Ep.09/10/11` belong to a series whose name only the operator knows, and
     until it is set they still collide with `性病防治 Ep.01/02` at
     `Film order` 10 and 11.
   * `Slug` — ASCII slug per row; required before the gate in step 5 is enabled.
   * `Platforms` — `nw_sw_blog` for the 18 `Blogs` rows; decide separately
     whether `YT trans` transcripts also belong on the blog (they are already
     published on YouTube — leaving them empty keeps today's behaviour).
   * `Title en`/`Title zh`, `Description en`/`Description zh` — semi-automatic:
     split `Name` on `｜`, assign by script, then hand-finish. Do not split on
     the ASCII pipe (`Blog | …`, `Intro | …`) — that label would become a title.
4. **Code changes** (separate commits, shipped after step 2 so the properties
   exist):
   * `tools/notion/accessors.py` — read the new properties in `_extract_fields`;
     return `film_order` as `float` (drop `int()`); stop letting `_extract_body`
     return `keyword`.
   * `tools/notion_schedule.py` — build the body with `fetch_page_text()`
     instead of `row["content"]`; skip rows with empty `Platforms`; also call
     `is_publishable()` until the gate is live.
   * `myUtils/notion_ordering.py` — `series_key` returns `Series` (fall back to
     `Category` while the backfill is incomplete); `film_order` returns `float`.
   * `myUtils/notion_posting.py` — `build_job_spec` payload gains
     `locales`, `slug`, `rating`, `description` per locale (the publisher already
     reads `payload.draft.*`).
5. **Turn on the gate.** Only rows with a non-empty `Platforms` and
   `publish = 完成未發佈` are scheduled. `Types` then only filters reports; a
   renamed `Prompts` option can no longer make scaffolding publishable.
6. **Enforce.** Run `scripts/audit_notion_schema.py` in the pre-deploy check; a
   missing property or option exits 2 and blocks the deploy. Add a row-level
   check (`--rows`) to the daily job so a `Platforms` value on a `Site Settings`
   row is caught within a day.

---

## 6. Risks

1. **Renaming a `publish` option breaks the scheduler silently.**
   `FINISHED_UNPUBLISHED = "完成未發佈"` / `FINISHED_PUBLISHED = "完成已發佈"`
   (`accessors.py:35-36`) are compared exactly (`:124-129`, `:163-167`). A rename
   returns *zero rows with no error*. `草搞` — a misspelling of `草稿` — is also
   matched exactly as `STATUS_DRAFT` (`notion_posting.py:31`); fixing the typo
   requires changing that constant in the same deploy.
2. **`publish` is a `status` property, not a `select`.** The accessor discovers
   the type and adapts (`:92-108`), and `草搞`/`完成未發佈`/`完成已發佈` map to the
   To-do / In progress / Complete groups. Converting it to `select` keeps the
   strings but loses the groups; adding a status *option* through the API is not
   supported on every API version — do option edits in the UI.
3. **`Types` is matched by value, lowercased** (`SKIP_TYPES = {"prompts",
   "site settings"}`, `accessors.py:228`, compared at `:282`). Renaming
   `Prompts` → `Prompt` un-skips 32 rows (8 NW + 24 SW). And because
   `tools/notion_schedule.py` never calls `is_publishable()`, nothing stops them
   from being published as articles today. `Platforms` (step 5) is the fix; until
   then the risk is live.
4. **`Category` must stay `select`/`status`.** `_select_name` (`:235-239`)
   returns `""` for `multi_select`, so converting `Category` to multi-select
   empties every row's category — which is also the current series key and the
   frontmatter `category`.
5. **`int()` truncation of `Film order`.** `notion_ordering.film_order`
   (`:41-44`) does `int(value)`; SW has 15 fractional values, so 1.1 and 1.2
   compare equal and `EpisodeOrderError` quotes 7 for 7.2. `next_publishable`
   (`:88`) can therefore emit `.2` before `.1` when input order is arbitrary.
6. **`Category` as the series key produces false conflicts.** Three SW series
   share `Sexual Health`, three share `General Topics`, and SW already carries
   duplicate `(Category, Film order)` pairs at 9, 10 and 11: `assert_chronological`
   (`:58`) will raise *"episode 10 would publish before episode 11"* for two
   unrelated series scheduled in one batch, and the operator sees an error about
   a conflict that does not exist.
7. **Bilingual splitting on `｜` / a standalone `---`.** `_nw_sw_blog_localized_parts`
   (`:4450`) and `_nw_sw_blog_lang_sections` (`:4371`) treat a bar or a
   horizontal rule as a language boundary. `Blog | …` (NW), ASCII-pipe titles
   and a body whose first `---` is frontmatter produce a wrong or empty locale.
   Per-language properties remove the guess, but only once populated **and** the
   publisher prefers them over the split (step 4).
8. **`rich_text` is not a body store.** A Notion text object caps at 2 000
   characters; NW bodies are 21 k–45 k. Keep the long copy in blocks (one page
   per row, language sections separated by a standalone `---`), and put only the
   short description in a property. Two per-locale child pages are the
   alternative if the single-page convention gets too fragile.
9. **`Featureimg` URLs expire.** 33 NW and 66 SW rows point at
   `prod-files-secure.s3.us-west-2.amazonaws.com`, a signed URL. Anything that
   caches it — including the publish database — will hold a 404 within hours;
   `ensure_thumbnail` (`:213`) fetches and letterboxes it during the read, which
   is the pattern to keep.
10. **New select options are created by typo.** Setting `NSFW ` or `zh-Hant`
    via the API creates a *new* option instead of failing. That is why the audit
    checks option membership and not just property names.
11. **Changing a property's type destroys its values.** Notion drops data when a
    `rich_text` becomes a `number`, etc. `Slug` must stay `rich_text` (a
    `unique_id` conversion would discard the backfilled slugs), and the new
    properties must be added, never converted.
12. **NW/SW asymmetry.** `keyword`/`meta` exist only in NW. Any new reader that
    iterates "all `rich_text` properties" gets SW rows with no body at all —
    which is exactly the `_extract_body` bug in §2.

---

## 7. Audit script

`scripts/audit_notion_schema.py` — read-only, reuses
`tools.notion.accessors.NotionAccessor` for transport and the same constant
strings the scheduler uses (`FINISHED_UNPUBLISHED`, `FINISHED_PUBLISHED`,
`SKIP_TYPES`, `BLOG_PLATFORM`), so a gap it reports is a gap the pipeline hits.

```
python3 scripts/audit_notion_schema.py            # schema table, both databases
python3 scripts/audit_notion_schema.py --rows     # + row counts, gates, page bodies
python3 scripts/audit_notion_schema.py --from-json schema-snapshot.json
python3 scripts/audit_notion_schema.py --quiet    # summary only
```

Exit codes: `0` every required property/option present, `2` gaps, `1` error (no
token, network, unknown database, unreadable snapshot). `WARN` findings never
change the exit code: `Public URL` (a formula), `Tags`, `Manual platforms`,
`NSFW blurb`, `Platform overrides` apply to a subset of rows only.

Live output at the time of writing: 12 property checks OK, **22 gaps**, 10
warnings (`nw` and `sw` identical apart from titles).

`--rows` additionally reports, per database: rows by `publish`, rows by `Types`,
`Featureimg`/`Film order` coverage, fractional `Film order`, duplicate
`(Series, Film order)` pairs, numbered rows without `Series`, scaffolding rows
that carry a platform, pending rows missing a job field, and (bounded) whether a
pending row's page body actually has text blocks.

---

## 8. Open questions

See `NOTES.md`. The three that block step 5:

1. the public URL pattern per site (`/posts/<slug>` is assumed, not verified);
2. the series name for the SW rows numbered `Ep.08`–`Ep.11`;
3. whether `YT trans` transcripts should also publish to the blog.
