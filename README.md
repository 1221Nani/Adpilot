# AdPilot AI

AI-powered performance marketing workspace for managing, auditing, and optimizing **Meta Ads** and **Google Ads** from one dashboard.

## Stack

- **Backend:** FastAPI, async SQLAlchemy (`sqlite+aiosqlite` locally, Postgres/Supabase in production), Render (`render.yaml`)
- **Frontend:** React 18, Vite, Tailwind CSS, Recharts, deployed to GitHub Pages via `.github/workflows/deploy.yml`
- **Integrations:** Meta Graph API (`v20.0`), Google Ads API (`v21`), Anthropic Claude, OpenAI DALL-E 3, Runway Gen-3 Alpha

## Quick Start

### Backend
```bash
cd backend
python3 -m venv .venv && source .venv/bin/activate
pip install -r requirements.txt
cp ../.env.example .env  # fill in keys
uvicorn main:app --reload --port 8000
```

### Frontend
```bash
cd frontend
npm install
npm run dev
```

## Security & Daily Operations

- **Encryption at rest:** Stored `AppSetting` secrets (OAuth tokens, API keys) are encrypted with Fernet (`backend/crypto.py`). Legacy plaintext rows are read transparently and encrypted on their next write. Set `SETTINGS_ENCRYPTION_KEY` (or a strong persistent `SECRET_KEY`).
- **CORS:** Configured via explicit `ALLOWED_ORIGINS` (no wildcard with credentials).
- **Password resets:** Tokens are SHA-256 hashed in `password_reset_tokens` (single-use, 1-hour expiry) and never returned in API responses. Configure `RESEND_API_KEY` (and optional `RESEND_FROM_EMAIL`) to deliver reset emails.
- **Meta conversion deduplication:** `backend/routers/sync.py` deduplicates overlapping Meta action types (`omni_purchase` / `purchase` / `fb_pixel_purchase`, and lead variants) so conversions and ROAS are not inflated.
- **Live action loop & audit log:** Status/budget changes made from AI Chat (`ai_chat.py`), Optimizer (`optimizer.py`), and one-click negative keywords from the Audit Toolkit (`audit.py`) push directly to Meta/Google Ads and record entries in `action_logs` (`GET /api/optimizer/action-log`).
- **Meta token expiry tracking:** OAuth callback stores `META_TOKEN_ISSUED_AT` and surfaces remaining days on `/api/settings/status` and `/api/sync/status`.

## Automated Daily Sync (Cron)

Set `CRON_SECRET` on the backend, then call the scheduled sync endpoint from Render Cron, GitHub Actions, or any scheduler:

```bash
curl -X POST "https://<your-backend>/api/sync/scheduled?days=7" \
  -H "X-Cron-Secret: $CRON_SECRET"
```

## Tests

```bash
cd backend
pip install pytest
pytest -v
```
