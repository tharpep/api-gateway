# API Gateway

Personal API gateway built with FastAPI. Centralized proxy for Google APIs, AI providers, and internal services.

## Ecosystem

Part of a personal AI ecosystem — see [sazed](https://github.com/tharpep/sazed) for the full picture.

| Related repo | How it uses this gateway |
|-------------|--------------------------|
| [sazed](https://github.com/tharpep/sazed) | All tool calls (calendar, tasks, email, storage, github, sheets, AI, KB) |
| [knowledge-base](https://github.com/tharpep/knowledge-base) | LLM calls via `/ai`, web page fetches via `/search` |
| [automations](https://github.com/tharpep/automations) | Script integrations via `GATEWAY_URL` + `GATEWAY_API_KEY` |

## Endpoints

| Route | Description | Provider |
|-------|-------------|----------|
| `/health` | Gateway status | — |
| `/notify` | Push notifications | Pushover |
| `/ai` | AI API proxy (OpenAI-compatible) | Anthropic, OpenRouter |
| `/calendar` | Calendar CRUD | Google Calendar |
| `/tasks` | Task management | Google Tasks |
| `/email` | Email read + draft | Gmail |
| `/storage` | File storage (Drive KB subfolders) | Google Drive |
| `/kb` | Knowledge base proxy | knowledge-base service |
| `/search` | Find papers, docs, news or pages; URL fetch | Tavily, OpenAlex, news feeds |
| `/github` | GitHub repos, issues, PRs, code | GitHub API |
| `/sheets` | Google Sheets CRUD | Google Sheets |
| `/atlas` | Atlas index and search | GitHub (public repo) |

## Setup

```bash
# Install dependencies
poetry install

# Copy env template and fill in secrets
cp .env.example .env

# Run dev server
poetry run uvicorn app.main:app --reload
```

## Authentication

When `API_KEY` is set, all routes except `/health` and `/docs` require a valid key:

- **Header:** `X-API-Key: <your-key>`
- **Header:** `Authorization: Bearer <your-key>`

If `API_KEY` is empty, no authentication is required (local dev). The MCP mounts at `/mcp/` and `/mcp-read/` are the exception: they answer 503 until a key is set, and they serve only the Host headers listed in `MCP_ALLOWED_HOSTS` plus loopback addresses with a port.

## Deployment

A push to `main` deploys to the homelab through `.github/workflows/deploy-homelab.yml`. The workflow restarts the service, waits for `/health`, and goes back to the previous commit when it does not answer.

To run it in Docker instead:

```bash
docker build -t api-gateway .
docker run -p 8000:8000 --env-file .env api-gateway
```

The image leaves out `registry/`, so the homelab service list and map are missing from it.

## API Docs

Available at `/docs` (Swagger) or `/redoc` when running.
