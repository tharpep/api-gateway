# CLAUDE.md

This file provides guidance to Claude Code (claude.ai/code) when working with code in this repository.

## Project Overview

Personal API gateway built with **FastAPI** (Python 3.11+) that provides a unified interface for multiple external services. Part of a larger personal AI ecosystem — see [sazed](https://github.com/tharpep/sazed) for the full picture and `docs/architecture.md` for a diagram of the core routers.

Managed with **Poetry**. A push to `main` deploys it to the homelab (`.github/workflows/deploy-homelab.yml`).

## Commands

```bash
# Install dependencies
poetry install

# Run dev server (hot reload)
poetry run uvicorn app.main:app --reload

# Lint
ruff check app/

# Format
ruff format app/
```

Tests: `poetry run pytest -q`. `tests/test_mcp_tools.py` pins the MCP tool names and annotations, so adding or renaming a tool means editing it. `tests/test_card_contract.py` checks every tool that draws a card against `tests/card_schemas.json`, a copy of sazed-frontend's `src/cards/card-schemas.json`; copy it over whenever the frontend regenerates it. CI diffs it against sazed-frontend `main` and fails on a difference (skipped with a warning when the fetch fails).

## Architecture

**Entry point:** `app/main.py` — creates FastAPI app, registers middleware (CORS, rate limiting), runs DB migrations and opens the database pool on startup via lifespan, and mounts all routers with optional API key auth via `Depends(verify_api_key)`.

**Configuration:** `app/config.py` — single `Settings` class using pydantic-settings, loads from `.env` file. All env vars have empty-string defaults so the app starts without them. Accessed via the `settings` singleton.

**Authentication:** `app/dependencies.py` — `verify_api_key()` accepts `X-API-Key` header or `Authorization: Bearer` token. Auth is **disabled** when `API_KEY` env var is empty (local dev mode), except on the MCP mount, which answers 503 until a key is set. Applied as a dependency on all routers except `/health`.

**Database:** `app/db.py` holds the one asyncpg pool. A route calls `get_pool()`, which answers 503 when `DATABASE_URL` is empty. Code that must carry on without a database calls `find_pool()`, which returns `None`. `row()` turns a record into JSON-ready values.

### Migrations (`app/migrations/`)

Forward-only numbered SQL migrations. Files named `NNN_name.sql` are applied in order on app startup (via the FastAPI lifespan in `main.py`) inside a transaction, under an advisory lock so instances starting together don't race. A `gateway_schema_migrations(version, name, applied_at)` table tracks what's been run. It is the gateway's own because the gateway once shared a database with Sazed, whose `schema_migrations` made gateway versions look applied. Every migration must be safe to replay (`IF NOT EXISTS`, guarded renames), because databases that ran 001-004 under the old tracker run them once more. A failure stops startup, and the deploy then goes back to the previous commit. To add a new change, drop the next numbered SQL file in this directory.

### AI Provider System (`app/providers/`)

Abstract `BaseProvider` in `base.py` defines the interface: `chat()`, `chat_stream()`, `get_models()`, `supports_model()`. Request/response models are OpenAI-compatible (defined as Pydantic models in the same file).

Two implementations:
- `anthropic.py` — Direct Anthropic API client; converts OpenAI message format to Anthropic format
- `openrouter.py` — Proxies to OpenRouter; routes models by prefix (`openai/`, `deepseek/`, `google/`, etc.)

`app/routers/ai.py` lazily initializes provider singletons, selects provider based on model name, and exposes OpenAI-compatible endpoints. Rate limited to 60 req/min via slowapi.

### Google OAuth (`app/auth/google.py`, `app/auth/token_manager.py`)

`google.py` is a stateless OAuth helper (exchange/refresh/expiry-check). `token_manager.py` holds the one shared access-token cache and refresh lock — all Google-backed routers use the same refresh token (see `ALL_SCOPES`), so they use `token_manager.get_access_token()` / `token_manager.google_request(client, method, url, ...)` instead of keeping their own per-router cache. Initial refresh token obtained via `get_google_token.py` utility script.

### Routers (`app/routers/`)

Each router is a FastAPI `APIRouter`. Auth applied as a dependency on all except `health`.

**Fully implemented:**

- `health.py` — `GET /health` and `GET /health/integrations` (both public)
- `notify.py` — Pushover. `POST /notify` (title, message, url, url_title, ttl, `subjects`, `level`, `buzz_id`; optional `document` and base64 image) and `POST /notify/file` (multipart). Sazed is asked first (`app/buzzes.py`) unless `buzz_id` is given (sent once an hour): waiting or held sends nothing and says so in `state`; no answer sends anyway; a failed send Sazed takes over is waiting; buzzed sends an http(s) link via `/api/buzzes/<id>/go`. A known `kind` takes priority, ttl, label and link (`refs` ids: `job`, `card`, `automation`, `dispatch`, `service`, or a `url`) from its rule in `app/notices.py`; `asked`, unknown and missing kinds keep the caller's. A bad ref, a url over 512 characters or a ttl under 1 loses only itself. Documents, other files and asked-about images are stored in `phone_items` (migration 004, kept 30 days) behind `GET /notify/items/{id}` and `/items/{id}/file`; images up to 5 MB ride along as the attachment. Non-image files are always served as downloads, so uploaded HTML/SVG can't run script on this origin.
- `ai.py` — OpenAI-compatible LLM proxy (`/ai/v1/chat/completions`, `/ai/v1/chat/completions/stream`, `/ai/v1/models`)
- `calendar.py` — Google Calendar full CRUD:
  - `GET /calendar/today`, `GET /calendar/events`, `GET /calendar/availability`
  - `POST /calendar/events`, `PATCH /calendar/events/{id}`, `DELETE /calendar/events/{id}`
- `tasks.py` — Google Tasks full CRUD:
  - `GET /tasks/lists`, `GET /tasks/lists/{list_id}/tasks` (502 when Google refuses)
  - `POST /tasks/lists/{list_id}/tasks`, `PATCH /tasks/lists/{list_id}/tasks/{task_id}`, `DELETE /tasks/lists/{list_id}/tasks/{task_id}`
- `email.py` — Gmail read + draft:
  - `GET /email/recent`, `GET /email/unread`, `GET /email/search`, `GET /email/messages/{id}`
  - `POST /email/draft`
  - **Missing:** `POST /email/send`, `POST /email/reply/{id}`
- `storage.py` — Google Drive KB subfolders, discovered dynamically from folders directly under "Knowledge Base" (no hardcoded list — dropping a new Drive folder there makes it a category with no code change):
  - `GET /storage/files` — list files; optional `?category=` filter (case-insensitive match against subfolder names), each file includes `category` field
  - `GET /storage/files/{file_id}/content` — download file content
  - Folder IDs are cached indefinitely; the subfolder list is cached for 5 minutes.
- `kb.py` — proxy to the knowledge-base service (requires `KB_SERVICE_URL`; optional `KB_SERVICE_KEY`):
  - `POST /kb/search` — hybrid KB search
  - `POST /kb/ingest/file` (multipart upload), `POST /kb/ingest/text`, `POST /kb/ingest/url` — add content (Drive sync was removed 2026-10-18)
  - `GET /kb/sources` — list sources, newest first; `GET /kb/sources/{file_id}/content` — full text; `GET /kb/sources/{file_id}/export?format=md|txt` — download as a file (the proxy passes Content-Disposition through)
  - `GET /kb/index`, `GET /kb/files`, `GET /kb/stats`
  - `DELETE /kb/files/{file_id}` — remove a source and its stored text
  - `DELETE /kb` — clear entire KB index
- `search.py` — sources and page text:
  - `POST /search/find` (`{query, kind, max_results, since, sites}`) — `kind` is `papers` (OpenAlex, no key), `docs` (Tavily limited to `DOCS_SITES`, or to `sites`), `news` (the multi-search aggregate, the only kind `since` narrows) or `web` (Tavily). One result shape; an upstream failure is a 502 or 504 that names the source.
  - `POST /search/web`, `POST /search/web/fetch` — raw Tavily search and extraction. Extraction refuses anything but a public http or https address (`page_opener.require_public`), and its copy of a page can be weeks old.
  - `read` is what the MCP tool `read_page` uses: it opens the page directly through `page_opener`, and asks Tavily only when the site blocks it or shows almost no text. `copy` says `live` or `stored`.
- `journal.py` — daily contributions log backed by Postgres `journal_entries`. Two-level taxonomy: `category` (`career` | `personal`, defaults to `career`) and `subcategory` (free-form, e.g. `eli-lilly`). Schema is owned by `app/migrations/`.
  - `GET /journal/entries` — list with filters `category`, `subcategory`, `tag`, `q` (ILIKE on title+body), `start_date`, `end_date`, `limit`, `cursor`. Returns `{entries, next_cursor}`. `project=` accepted as deprecated alias for `subcategory`.
  - `GET /journal/entries/{id}`, `POST /journal/entries`, `PATCH /journal/entries/{id}`, `DELETE /journal/entries/{id}`
  - `GET /journal/categories` — fixed list `['career', 'personal']`
  - `GET /journal/subcategories?category=` — distinct subcategory names
  - `GET /journal/projects` — deprecated alias for `/subcategories`, kept for one release
  - `GET /journal/summary` — entries grouped by date with stats; takes `category`, `subcategory`, `period` (`week` | `month` | `last_week` | `last_month`), or explicit date range
  - `GET /journal/export` — markdown or plain text export with the same filters as `/summary`

- `finance.py` — accounts, balance snapshots, recurring charges, dated dues, recurring income and dated money in, on tables from migrations 005 and 006 (`app/finance/store.py` holds every query; `figures.py` and `schedule.py` hold the pure functions).
  - `GET /finance/overview?days=30` — active accounts with their current figure and `history` (the value on each of the latest 12 snapshot dates, oldest first, for the row's sparkline; every account view carries it), net worth and its weekly series, upcoming dues and this month's money line.
  - `GET|POST /finance/accounts`, `GET|PATCH|DELETE /finance/accounts/{id}` — a delete sets `active` false. The detail adds the snapshot trail, the figure history, the next 60 days of dues and the account's charges.
  - `POST /finance/accounts/{id}/snapshots` adds a balance figure; `POST /finance/snapshots/{id}/correct` replaces a wrong one. No route edits or deletes a snapshot.
  - `GET|POST /finance/charges`, `PATCH|DELETE /finance/charges/{id}` — recurring charges (kind `subscription`, `bill` or `loan`). A price change updates the charge's future scheduled dues; a schedule change or a deactivation deletes them, and the next listing makes them again.
  - `GET|POST /finance/dues`, `GET|PATCH|DELETE /finance/dues/{id}` — every listing first makes the missing due instances of each active charge. A due that follows a charge cannot be deleted (409).
  - `GET|POST /finance/income`, `PATCH|DELETE /finance/income/{id}` — the recurring sources. `GET|POST /finance/money-in` and `DELETE /finance/money-in/{id}` — dated money in, by `?month=YYYY-MM`.
  - `GET /finance/upcoming` keeps the shape the chat FinanceWidget and the `get_upcoming_bills` tool read; `?unpriced=true` adds dues with no amount as `amount: null`. `GET /finance/summary` totals the monthly income and charges.
  - Snapshots are append-only. An account's current figure is its latest `as_of`, and Pryce's `entry` or `edit` wins a tie. A correction rejects the wrong snapshot and adds an `edit` snapshot, so the wrong figure leaves net worth too. The snapshot source kinds are `entry`, `edit`, `screenshot`, `statement_email`, `due_email`, `balance_email` and `plaid`, the last for a figure Claude read from an account linked through Plaid.
  - The `subscriptions` and `budget` tables stay in the database untouched. No route reads or writes them.
  - Real accounts are entered through the API after deploy. They are never committed, because the repo is public.

- `links.py` — `POST /links/open` (`{url, picture}`) opens a web address through `app/page_opener.py` and answers with `state` (`ok`, `missing`, `blocked`, `not_allowed`), `title`, `line`, `words` and a base64 `picture`. Every hop connects only to a public address it looked up itself. A blocked page goes to Tavily's reader, except one that asked for a sign-in or whose name could not be looked up. A 404, a 410 or an unknown site name is `missing`; every other failure is `blocked`. `POST /links/check` (`{urls}`, at most 200) says which of many addresses are `missing` within 20 seconds. It reads no page, so a robot check or sign-in page that answers 200 is `ok`. It never asks Tavily, and gives `leads_to` for a Google grounding redirect address.
- `vault.py` — capture, list, read, rewrite and discard notes, and store and read their images, through the vault service (`VAULT_URL`; reads use `VAULT_API_KEY`; Sazed's filing and unfiling use `VAULT_SAZED_KEY`).
  - `POST /vault/capture` — writes a note into the vault's `inbox/`; needs `VAULT_CAPTURE_KEY`, a separate key from `VAULT_API_KEY`. An optional `capture_id` (8-64 of `A-Za-z0-9-`, sent to the service only when set) makes a retry safe: a repeated id returns the first note instead of writing another. An optional `back_on` (`YYYY-MM-DD`, sent only when set) is the day the note comes back.
  - `GET /vault/notes` — list notes, each with its `images` paths and `image_text` (the text Sazed read in them, or null); filters `folder` (`inbox` | `notes` | `claude`, repeatable), `q`, `limit`, `offset`, `topic` (at most 40 characters; sent to the service only when not empty, so an older notes service still answers), `pinned` and `back` (default false; each sent as true only when set, for the same reason; `back` keeps notes with a return date), `full` (default false; when set, each note also carries its `version` and whole `body`), `meaning` (default false; when set with `q`, the KB service is asked for notes close in meaning, and the service puts them after the exact phrase and before notes that only share words, each marked `near`; when none is close, only notes with every word come back). A KB service that is off, slow or down leaves the search to words alone.
  - `GET /vault/note?path=` — read one note with its version, `images` paths and `image_text` (`VAULT_API_KEY`).
  - `POST /vault/attachments` — body `{capture_id, n, data}` (base64, at most 7,000,000 characters); stores one capture image through the `attach` verb and answers 201 with its `path`, `type` and `bytes`. A repeated `capture_id` and `n` returns the first file. Needs `VAULT_CAPTURE_KEY`.
  - `GET /vault/attachment?path=` — one stored image's bytes with the service's type, `nosniff`, and `private, max-age=31536000, immutable` caching (`VAULT_API_KEY`). An optional `w` (180 or 1080, any other value a 422) asks for a WebP copy sized for a note card, made and cached by the service; it is sent as `width` only when set. A path outside `attachments/<yyyy-mm>/<capture_id>-<n>.<webp|jpg|png>` is a 422; a missing image is a 404 with `no-store`.
  - `PUT /vault/note` — body `{path, content, version}`; replaces the note if `version` still matches, else 409 with the service's `conflict` text; needs `VAULT_CAPTURE_KEY`.
  - `DELETE /vault/note?path=` — discard a note; needs `VAULT_CAPTURE_KEY`.
  - `GET /vault/topics` — list the topics notes are filed under (`VAULT_API_KEY`).
  - `POST /vault/file` — body `{path, topic, reason, kind, filer, image_text}`; files a note under a topic through the `file_under` verb. `image_text` (at most 4,000 characters) is the text Sazed read in the note's images; it is sent to the service only when not empty. Sazed calls it, so it sends `VAULT_SAZED_KEY` when that is set and `VAULT_API_KEY` otherwise.
  - `POST /vault/unfile` — body `{path, version}`; undoes a filing through the `unfile` verb, back to the inbox. Sazed's route: it needs `VAULT_SAZED_KEY` and answers 503 without it, never falling back to `VAULT_API_KEY`. A vault 409 or 403 passes through with its reason.
  - `GET /vault/links/due` and `POST /vault/links` — the saved links that need opening (`VAULT_API_KEY`), and what opening one found (Sazed's route: `VAULT_SAZED_KEY`, or `VAULT_API_KEY` while that is unset, as `/vault/file` does). Pictures of links are served by `GET /vault/attachment`.
  - `POST /vault/move` — body `{path, topic}`; moves a note to a topic through the `move_to` verb. The console calls it for the human, so it needs `VAULT_CAPTURE_KEY`.
  - `POST /vault/merge` — body `{paths, versions, title, keep_originals}` (2 to 200 paths); merges the notes through the `merge` verb and answers with the merged note's `path` and `version`. A changed note is a 409, a merge that would lose text a 400. Needs `VAULT_CAPTURE_KEY`.
  - `POST /vault/unmerge` — body `{path, version}`; undoes the latest merge through the `unmerge` verb. Needs `VAULT_CAPTURE_KEY`.
  - `POST /vault/mark` — body `{path, pinned, list, back_on}`; sets the marks given through the `mark` verb. `pinned` and `list` are strict bools, `back_on` is a date or `""` to clear it, and an absent mark is not sent. The console calls it for the human, so it needs `VAULT_CAPTURE_KEY`.
  - Capture, rewrite, discard, file, unfile, move, merge, unmerge, mark and the image routes are REST-only: no MCP tool wraps them, so no agent tool can change a note in the vault's `inbox/` or `notes/`.

- `atlas.py` — Atlas, the public map of tools, starters and references, read from GitHub through `app/atlas_index.py` with a 300-second cache. An unreachable or malformed index is a 502.
  - `GET /atlas/index` — `llms.txt` as plain text, for prompts
  - `GET /atlas/search` — `query`, `tag`, `kind`, `limit`, `offset`; answers what the MCP `atlas_search` tool answers

- `homelab.py` — Proxmox host and container status plus power actions (requires `PROXMOX_HOST`, `PROXMOX_READ_TOKEN`; actions need `PROXMOX_POWER_TOKEN`; `PROXMOX_CA_CERT` points at `pve-root-ca.pem`). Uses its own httpx client because Proxmox has its own CA. Which containers can be started/restarted is decided by the power token's Proxmox ACLs, not by this service; a Proxmox 403 is returned as 403.
  - `GET /homelab/host` — CPU, memory, root disk, uptime, storage pools
  - `GET /homelab/storage` — where disk space goes (`app/homelab_storage.py`): free space per Proxmox pool; "free for media" = the pool behind the `MEDIA_VMID` container's `MEDIA_MOUNT` (df inside a container shows its thin volume, not the shared pool, so it overstates); series/movie counts and sizes from Sonarr/Radarr; torrent count and size from qBittorrent, plus the count and size of finished ones Sonarr/Radarr never imported (history by `downloadId`); each container's root disk. Never titles or torrent names (Pryce's choice: what he watches stays off the console and out of MCP). Each source (`SONARR_URL`/`_API_KEY`, `RADARR_URL`/`_API_KEY`, `QBITTORRENT_URL`) is optional and fails independently into `errors`. qBittorrent has no key: its WebUI auth-bypass whitelist includes this service's host address (DHCP, so it can change).
  - `GET /homelab/containers` — all LXC containers with status and usage
  - `GET /homelab/containers/{vmid}` — status, key config, recent start/stop/reboot history
  - `POST /homelab/containers/{vmid}/restart`, `POST /homelab/containers/{vmid}/start`

### Service registry + health poller (`registry/services.yaml`, `app/registry.py`, `app/service_health.py`, `app/routers/services.py`)

Hybrid by design: service **definitions** live in `registry/services.yaml` (git; field docs in the file header), and **runtime state** lives in Postgres (`service_state`, `service_events`, migration 003). `app/registry.py` validates the YAML and re-reads it when its mtime changes, keeping the last good version if an edit is invalid. `app/service_health.py` polls every `HEALTH_POLL_SECONDS` (default 60), only where `PROXMOX_HOST` is set. Check types are http, tcp, container and proxmox_host, with one Proxmox container snapshot per cycle. Latest results are held in memory, so the endpoints keep working when Postgres is down. Down needs 2 consecutive failures; up needs 1 success. Transitions are written to `service_events`.
  - `GET /homelab/services?group=` — definitions + `live` (in-memory) + `state` (DB; null if unavailable) + up/down summary
  - `GET /homelab/services/{id}` — plus recent up/down events
  - `PATCH /homelab/services/{id}/state` — `{maintenance_minutes (0 ends), muted, notes}`; omitted fields unchanged

To add a service: add an entry to `registry/services.yaml` and deploy. Never rename an `id`, because state rows hang off it.

**Private services:** this repo is public, so services Pryce doesn't want named live in a second file on the gateway's host (`REGISTRY_PRIVATE_PATH`), outside git. Same fields; its entries are merged in with `private: true` (re-read on change like the main file; a missing file logs a warning and loads the public registry alone). The console hides private services on Home and the Homelab page until Pryce reveals them, and the map's "N services" label doesn't count them.

### Architecture map (`registry/map.yaml`, `app/arch_map.py`)

The console's Homelab Map view is drawn from `registry/map.yaml`. It's pure data: grid layout (columns, rows), nodes (which registry services and integrations roll up into each dot), and edges with Activity `signals` that light them up. Change the map by editing the file; it's re-read on change, and a bad edit keeps the last good version.

`GET /homelab/map` returns it with live health per node (the poller's results plus console state: down beats maintenance beats up), container stats, and integration status for external nodes. Integration status only means "configured", not "reachable". Any active registry service no node covers is added as a dashed "not on the map yet" box in `unplaced_col`, so the map can't silently miss a service.

`GET /homelab/map/public` is the public-safe version Sazed publishes to the portfolio.
- It keeps only placed nodes with `public` true (default) and lines between them.
- Per node: label, subtitle (`public_sub`, or the subtitle minus `CT nnn`), `about`, kind, position, status, and service counts. Also overall 7-day uptime from `service_events` (`service_health.uptime_percent`).
- Never included: service ids, containers, hosts, IPs or URLs. The media apps node is `public: false`.

### Alerts (`app/alerts.py`)

Deterministic Pushover alerts run at the end of each poll cycle (so homelab only), through `notify.send_notice` and the kinds in `app/notices.py`; Sazed is asked once about each. Outages: confirmed down/up transitions, one message per cycle; muted or in-maintenance services are skipped; down is `service_down` (HIGH) unless every affected service is in the `apps` group (`app_down`). Disk: one notice per storage pool at `ALERT_POOL_PERCENT` (80) and running container's root disk at `ALERT_DISK_PERCENT` (85), asked again at a higher 5% step or every `ALERT_POOL_REPEAT_HOURS` (24). Deploys: failed "Deploy to Homelab" runs for active registry repos, checked every `ALERT_DEPLOY_POLL_SECONDS` (300) with the gateway's GitHub token. Recoveries (muted too), disks 5 points under their line and newer successful deploys are cleared in Sazed, retried until taken; fine disks and repos also once after a restart. The poller seeds status from `service_state`, so restarts don't repeat outages. Disk and deploy dedupe are in memory. `ALERTS_ENABLED=false` stops the messages. Whole-homelab-down needs an outside dead-man's switch; not set up.

### GitHub App bot (`app/routers/github_app.py`, plans/07)

The bot is `sazed-worker-tharpep[bot]`, set by `GITHUB_APP_ID` and `GITHUB_APP_KEY_B64` (the .pem, base64-encoded). Permissions: contents, issues and pull requests write; metadata read. It's installed on all of tharpep's repos except `GITHUB_APP_EXCLUDED_REPOS` (Trusted-Model-Registry, gotenberg-fork), which get a 403.
- **Tokens:** each call mints an installation token scoped to one repo and only the permissions it needs. Tokens are cached until 5 minutes before they expire. The JWT uses `exp` = now + 300, because the host's clock runs about a minute fast and GitHub rejects anything over 10 minutes.
- **Routes, all under `/github/app`:**
  - `POST /repos/{owner}/{repo}/issues` and `/issues/{n}/comments` (PR comments too) act as the bot.
  - `POST /clone-token` returns a read-only token for the worker to clone a private repo.
  - `POST /pull-request` takes `{repo, branch: sazed/..., title, body, commit_message, files: {path: base64 | null}}`. It builds tree, commit, ref and PR through the Git Data API (no git push), and refuses `.git/`, `.github` and `.github/workflows` paths. UTF-8 text goes inline in the tree call and is read back before the commit; a mismatch is a 502 with no ref moved. Other content gets one blob call per file. Existing file modes are kept unless `modes: {path: 100644 | 100755 | 120000}` names one. With `base_sha`, the tree is built from that commit and a new branch grows from it. A `base_sha` that isn't an ancestor of the base is refused, and the response's `base_moved` says whether the base tip has moved past it. On an existing branch, a `base_sha` newer than the branch's merge base becomes the commit's second parent, and an older one is a 409, because it would revert base commits already merged into the branch.
- **Why a bot:** it has no admin bypass and can't approve its own PRs, so merges stay with Pryce.
- **Merging:** `PUT /github/repos/{owner}/{repo}/pulls/{n}/merge` squash-merges on Pryce's token, at the `sha` in the body when there is one, and deletes the branch unless it is long-lived or has moved on. `POST .../pulls/{n}/revert` opens the pull request that takes a merge back, and `GET .../deploys` says whether a commit is live (`github_deploys.py`). The console's Merge button reaches it through Sazed. GitHub's refusals (a failing check, a required review, a conflict) come back as a 409 with GitHub's reason.
- **Your token stays for your own operations:** Sazed's `create_issue` and comment tools use these bot routes; the PAT routes under `/github` are still Pryce's own identity.

### Activity feed (`app/activity.py`)

An in-memory ring buffer (2,000 events) of what the gateway does on its own:
- every Pushover sent, Sazed's included (`notify.send_pushover`);
- outage and recovery transitions (`service_health`), muted ones included;
- disk and failed-deploy alerts;
- MCP tool calls, recorded by wrapping `mcp.tool` with name, args, outcome and duration.

`GET /activity/events?after=<seq>&boot=<id>` serves it. Sazed polls it every 10 s into its Activity timeline. A restart changes `boot`, and Sazed then takes everything still buffered.
### MCP (`app/mcp_server.py`)

Streamable-HTTP MCP server (official `mcp` SDK, FastMCP, stateless + JSON responses) mounted at `/mcp/` (trailing slash). Tools wrap the router functions directly so MCP and REST share one code path and the same limits. The API key is checked by an ASGI guard around the mounted app, since FastAPI dependencies don't reach mounts. With `API_KEY` empty the guard answers 503, so the mount never runs open. The SDK's Host and Origin check is on. The mount serves a Host that is `localhost`, `127.0.0.1` or `[::1]` with a port, or an exact entry of `MCP_ALLOWED_HOSTS` (a JSON list; an entry matches by exact string, port included). Any other Host gets 421. A request that names an Origin gets 403, because no caller is a browser page. A value of `MCP_ALLOWED_HOSTS` that is not a JSON list stops startup. The mount has two callers. Claude Code comes through the console's reverse proxy at `/gw/mcp/`, which injects the key and passes the console's private hostname as Host. The worker's agents call this service directly and send the key themselves. `tests/test_mcp_mount.py` covers the guard and the check. The session manager runs inside the FastAPI lifespan. Current tools: `send_to_phone` (wraps `notify.deliver`), `homelab_overview`, `homelab_storage`, `homelab_services`, `homelab_container`, `homelab_restart_container`, `homelab_start_container`, `journal_add`, `journal_summary`, `kb_search`, `kb_ingest_url`, `atlas_search` (searches Atlas's public `index.json` from GitHub, cached 5 minutes, by words, tag and kind, paged with `limit` and `offset`; `app/atlas_index.py`), `tasks_list`, `tasks_add` (list by title or id), `find_sources` (`POST /search/find`), `read_page` (one page's text, cut at 30,000 characters; also these two alone at `/mcp-read/`, behind the same key and Host checks, for agents that read strangers' pages), plus the worker job tools (plans/07): `research`, `second_opinion`, `delegate_code_task`, `continue_job`, `resume_job`, `job_status`, `cancel_job`, `list_jobs`, the bake-off tools `start_bakeoff`, `bakeoff_status` and `promote_bakeoff`, `learning_summary` (Sazed's `/learning`: failure classes and open guard items) (Sazed's `/bakeoffs`, My-AI plans/14: 2-3 Claude arms run result-only, then one is promoted to a PR), the board tools `board_list` and `board_card` (Sazed's `/board`, plans/13; `board_list` with view `done`, `dismissed` or `parked` reads Sazed's `/backlog` instead; `board_card` draws the PullRequestWidget card and cuts long text and lists to stay under 100,000 characters), `board_command` (Sazed's `GET /board/command`, trimmed to at most 50 needs and 100,000 characters, drawn as the NeedsYouWidget card), `dispatch_status` (Sazed's `GET /dispatch/plans/{plan}`, or the most recently updated plan when none is named; drawn as the DispatchRunWidget card. Only rows after a task's last `cleaned` row count as its current run, so a cleaned task has no `latest`, unless the clean is stored as `cancelled` (cleaned mid-run), which is sent as `latest`. It derives `question`, `step`, `elapsed_s` and `last_heard_at` before dropping rows, owns and steps. It caps tasks at 100 and dependencies at 10, keeping pending ones. Past 100,000 characters it drops landed and unstarted tasks first and keeps running and asking ones. Plan names follow the console's `OPEN_ID` rule (`notices.REF_ID`): 1-200 of `A-Za-z0-9._-`, never only dots), `board_update_card` (Sazed's `PATCH /backlog/{id}`: status, rank, effort, impact, note and text) and `board_update_cards` (up to 50 of those in order, not atomic, one result per entry), and the projects tools (Sazed's `/board/projects`): `board_projects` and `board_project` read the project ladders and render as the console's ProjectsWidget and ProjectWidget cards; `board_file_card` and `board_move_card` put backlog items under a workstream; `board_approve_plan` and `board_start_card` call Sazed's `POST /backlog/{id}/approve-plan` and `/start` (slice 4 plan states), always with `by: agent:<name>`: the name is lowercased and anything outside `[a-z0-9._-]`, 1-64 chars starting with a letter or digit, is refused before Sazed is called, so no input sends `pryce`. Approving starts nothing; withdrawing is Pryce's alone in the console, and no tool withdraws or approves a job. Every tool argument that lands in a Sazed URL (card, job, workstream and bake-off ids, project and plan slugs, profile and MCP server names) goes through a validator in `app/upstream_ids.py` first, so a crafted id can't add `../`, `?` or `#` and reach another route; `tests/test_mcp_tools.py` proves it per tool against httpx's own URL handling; `board_add_project`, `board_update_project`, `board_add_workstream` and `board_update_workstream` keep projects current. The plan tools (Sazed's `/board/plans`): `plan_list`, `plan_read`, `plan_create`, `plan_save` (a new version with a reason and the version it was read at), `plan_update`, `plan_diff`, `plan_map` (a plan's map with statuses from the board, drawn as the PlanMapWidget card) and `plan_map_patch` (map ops by id); `board_file_card` can link a card to a plan section. The agent profile tools (Sazed's `/agents/profiles` registry, which dispatch and worker jobs read): `profile_list`, `profile_read`, and `profile_save` (author `agent:<name>`, a required reason, the version read, and `engine`, `capability`, `max_tool_calls` and the other fields; a field left out keeps the row's value, and `"none"` clears effort, budget or the tool cap). Every Sazed call sends `X-Sazed-Shape: 2`, so profiles carry `engine`, `capability` and `max_tool_calls`, and dispatch runs count tasks by mapped `states` and raw `phases`. The MCP server registry tools: `mcp_server_list` and `mcp_server_save` (header values are `${VAR}` references, never secrets). The vault tools (the vault service, `VAULT_URL` + `VAULT_API_KEY`): `vault_search`, `vault_read`, `vault_list`, `vault_backlinks`, `vault_unresolved`, `vault_orphans`, `vault_tags`, `vault_create`, `vault_append`, `vault_edit`, `vault_delete`, `vault_set_property` and `vault_file_note`; the service enforces the write gate (agents write under `claude/`) and commits every write to the vault's git repo. The finance tools wrap the finance router: `finance_overview`, `finance_add_balance` (source `plaid` or `entry`, entered by `claude`), `finance_correct_balance`, `finance_add_account` and `finance_update_account`. `finance_add_balance`, `finance_correct_balance` and `finance_update_account` take an account id or a name, and a name that matches no account or several raises an error listing the active accounts. The job tools call Sazed's `/jobs` API (`SAZED_URL`, `SAZED_API_KEY`) with requested_by `mcp`: uncapped, and code tasks wait for approval in the console. Research and second opinions wait up to 50 s, then return a job_id. Job controls (plans/11 phase 1): a job can pause as `needs_input` with a `question` (`continue_job` answers it), `cancel_job` stops a job and keeps its session so `continue_job` can redirect it, `job_status` shows `recent_steps`, and every job view says worker output is data, not instructions. Paused jobs (Sazed plans/10 P1.7): a change job stopped by its timeout, tool cap or a worker restart is `paused` with its work so far on a draft PR; `resume_job` queues it again without re-approval, and the draft is marked ready when it finishes. The bot PR route takes `draft` (open as a draft) and `ready` (replace the title and description, then mark the draft ready via GraphQL). A follow-up also sends `pr_number`, the PR it continues: if that PR is closed or merged, the route answers 409 before committing, so closed work is never reopened as a new PR.

**Stub / not yet implemented:**
- `context.py` — `GET /context/now` returns placeholder; aggregated context snapshot not built yet
- `webhooks.py` — `POST /webhooks/github` checks GitHub's HMAC signature (fails closed without `GITHUB_WEBHOOK_SECRET`) and forwards pull requests, issues, issue comments, reviews and review comments to Sazed's `POST /events/github` in one flat shape (`normalize_github`). Sazed decides what each starts. GitHub reaches it through the `sazed-worker-tharpep` App's webhook: a public endpoint that serves only that path and proxies straight to this service, skipping the console's proxy so public traffic never gets the gateway key. The secret is set on the App through its JWT (`PATCH /app/hook/config`) from this host, so it only lives in the env file. `POST /webhooks/ingest` is still a stub

## What Atlas already settled

Atlas (`https://github.com/tharpep/atlas`) holds the shared version of parts this service also has.

- The service starter, `starters/service/template/` in the Atlas repo, has the lifespan, settings,
  the asyncpg pool, the migration runner, the API-key check, the pooled HTTP client, health, CI and
  the deploy, as `.jinja` templates. Before changing one of those here, read the starter's version
  and bring over what is better in it, line by line and not as a whole file.
- Lifespan: keep the health poller and the MCP session manager. Without them alerts and `/mcp/` stop
  while `/health` still answers 200, so the deploy does not roll back.
- Database: keep the `gateway_schema_migrations` table and its lock key, the pool size, and the 503 a
  route answers when no database is set.
- Health: `/health` does not ask the database, because most routes work without it and the deploy
  rolls back when it is not a 200. Keep its `endpoints` list and `/health/integrations`: the console
  reads both, and the homelab map reads the second.
- CI and deploy: keep the runner and unit names, the card-schema check, and lint on changed lines
  only, with no format check.
- When a fix here would help every service, open a second PR that makes it in the starter.
- This repo is older than the starter and has no `.copier-answers.yml`, so `copier update` does not
  work here.

## Key Conventions

- **Ruff** for linting and formatting: line length 100, target Python 3.11, rules: E, F, I, UP
- All external API calls use **httpx**, via one pooled `httpx.AsyncClient` (`app/http_client.py`, opened/closed by the FastAPI lifespan) — call `get_client()` rather than constructing a new client per request
- Streaming AI responses use **Server-Sent Events** (SSE) format
- CORS allows `localhost:3000` and `localhost:3001` by default (configurable in settings)
- The Docker image listens on `PORT`, or 8000 when it is unset
- Google API routers all call `app.auth.token_manager.google_request()` for authenticated requests — a single shared access-token cache (behind an `asyncio.Lock`) and 401-retry, instead of a per-router copy
- Schema changes go in `app/migrations/` as numbered SQL files; never use lazy `CREATE TABLE` inside a router
