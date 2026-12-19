# Alivora backend

A private owner console and a JSON API for the Android companion. The project stands alone. The only input copied from Android is the Phase K English script catalog in `app/lines.json` (156 IDs, 52 name templates). This release makes no Android changes and has no public homepage. The existing APK will keep using its existing paths until a later client integration.

## Start locally without provider charges

Use Python 3.12 with SQLite 3.35+ and run the following in this directory in Bash. Keep the password in a password manager. The login requires at least 16 characters. Use a long random value. The example leaves every provider key empty.

```bash
python3.12 -m venv .venv
source .venv/bin/activate
python -m pip install -r requirements-dev.txt
umask 077
cp .env.example .env
set -a
source .env
set +a
read -rsp 'Owner password: ' ADMIN_PASSWORD
echo
export ADMIN_PASSWORD
python -m alembic upgrade head
python -m app.seed
python -m uvicorn app.main:create_app --factory --host 127.0.0.1 --port 8000 --no-access-log
```

Use the unmodified example for the shell commands above. Only source trusted, shell-compatible files. Python reads process environment variables directly. Saving a value in .env alone has no effect until you export it or use a container runtime that loads the file. The password prompt sets it for this shell only.

Open [the local console](http://127.0.0.1:8000/admin/login). In another terminal run `curl -fsS http://127.0.0.1:8000/health`. Empty provider keys give a static chat reply and per-line unavailable results without a paid call. Set your key variables before restarting the server when ready. If the database already exists, choose the voice ID in Routes. The seed fills missing defaults and preserves edited routes.

## Deploy with Postgres and HTTPS

The included Compose setup runs one API instance, Postgres 16 and Caddy on one Linux host. You can reuse an existing machine with Docker Engine and the Docker Compose plugin. Hosting, DNS, backups and upstream provider costs depend on your setup. No separate queue, object store or Redis service is needed.

1. Point a DNS name you control to the host. Allow incoming TCP ports 80 and 443. Keep database and API ports private. If you have IPv6 DNS, confirm it reaches this host too.
2. Copy this folder onto the host. From inside it run the following once for a fresh installation.

```bash
umask 077
cp .env.example .env
chmod 600 .env
python3 - <<'PY'
from pathlib import Path
import secrets
p = Path(".env")
lines = p.read_text().splitlines()
for i, line in enumerate(lines):
    if line in ("ADMIN_PASSWORD=", "POSTGRES_PASSWORD="):
        lines[i] = line + secrets.token_hex(32)
p.write_text("\n".join(lines) + "\n")
PY
${EDITOR:-vi} .env
```

3. Set `PUBLIC_URL` to the exact HTTPS origin, for example `https://api.example.org`, without a path or trailing slash. Save the generated admin password privately. Keep the hex database password. Set optional API keys, voice ID and rate estimates only when needed. Keep this file off Git, tickets, chat and shared storage. Configure provider account spending limits before enabling paid features.
4. Validate without printing the expanded configuration, build, start and check the API. Replace the example origin below.

```bash
docker compose config --quiet
docker compose up -d --build
docker compose ps
curl -fsS https://api.example.org/health
docker compose exec -T api python -m alembic current
```

5. Visit `https://api.example.org/admin/login`. Confirm provider key indicators, use Test connection, select enabled models and voices, then set caps and flags. Check the audit log. Restrict /admin to a VPN or trusted IPs at your edge if available. Keep cookies, request bodies, query strings and Authorization headers out of proxy logs and tracing tools. The app disables its own access logs.
6. Back up the database before upgrades. The dump includes personal audio and session and token hashes. Store and encrypt backups separately. Keep the same database volume and credentials between upgrades.

```bash
umask 077
docker compose exec -T db pg_dump -U alivora -d alivora -Fc > "backup-$(date -u +%Y%m%dT%H%M%SZ).dump"
docker compose up -d --build
```

Compose only publishes Caddy. It overrides the app database URL to connect to the private database and overwrites forwarded client IPs at the edge. The wildcard proxy trust in Compose is specific to this isolated setup. Never publish the API container directly with wildcard proxy trust. Changing POSTGRES_PASSWORD in .env alone does not change the password in an existing database. Keep backups outside the project before packaging it.

### Other container hosts

Build with `docker build -t alivora-backend .`. Set the environment in the host's secret manager. Set `DATABASE_URL` to an existing Postgres connection URL with the TLS parameters required by your database host. Set `PUBLIC_URL` to the external HTTPS origin. Route traffic only through a trusted TLS proxy that preserves Host and supplies X-Forwarded-Proto and a sanitized X-Forwarded-For. Set `FORWARDED_ALLOW_IPS` to that proxy's addresses. Run one instance with container port 8000 or the injected PORT. Probe GET /health over HTTPS with the external host header. An internal plain HTTP probe will be rejected for a production origin.

The default entry point runs Alembic and the seed, then starts Uvicorn. For multiple instances, run `python -m alembic upgrade head` and `python -m app.seed` in one release job first, then set BOOTSTRAP=0 for all workers. Circuit state is per process. Database quotas, recording jobs, sessions and the cache are shared. Use Postgres for deployed instances. A standalone Docker image without a database URL uses /data/alivora.db and requires a writable persistent /data mount to retain it. The initial migration refuses a destructive downgrade.

## Environment reference

| Variable | Purpose and default |
| --- | --- |
| PUBLIC_URL | Required exact external HTTPS origin. Loopback HTTP only for local work. |
| ADMIN_PASSWORD | Required owner login secret, 16+ characters. Changing it and restarting invalidates prior sessions. |
| DATABASE_URL | SQLite locally, or postgresql:// and postgresql+psycopg:// URLs. The local default is sqlite:///./alivora.db. |
| POSTGRES_PASSWORD | Compose database secret. Use random hexadecimal to keep it URL-safe. |
| GEMINI_API_KEY, OPENAI_API_KEY, ELEVENLABS_API_KEY | Optional server-only secrets. Missing keys skip that adapter. |
| GEMINI_MODEL, OPENAI_MODEL, ELEVENLABS_MODEL | Seed model IDs. Example defaults are gemini-2.5-flash, gpt-4o-mini and eleven_multilingual_v2. Check access in your provider account. |
| ELEVENLABS_VOICE_ID | Initial voice ID for name lines and Speak. Blank leaves synthesis unavailable until a voice is selected. |
| EXTRA_PROVIDER_URLS | JSON object mapping extra key variable names to exact HTTPS API bases. Default {}. |
| CHAT_INPUT_USD_PER_MILLION, CHAT_OUTPUT_USD_PER_MILLION | Blended USD rates for one million input or output tokens. Default 0 each. |
| TTS_USD_PER_THOUSAND | Blended USD rate per thousand synthesized characters. Default 0. |
| REGISTRATIONS_PER_HOUR, LOGIN_ATTEMPTS_PER_MINUTE | Fixed windows per client IP. Both default to 5. Successful logins count too. |
| SESSION_HOURS | Absolute session lifetime. Default 8. |
| PROVIDER_TIMEOUT_SECONDS, PROVIDER_RETRIES | HTTP timeout and additional attempts. Defaults 12 and 1. |
| BREAKER_FAILURES, BREAKER_SECONDS | Consecutive failed operations before skipping a provider and length of the pause. Defaults 3 and 60. |
| RECORDING_CACHE_MAX_BYTES | Combined audio payload budget for all recordings. Default 104857600 (100 MiB). |
| NAME_BLOCKLIST | Optional comma-separated additional blocked names or words. |
| BOOTSTRAP, PORT, FORWARDED_ALLOW_IPS | Startup migrations and seed (1), listening port (8000), trusted proxy addresses (127.0.0.1 outside Compose). |
| TEST_POSTGRES_URL | Optional disposable test database. Tests create and remove their own random schemas. |

## Operator guide

**Dashboard** shows 30 UTC days of activity. Estimated USD is (input tokens × input rate + output tokens × output rate) / 1,000,000 + generated characters × character rate / 1,000. It uses current blended rates even on historical counts. All-zero prices show a dash. Missing token counts, retries, partial provider charges and provider-specific pricing can make this differ from a bill.

**Providers** lists only key references and whether they are configured. The server binds each key to a deployment-approved HTTPS URL and refuses redirects. Test connection uses GET /models. Some providers restrict model listing separately. Try an actual test request on your own account before relying on a route.

To add another compatible service, set a new secret such as VENDOR_API_KEY in the runtime environment and set the following mapping, then restart the API. With Compose add the new secret to .env privately and run `docker compose up -d --force-recreate api`.

```dotenv
EXTRA_PROVIDER_URLS='{"VENDOR_API_KEY":"https://vendor.example/v1"}'
```

In Providers choose Add provider, the protocol and that key reference. Add model IDs under the provider, each with chat or TTS kind. New models for existing providers take effect without a restart. Routes supports primary and optional fallback, model, token budget, temperature, the OpenAI-compatible token field and TTS voice IDs. Changes are live on the next request. Gemini uses generateContent, compatible chat uses /chat/completions, compatible audio uses /audio/speech, and ElevenLabs uses /text-to-speech. For TTS, temperature and token limits apply to Gemini. Other speech adapters use their own native settings. Only use trusted providers and unique voice IDs. A different provider using the same voice ID shares the same cache namespace.

**Config** controls feature flags, all 12 Phase K guards, the speech limit, minimum version, daily plan budgets and kill switch. Guards default off and the optional speech limit defaults to 15. Client-side flags, speech limits and minimum version are advisory until the Android app consumes this endpoint. The backend enforces chat, name and Speak availability, device plans, quotas and disabled name-template IDs now. Kill switch blocks new registrations and new chat, name and Speak requests. Existing devices can still fetch config. In-flight calls can finish.

**Lines** toggles IDs only. The bundled catalog contains text and identifiers. It contains no generic audio. **Names** lists recording hashes, size, format and time. Delete and Regenerate on next request both invalidate the entry with different audit actions. Neither starts a paid call. A subsequent eligible request rebuilds the missing clip. An existing phone copy stays on the phone. No name re-entry is needed.

**Devices** changes plans and blocks devices. Blocked tokens receive 403. Anonymous registration cannot prevent a user from obtaining a new token. Use small caps and external spending ceilings. **Audit** records owner changes, connection checks and login outcomes. Routine usage updates are counted separately. There is no subscription billing or automatic trial expiration.

## App contract

All app POST requests use application/json. Use a normal Content-Length, no query parameters and a maximum 32 KiB body. Unknown fields are rejected. Set `Authorization: Bearer <token>` on config, chat, name and Speak requests. Keep the returned token in secure device storage. Never send provider keys from the phone.

| Method and path | Request and response |
| --- | --- |
| GET /health | No auth. Database probe returns `{"status":"ok"}`. |
| POST /v1/device/register | Empty body or `{}`. HTTP 201 returns device_id and a one-time token. Only its SHA-256 hash is stored. |
| GET /v1/config | Returns plan, feature_flags, guards, speech_daily_cap, daily_caps, enabled_line_ids, disabled_line_ids, min_app_version and kill_switch. |
| POST /v1/chat | `{"message":"Help me plan one step","day_summary":"A longer day than usual","max_tokens":120}`. Message up to 4,000 characters. Last two fields optional. Returns reply and status ok, safety or fallback. |
| POST /v1/name-lines | `{"name":"Sam","language":"en","line_ids":["morning_03","midday_06"]}`. Returns a lines array with id and status. Generated and cached entries include voice_id, content_type and audio_base64. |
| POST /v1/speak | `{"text":"Take a break","language":"en","kind":"reminder"}`. Returns one item. Use `reply` for short-lived responses. |

### Dynamic speech

Upgrade with `python -m alembic upgrade head` and `python -m app.seed` before starting the updated service. Back up first. Revision 0002 preserves existing usage and classifies existing recordings as name clips. The seed adds `feature_flags.speak` (on by default) and copies the ElevenLabs name route's provider, model and voice once. If the name route uses another provider, Speak starts with the ElevenLabs environment defaults. Check **Routes → Speak** for the intended voice before generating audio. Subsequent changes are independent.

All three fields are required. Only English (`en`) is accepted. The API rejects text longer than 300 Unicode code points, control and format characters (including tabs and newlines), extra fields and blank text. It trims and collapses whitespace before hashing, billing and synthesis.

- HTTP 200 with `generated` or `cached` includes `voice_id`, `content_type` and `audio_base64`. Other outcomes contain only `status`.
- HTTP 200 with `limit` means the same daily per-device `tts_chars` allowance used by name lines could not cover the request. Cache hits are free. Failed synthesis attempts refund their reservation. `unavailable` covers missing or failed providers and a duplicate still busy after a short wait.
- HTTP 503 with `disabled` applies when Speak is off or the kill switch is active, including cache hits. Device authentication, blocking and validation follow the other routes.

The cache key is a SHA-256 digest of length-prefixed normalized text, voice, language and model in a separate Speak namespace. Replies expire 24 hours after generation. Reads enforce expiry immediately. Cleanup runs on startup, during writes and every minute while running. A matching reminder request retains the clip as a reminder. Reading it as a reply leaves that retention in place. Reminders and name recordings have no time limit. All three kinds share the byte budget and the oldest clips are evicted first. Individual clips larger than the entire budget are returned uncached. Database overhead and backups are outside this budget.

**Dashboard → Speak** counts valid, enabled requests including cache hits, failed attempts and limits. Generated characters and their estimated cost are a subset of total TTS usage. Set `TTS_USD_PER_THOUSAND` to see the estimate. The confirmed **Clear reply cache** action deletes current reply rows and audits only the count. Calls already in flight can finish afterward.

### Existing chat and name lines

Chat uses the smaller of the route budget and the optional client budget (1–2,048). Each accepted request consumes one chat slot, including local safety or outage replies. Daily limits reset at UTC midnight. Seed defaults are 5 chats and 2,500 TTS characters for free, 25 and 5,000 for trial, and 100 and 10,000 for paid. A zero limit blocks new usage of that resource. HTTP 401 means missing or invalid device token, 403 means blocked, 422 means invalid input, 429 means throttled or out of chat slots, and 503 means unavailable. Transient upstream failures use bounded exponential backoff. When every chat provider fails the API returns a short static reply without raw error details.

Name requests support 1–52 unique IDs. Prefer small batches for hosts with short request deadlines. A template can return generated, cached, pending, disabled, unknown, limit or unavailable. Retry pending with a delay. Use local generic audio whenever audio is absent. Successful generation counts the rendered characters. Cache hits are free and failed attempts release their character reservation. A crash can leave a reservation for the remainder of the UTC day and a stale job for up to ten minutes. Name validation applies Unicode normalization, a 40-character limit, letter and separator checks and a blocklist. Cache keys match the Android length-prefixed UTF-16 field scheme with SHA-256 over UTF-8 for the normalized name, voice ID, language and line ID. Use new IDs when changing template text.

## Privacy and safety

The optional chat-only day_summary is one line of up to 180 characters. Only send it when the user has explicitly opted in. The server forwards it as user context with that chat. It rejects structured Day State, location, motion and coordinate fields. Neither message nor summary is persisted or logged. Free text can still contain personal information, so the app must never serialize sensor data into prose. Upstream providers receive the text needed to answer. Their own retention policies are separate. Some English and Arabic crisis phrases receive a local supportive reply without a provider call. Pattern matching is limited and does not replace the Android safety gate. A provider safety block does not trigger another provider.

Speak sends normalized text to the selected provider for synthesis, including a configured fallback when necessary. No plaintext is written to the database, logs or admin console. Cached audio is understandable speech and the deterministic hash can be guessed for common phrases. Protect both and review upstream retention and backup policies. Never include sensor context in a speech request.

Name synthesis sends only the rendered catalog text and synthesis parameters. Request batches independently of place or activity events. The database stores the audio, which can contain the spoken name, and a deterministic cache hash. Treat both as personal data. Protect the database, volumes and backups. No plaintext name directory is kept. IP throttling uses a time-bucket hash with expired buckets pruned on subsequent attempts. The admin uses an opaque random cookie with a server-side keyed hash, expiry, same-origin checks and CSRF tokens. Production cookies are Secure, HttpOnly and SameSite Strict.

## Tests

```bash
python -m pytest -q
python -m alembic check
```

Tests use temporary SQLite databases and mocked HTTP transports. For PostgreSQL, set TEST_POSTGRES_URL to a disposable database with schema creation rights and repeat pytest. Never use a live database for tests. The included verification report describes the runs completed for this handoff. Before connecting the Android app, check HTTPS routing, proxy IP handling, certificate renewal, provider account access, real speech playback, costs, backup restore and blocking on the target host.
