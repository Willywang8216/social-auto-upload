# S6 — splitting the monolith (measured plan)

Status: **step 1-2 done** -- `sau_app/public_assets.py` and `blueprints/legal.py` extracted; the monolith is 149 routes / 9,851 lines. This file records what is
actually in `sau_backend.py` and the order in which it can leave safely.

## What is there

9,851 lines, **149 routed functions**, **1 blueprint** (`sau_legal`), app created at line 144.

Per-prefix counts below count *decorator lines*, so a route with alias
URLs (e.g. `/privacy` and `/privacy-policy.html`) is counted more than once.

| Prefix | Route decorators | Lines |
|---|---:|---:|
| `api/campaigns` | 7 | 294 |
| `oauth/meta` | 6 | 126 |
| `api/media` | 6 | 158 |
| `profiles/<id>` | 5 | 96 |
| `api/watermark-configs` | 5 | 51 |
| `api/accounts` | 5 | 180 |
| `upload/multipart` | 4 | 166 |
| `accounts/<id>` | 4 | 180 |
| `api/inbox` | 4 | 151 |
| `campaigns/<id>` | 3 | 88 |
| `jobs/targets` | 3 | 44 |
| `publish-templates/<id>` | 3 | 42 |
| `analytics/sync` | 3 | 61 |
| `privacy` / `terms` / `data-deletion` | 6 | 58 |

The long tail is ~90 single-route endpoints. There is no prefix that is large
enough to justify a slice on size alone; the split has to follow cohesion.

## Why it is not a one-PR change

Every candidate group reaches into module-level state:

- `_frontend_dist_dir`, `_frontend_public_dir`, `_frontend_index_dir()`,
  `_frontend_assets_dir()` are computed from `current_dir = dirname(__file__)`.
  A module that moves out of the repo root resolves those paths differently, so
  they must be lifted into a leaf module that takes the root explicitly — *not*
  copied.
- `_frontend_public_asset()` is used by the legal pages, the icon/robots/sitemap
  routes and the SPA shell.
- Auth, tenancy and rate limiting are installed as request hooks by
  `sau_app.extensions`, not by the routes.

## The mechanism that already exists

`wsgi.py` serves `create_app()`, not the monolith's global app. `create_app()`
builds a fresh `Flask`, **replays** the monolith's route table onto it, then
registers blueprints through `init_extensions` (`sau_health`, auth, repurpose).
`replay_routes` skips endpoints containing a dot, so a route that moves to a
blueprint is registered exactly once — by the blueprint.

That means a slice is: create `sau_app/blueprints/<name>.py`, delete the routes
from `sau_backend.py`, register the blueprint in `init_extensions`, and lower the
budget in `tests/test_monolith_budget.py`.

## Order

1. **`sau_app/public_assets.py`** — move the four path helpers plus
   `_frontend_public_asset`, taking the repo root as an argument. No behaviour
   change; unlocks steps 2–4.
2. **`blueprints/legal.py`** — privacy, terms, data-deletion (6 routes, 58 lines).
   Smallest possible proof that the mechanism works end to end.
3. **`blueprints/static_assets.py`** — `/assets/<path>`, icon, robots, sitemap,
   SPA shell.
4. **`blueprints/accounts.py`** — `api/accounts` + `accounts/<id>` (9 routes,
   360 lines). First slice with real logic; needs the auth decorators.
5. Then one prefix per PR, largest first.

Each step is one commit, gated and deployed on its own, and must lower
`ROUTE_BUDGET`/`LINE_BUDGET` in the same commit so the gain cannot be undone.

## Enforcement

`tests/test_monolith_budget.py` fails if the route count exceeds 149 or the file
exceeds 9,851 lines. New endpoints belong in a blueprint; raising a budget is a
deliberate decision, not an accident.
