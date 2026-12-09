# beyondSaving API

Backend API for beyondSaving.

Tasks are tracked in the [beyondSaving project board](https://github.com/users/mwangiKibui/projects/4), sourced from `docs/mvp1-tasks.md` in the local `beyondSaving` planning workspace (`ab-` issue codes match that list).

Companion frontend: [beyondSavingUI](https://github.com/mwangiKibui/beyondSavingUI).
Companion database (schema, migrations, seed data): [beyondSavingdb](https://github.com/mwangiKibui/beyondSavingdb).

## Running the full stack locally

These three repos are expected to be cloned as siblings (e.g. all under one
`beyondSaving/` folder) — this repo owns the docker-compose stack that the
other two connect to.

**1. Infra + API** (this repo) — Postgres, Redis, RustFS object storage, the schema
migrations (run automatically, see below), and the FastAPI app:

```
cp .env.example .env
docker compose up -d --build
curl http://localhost:8000/health
# -> {"status":"ok","env":"development","redis":"ok","storage":"ok","db":"ok"}
```

- API: http://localhost:8000
- Interactive API docs (Swagger UI): http://localhost:8000/docs — also available as ReDoc at `/redoc`, or the raw schema at `/openapi.json`. Built into FastAPI, no setup needed.
- Object storage console (RustFS): http://localhost:9001/rustfs/console/ (default `storageadmin` / `storageadmin`)
- Postgres: `localhost:5432` (default `beyondsaving` / `beyondsaving`)

Migrations run via a one-shot `migrate` container (official
`migrate/migrate` image, reading the sibling `beyondSavingdb/migrations`
folder) that `app` waits on before starting — every `docker compose up`
brings the schema fully up to date with no manual step. It's idempotent,
safe to run on every startup.

Stop with `docker compose down` (add `-v` to also drop volumes and start
from an empty database next time).

**2. Sample data** (optional) — from the sibling `beyondSavingdb` repo (see
its README for full details):

```
cd ../beyondSavingdb
docker exec -i beyondsavingapi-postgres-1 psql -U beyondsaving -d beyondsaving < seed.sql
```

**3. Frontend** (optional, for exercising the API through the UI) — from the
sibling `beyondSavingUI` repo:

```
cd ../beyondSavingUI
npm install
npm run dev
```

## Object storage

Uploaded statements go to an S3-compatible bucket. The app only talks plain
S3 (boto3, SigV4, path-style), so **switching stores is env-only - no code
change**:

| Environment | Store | `STORAGE_ENDPOINT` | `STORAGE_REGION` | Bucket |
|---|---|---|---|---|
| Local | RustFS `storage` service in docker-compose | `http://storage:9000` (set by compose) | `us-east-1` (ignored by RustFS) | `statements`, created on startup |
| Test (ab-98) | DigitalOcean Spaces | `https://<region>.digitaloceanspaces.com` | the Spaces region, e.g. `fra1` | a private test bucket |
| Production (ab-104) | DigitalOcean Spaces | `https://<region>.digitaloceanspaces.com` | same region as the servers | a private, **versioned** bucket |

App settings (env vars on `app` and `worker`): `STORAGE_ENDPOINT`,
`STORAGE_REGION`, `STORAGE_ACCESS_KEY`, `STORAGE_SECRET_KEY`,
`STORAGE_BUCKET` (default `statements`).

**Deploying to Spaces (test/prod):**
- Leave the `storage` service out of the deployed compose file; point the
  app and worker at Spaces with the env vars above.
- One bucket per environment, in the same region as the servers. Keep it
  private: no CDN, no public file listing, no public URLs - these are bank
  statements.
- Separate access keys per environment, scoped to that bucket where Spaces
  allows it, stored as environment secrets (never in `.env` in git).
- Create the bucket in the DigitalOcean control panel before the first
  deploy. The app's startup `ensure_bucket` will create it if missing, but
  then it gets default settings - set versioning (prod) explicitly.
- To confirm before ab-98/ab-104 (not yet verified against DigitalOcean's
  docs): region choice (no Africa region at the time of writing), bucket
  versioning, per-bucket access keys, encryption at rest.
- Health: `GET /health` reports `"storage": "ok"` when the bucket is
  reachable with the configured keys.

**Local notes:**
- RustFS is pinned (`rustfs/rustfs:1.0.4`); bump the tag deliberately,
  never `latest`.
- Data lives in the `storage_data` volume. Statements uploaded while the
  stack used MinIO (before ab-263) are in the old `minio_data` volume,
  which RustFS can't read; they're no longer needed once an import is
  parsed. Remove it with `docker volume rm beyondsavingapi_minio_data`
  when you're ready.

## AI layout proposer (ab-314)

When no stored layout reads an upload and our own guess doesn't pass the balance check, the worker asks a DigitalOcean-hosted model for the layout before the upload reaches Columns.

- **What's sent:** page 1, masked (`app/parsers/profiles/masking.py`). Table headings and common statement words stay as they are. Every other value is reduced to its shape (`9` digit, `X`/`x` letter). Each line starts with its vertical position on the page, so the model can see how a row's lines sit around its date (ab-333). No names, numbers or amounts leave the server.
- **What comes back:** column roles, the date format, balance labels and the row grouping (whether a row's text starts on its date line, sits above it or around it), never rows. Our reader extracts every row; the balance check and the description check (most rows must have a description) decide whether the proposal is used. A passing one shows on Columns as pending suggestions.
- **Row grouping without the AI (ab-333):** when a layout's reads fail either check, every row grouping is tried and the best passing one is used: our own guess, a saved layout and the wizard's check all do this. Each PDF is extracted once per process (a small cache), so the extra tries cost little.
- **How well the model does:** `python scripts/eval_ai_layouts.py` (inside the worker container) runs the model on page 1 of every statement in the dev database plus generated ones and prints a report; the latest is in `docs/research/ai-layout-eval.md`.
- **Model:** `openai-gpt-oss-120b`. DigitalOcean hosts it itself: it doesn't store inputs or outputs, and doesn't train on them. See `docs/dynamic-statement-import/model-test.md` for why it was chosen.
- **Setup:** create a model access key in the DigitalOcean control panel (Inference → Model Access Keys), limited to that model. Model access keys can only be made there, not through the API or Terraform. Put it in `.env` as `DO_INFERENCE_KEY=...` and recreate the app and worker (`docker compose up -d app worker`): the worker calls the model, and the API needs the key to queue lookups, report their status and offer Retry. With no key, the AI step is off and uploads go straight to Columns.
- **Limits and usage:** `ai_layout_proposals_per_day` (plan limit, default 5) caps model calls per user. Every call is recorded in `ai_layout_proposals`, with its outcome and token counts.
- **Footers (ab-337):** the masked page keeps footer words ("Printed", "Generated"…) and the bottom lines of a long page, and the model may name `page_furniture`. A name becomes a skip rule only when it really starts a line at the top or bottom of a page.

## AI category suggestions (ab-336)

Business payees that nothing else recognises get a category from their name, shown in the review as "AI suggested" (`app/services/ai_categories.py`).

- **What's sent:** business names (`ai_name`) and category names; and, since ab-339, every other open row's **description with its identifiers masked** (below). Never amounts, balances, numbers or user ids.
- **Step 1, shared:** names go in batches of 25 with the default category names; the model answers a default, a new name, or "unknown". Answers are cached for everyone in `merchant_ai_answers` ("unknown" is asked again after 90 days).
- **Step 2, per user:** the answer is mapped onto the user's own categories, first by name and synonyms (`local_match`), else by a small call with only category names, cached in `user_category_ai_map` per category list.
- **When:** the worker queues a lookup after each import (`ai_category_jobs`), and the review queues one for an older upload with unanswered names. The review only reads the caches and shows `ai_pending` while a lookup runs. Any failure means no AI suggestion; nothing waits on it.
- **Order:** the last source. For a business payee it also replaces a description keyword's guess it disagrees with, never the user's own choices, other users' picks, the shared list or own-account transfers.
- **Masked descriptions (ab-339):** rows that aren't a business name and weren't handled at import go as `mask_description(text)`: any word containing a digit (phone, account and card numbers, references, transaction codes) and any date become `***`; words are kept, **names included** (developer decision 2026-11-26). A row with no word of 3+ letters left isn't sent. The model picks one of the user's categories, one of their **transfer reasons** (shown as a Funds transfer suggestion; the user still picks the accounts), a new category name, or unknown. These answers are **private to the user** (`user_ai_text_answers`, migration 44), never shared or suggested to anyone else.
- **Model:** `DO_CATEGORY_MODEL`, default `glm-5.3-flash` (chosen in the ab-256 spike: `docs/research/do-inference-model-choice.md`). The same `DO_INFERENCE_KEY` must allow it as well as the layout model.

## Shared payee list cache

Each process builds the shared payee list (`merchant_directory`,
`merchant_directory_keys`, `blocked_numbers`) once and reuses it
(`app/services/directory_cache.py`, ab-300). Every use reads a one-row
version of those tables (counts plus newest timestamps) and rebuilds when
it changes, so admin edits and new keys show up on the next request in
every process. A change made by hand in SQL that leaves the timestamps
alone (e.g. an `UPDATE` on `merchant_directory_keys` or `blocked_numbers`)
shows up within 10 minutes; bump `merchant_directory.updated_at` to make
it show at once.

## Search

`GET /search?q=&limit=5` (ab-274) powers the navbar search: the signed-in
user's transactions (description, counterparty, or exact amount with or
without separators), payees, money plans and accounts, each group capped
at `limit` with its `total`. `type=…&page=&page_size=` returns one group,
paged, for the full results page. `loans` is always empty until there is a
loans table. Pages and actions are matched in the UI.

- Words match in order with anything between them (`java house` finds
  `JAVA  HOUSE`), as a plain `ILIKE`.
- Transactions are narrowed to the user's account ids first
  (`t.account_id = ANY(ARRAY(SELECT id FROM accounts WHERE user_id = $1))`)
  so Postgres uses `idx_txn_account_date`. Joining `accounts` instead
  made it scan every user's rows.
- Payees key the newest 500 matching statement rows in Python, like the
  payee groups (no shared payee list is read), so a very broad query can
  report fewer payees than exist.
- No text index or migration was added. Measured locally (one user with
  5,000 rows in a 255k-row table): each SQL query 3–7 ms, payee keying
  ≤7 ms. If users reach ~50k rows each, consider `pg_trgm` + a GIN index
  on `transactions.description`.

## Structure

```
app/
  main.py         # FastAPI app instance, routes, lifespan (ensures the storage bucket exists)
  core/
    config.py     # Settings (pydantic-settings) — reads env vars / .env
    redis.py      # Redis client (cache + future job queue)
    storage.py    # S3 client for uploaded statements (RustFS locally, Spaces in test/prod)
```

Config is centralized in `app.core.config.Settings`, loaded once via
`get_settings()`. Values come from the process environment (set by
docker-compose's `environment:` block in dev) with `.env` as a fallback
for running outside Docker.

## Institution directory

Use **Admin → Institutions** to add, update, retire or restore providers.
The [Kenya institution directory runbook](docs/institution-directory-runbook.md)
covers official sources, the annual refresh and the admin unlisted-names endpoint.

## Notification providers

The [notification provider runbook](docs/notification-provider-runbook.md)
covers dev and production setup for Postmark email, Africa's Talking SMS,
and Firebase browser push, including the single-message test tools.

## Password reset email

With Docker Compose running, request a reset for a local user and open the
Mailpit inbox at http://localhost:8025. Set `FRONTEND_URL` if your UI runs on
another port. Reset requests return the same response for every address.

For a deployed SMTP relay such as Postmark, set `SMTP_HOST`, `SMTP_PORT`,
`SMTP_STARTTLS=true`, `SMTP_USERNAME`, `SMTP_PASSWORD`, and `SMTP_FROM`
using the relay's credentials and verified sender. Use the deployed UI URL
for `FRONTEND_URL`.


### Cookie sessions

Apply database migration 072 or later before deploying the API. Deploy the
matching UI with it. The UI uses a same-origin Next.js proxy so it can read
the CSRF cookie and send it as `X-CSRF-Token` on writes. If configuring a
different proxy, keep the UI and API on the same site and route API calls
through the UI origin. Use HTTPS outside development and list exact frontend
origins in `CORS_ORIGINS`.

Redis enforces sign-in limits by client IP and by failed attempts per email.
Configure the API server to trust forwarded client addresses only from your
reverse proxy. During development and tests, set `AUTH_ALLOW_BEARER=true`
for transitional Bearer clients. Production always uses cookies.

Existing browser sessions sign in again once following the cutover.


### Account email verification

The local Compose stack sends password reset and confirmation emails to
Mailpit at http://localhost:8025. Set `FRONTEND_URL` to the UI URL before
testing links. Set `EMAIL_FROM_ACCOUNT` for account messages and optionally
`EMAIL_ACCOUNT_STREAM` for Postmark message stream routing. Production
SMTP is supplied through environment variables.

New email sign-ups and changes to an account email have a seven-day
verification grace period. Migration 072 gives existing users 14 days from
when it ran. Check that account email delivery works before rolling out this
API, especially for existing users whose migration grace period has elapsed.
Confirmation links expire after 24 hours and can only be used once.


### Google sign-in API

Set `GOOGLE_CLIENT_ID`, `GOOGLE_CLIENT_SECRET` and `GOOGLE_REDIRECT_URI`
in the API environment. Register the exact callback URL in the Google Web
client. It must use the browser-facing UI origin and the
`/api/backend/auth/google/callback` path. For the default local UI, use
`http://localhost:3000/api/backend/auth/google/callback`. Logging in through
the UI origin keeps the OAuth and session cookies on the same host.
Production uses HTTPS and requires migrations through 075.

With the API and the UI proxy running, open
`http://localhost:3000/api/backend/auth/google/start`. A linked regular
account lands on the dashboard. A matching password account is redirected to
`/connect-google` and a new account to `/signup/google`. The browser screens redeem the pending
ticket and use the regular Centrail password and legal documents. Settings checks the current password
before allowing connection or disconnection. Pending flows expire after
10 minutes. Disconnecting Google invalidates existing sessions on other
devices and retains password access. Google access and refresh tokens are not
stored.

The automated tests use a local signing key and a mocked Google token endpoint.
They do not require Google credentials.

### Google Cloud setup for Centrail

1. In Google Auth Platform, open **Branding** for the Centrail project. Set the app name, Centrail logo, support email and developer contacts. Use the published Centrail homepage, terms and privacy URLs. Add `centrail.online` to the authorized domains and verify ownership in Search Console using an account associated with the project.
2. Under **Audience**, choose **External**. Add the testers while the project is in Testing. Under **Data Access**, request only `openid email profile`, the scopes sent by the API. Review the branding verification and publishing status separately before making the app available to the public.
3. Under **Clients**, create a Web application client for each environment. Register its exact redirect URI from the table below. For a different local UI port, use that port consistently in the client, frontend origin and callback. The existing test deployment was verified using the locally tested credentials.
4. Set `FRONTEND_URL`, `GOOGLE_CLIENT_ID`, `GOOGLE_CLIENT_SECRET` and `GOOGLE_REDIRECT_URI` in the environment-specific application configuration. For the test Droplet, edit the private `~/.config/beyondsaving/test.env`, sync it and recreate the services using the [deployment runbook](infra/README.md). Store production values in the production secret store when provisioning it. Configure the Postmark SMTP credentials, sender and account message stream there too for confirmation and password-reset emails.
5. Open the public login page in a private browser window, choose **Continue with Google**, and complete the flow through the dashboard. If the button is missing, check `/api/backend/auth/google/availability`. For a redirect mismatch, compare the browser-facing scheme, hostname, port and full callback path against the registered Google client.

| Environment | Authorized redirect URI |
|---|---|
| Local, default UI port | `http://localhost:3000/api/backend/auth/google/callback` |
| Test | `https://test.centrail.online/api/backend/auth/google/callback` |
| Production | Use the final HTTPS frontend origin followed by `/api/backend/auth/google/callback`. |

The test sign-in, password setup and dashboard flow was verified on December 10, 2026. Google brand-verification submission date, approval date and current status are **unconfirmed**. Record them from the Cloud console or Google’s verification email when available. [Google OAuth branding](https://support.google.com/cloud/answer/10311615) · [Google web application OAuth setup](https://developers.google.com/identity/protocols/oauth2/web-server).
