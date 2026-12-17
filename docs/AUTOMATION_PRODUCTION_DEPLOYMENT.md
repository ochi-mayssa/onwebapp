# Automation Production Deployment and Validation

This document describes a **production-oriented deployment plan** for the existing
OnWebApp RPA/automation stack. It is not evidence that production is deployed or
ready. Validation performed in this repository is recorded in the Phase 5.2 and
Phase 5.3 delivery reports. Phase 5.3 repaired local schema drift, migration
detection in the health check, `makemigrations` drift outside automation, and the
fail-safe production settings; live PostgreSQL/Redis/Celery/browser validation
remains pending.

## 1. Architecture overview

| Component | Purpose | Exposure |
| --- | --- | --- |
| Django web application (`Dockerfile`, Gunicorn) | Internal UI, staff operations, webhooks, API | Public HTTPS only via existing reverse proxy |
| PostgreSQL | Durable workflows, executions, action states, logs, billing | Private network only |
| Redis | Celery broker, result backend, Django cache | Private network only; password required |
| Standard Celery worker | Email/HTTP automation on the default `celery` queue | No inbound port |
| Dedicated browser worker (`Dockerfile.browser`) | Playwright/Chromium execution on the `browser` queue | No inbound port; no browser debug port |
| Celery Beat (required) | Scheduled stale-execution recovery and the existing periodic tasks in `CELERY_BEAT_SCHEDULE` | No inbound port; exactly one instance |
| Shared artifact volume | Private screenshots and browser artifacts | Never under `MEDIA_URL`; mounted only where needed |

`docker-compose.automation.prod.yml` implements this topology. It does not add a
new orchestration platform. PostgreSQL and Redis have no published ports, use
health checks, persistent volumes, restart policies and resource limits. The
browser service uses a read-only root filesystem, `tmpfs`, dropped capabilities,
`no-new-privileges`, a single Celery child and `max-tasks-per-child=20`. Jobs are
dispatched by `dispatch_execution()`: browser workflows go to
`AUTOMATION_BROWSER_QUEUE` (default `browser`); all other tasks use the standard
queue.

## 2. Required services and queue routing

1. Build `onwebapp-web` from `Dockerfile`.
2. Build `onwebapp-browser-worker` from `Dockerfile.browser`.
3. Start PostgreSQL and Redis and wait for their health checks.
4. Run migrations as a one-off job **before** starting application code that
   writes `ActionExecution`.
5. Start the web service.
6. Start the standard worker with `-A websity_project worker` (default `celery`
   queue).
7. Start the browser worker with `--queue=${AUTOMATION_BROWSER_QUEUE:-browser}`,
   `--hostname=browser@%h`, `--concurrency=1`,
   `--max-tasks-per-child=20`, and soft/hard limits of `840`/`900` seconds.
8. Start exactly one Beat instance. It is required for scheduled stale-execution
   recovery and the other periodic tasks in `websity_project/settings.py`.

Standard workers must not consume the browser queue. Browser workers must not
consume the default queue. Celery task acknowledgements use `acks_late=True`,
`reject_on_worker_lost=True` and `track_started=True`; Celery retries are
disabled so the engine owns bounded retries.

## 3. Environment variable reference

Values below are names and safe examples only. **Never commit real secrets.**
Use the deployment platform's secret manager or an uncommitted local `.env` file.

| Variable | Safe example / required value | Notes |
| --- | --- | --- |
| `DJANGO_ENV` | `production` or `staging` | Makes production mode explicit. Without it, `DEBUG=False` also enables production fail-fast checks. Development may use `development` or leave it unset. |
| `DEBUG` | `False` | Must be false in production; the settings module refuses to start if production and `DEBUG=True`. |
| `SECRET_KEY` | `<managed secret>` | Django signing key. There is no production fallback; missing values fail at import. |
| `ALLOWED_HOSTS` | `app.example.test` | Comma-separated; no wildcard in production. |
| `CSRF_TRUSTED_ORIGINS` | `https://app.example.test` | HTTPS origins only in production. If empty, `SITE_URL` is used as the single trusted origin. |
| `SITE_URL` | `https://app.example.test` | Absolute HTTPS site URL in production; used for email links and the default CSRF origin. |
| `TRUSTED_PROXY_SSL` | `True` behind Coolify/Traefik | Enables Django to trust `X-Forwarded-Proto: https`. Leave `False` unless the proxy overwrites that header. |
| `SECURE_SSL_REDIRECT` | `True` behind Coolify/Traefik | Django refuses to enable this unless `TRUSTED_PROXY_SSL=True`, preventing redirect loops with an untrusted header. |
| `SECURE_HSTS_SECONDS` | `31536000` | Production default; set `0` only for local HTTP work. |
| `SECURE_HSTS_INCLUDE_SUBDOMAINS` | `True` | Production default. |
| `SECURE_HSTS_PRELOAD` | `False` | Enable only after the domain is approved for the preload list. |
| `DATABASE_URL` | `postgresql://<user>:<secret>@postgres:5432/onwebapp` | Required; SQLite is development-only. |
| `POSTGRES_DB` / `POSTGRES_USER` / `POSTGRES_PASSWORD` | `onwebapp` / `<user>` / `<secret>` | Compose-only bootstrap values. |
| `REDIS_URL` | `redis://:<secret>@redis:6379/2` | Cache; private network. Provided to web and the standard worker only; other services fall back to the broker URL. |
| `CELERY_BROKER_URL` | `redis://:<secret>@redis:6379/0` | Broker; private network. Required by every Django/Celery service. |
| `CELERY_RESULT_BACKEND` | `redis://:<secret>@redis:6379/1` | Results; private network. Provided only to web, worker and browser-worker. |
| `USE_CELERY` | `True` | Enables Celery dispatch. |
| `AUTOMATION_EXECUTION_MODE` | `celery` | `inline` is development-only. |
| `AUTOMATION_CREDENTIAL_ENCRYPTION_KEY` | `<Fernet key>` | Dedicated 32-byte urlsafe base64 key. Generate with `Fernet.generate_key()`. Do not derive from `SECRET_KEY` in production. |
| `AUTOMATION_ARTIFACT_ROOT` | `/var/lib/onwebapp/automation-artifacts` | Persistent, private, writable by web/browser workers; read-only for standard worker. |
| `AUTOMATION_BROWSER_QUEUE` | `browser` | Must match both worker command and health check. |
| `AUTOMATION_BROWSER_WORKER` | `False` for web/standard; `True` only for browser service | Enables Playwright startup in that process. |
| `AUTOMATION_ALLOW_INLINE_BROWSER` | `False` | Never enable in production. |
| `AUTOMATION_ALLOW_PRIVATE_OUTBOUND` | `False` | Never enable in production; blocks localhost/private/metadata destinations. |
| `AUTOMATION_EXECUTION_TIMEOUT_SECONDS` | `60` (default) | Must be below Celery soft limit. |
| `AUTOMATION_STALE_EXECUTION_SECONDS` | `900` (default) | Must exceed realistic task duration. |
| `AUTOMATION_MAX_EXECUTION_ATTEMPTS` | `3` (default) | Engine-level bounded retries. |
| `AUTOMATION_MAX_OPERATOR_RETRIES` | `2` (default) | Separate operator retry cap. |
| `STRIPE_SECRET_KEY` / `STRIPE_PUBLISHABLE_KEY` / `STRIPE_WEBHOOK_SECRET` / `AUTOMATION_STRIPE_WEBHOOK_SECRET` | managed values | Existing billing integration. Web only; no Celery task uses Stripe. |
| `EMAIL_HOST` / `EMAIL_HOST_USER` / `RESEND_API_KEY` or `EMAIL_HOST_PASSWORD` | managed values | Required for production email delivery. Web and standard worker only. |
| `WEB_IMAGE` / `BROWSER_IMAGE` / `WEB_PORT` | optional Compose overrides | Image tags and published web port. |

`docker-compose.automation.prod.yml` uses `${VAR:?message}` interpolation for
required secrets, so it fails fast when they are absent. It contains no secret
values. `DJANGO_ENV` is passed to every Django service; `TRUSTED_PROXY_SSL`,
`SECURE_SSL_REDIRECT` and the HSTS variables are passed only to the web service
so local staging can stay HTTP-friendly while production uses the trusted-proxy
settings. Production settings fail at
import time on a missing/insecure `SECRET_KEY`, `DEBUG=True`, wildcard or missing
`ALLOWED_HOSTS`, non-HTTPS `SITE_URL`, SQLite `DATABASE_URL`, missing credential
encryption key, non-Celery execution mode, missing broker, HTTP CSRF origins, or
SSL redirect without a trusted proxy.

The Compose file builds each service environment from small shared groups:
`x-django-core` (`DJANGO_ENV`, `DEBUG`, `SECRET_KEY`, `ALLOWED_HOSTS`,
`SITE_URL`), `x-database` (`DATABASE_URL`), `x-celery-broker`/`x-celery-full`
(`USE_CELERY`, `CELERY_BROKER_URL`, plus `CELERY_RESULT_BACKEND` for task
runners), and `x-automation-core` (`AUTOMATION_EXECUTION_MODE`,
`AUTOMATION_CREDENTIAL_ENCRYPTION_KEY`).

| Service | Environment | Deliberately excluded | Reason |
| --- | --- | --- | --- |
| `migrate` | `x-control-env` | Stripe, Resend/SMTP, `REDIS_URL`, CSRF/proxy/HSTS, artifact root, browser queue/flags, client-reporting flags, result backend | Runs `migrate`/`initialize_onwebapp` only. Production fail-fast still requires Django core, PostgreSQL, broker and credential key. |
| `beat` | `x-control-env` | Same as `migrate` | Publishes scheduled tasks; it does not execute them. |
| `web` | `x-web-env` | Nothing from the application surface | Serves HTTP, Stripe checkout/webhooks, email and the internal automation API. |
| `worker` | `x-worker-env` | Stripe, CSRF/proxy/HSTS, client-reporting flags | Executes email/HTTP automation and the existing email tasks; it does not serve HTTP. |
| `browser-worker` | `x-browser-env` | Stripe, Resend/SMTP, `REDIS_URL`, CSRF/proxy/HSTS, client-reporting flags | Executes Playwright browser automation only. |
| `artifact-init` | none | Every application secret | One-shot volume ownership bootstrap. |
| `postgres` / `redis` | service-local | Every application secret | Infrastructure credentials only. |

`automation/test_container_security.py` enforces these exact allowlists. If a
workflow mixes browser steps with an email action, the email step has no SMTP
configuration in the browser worker. Split such workflows into a browser workflow
and a standard-queue email workflow, or route them as separate executions. This is
an explicit least-privilege trade-off, not a change to the action engine.

## 4. PostgreSQL setup

- Use a dedicated database and role with no administrative privileges.
- Keep PostgreSQL on a private network; do not publish port `5432`.
- Use persistent storage and regular encrypted backups.
- Verify `DATABASE_URL` before running migrations, workers or web.
- Do not run validation tests against a production database.

Migrations expected for this phase:

| Migration | Purpose |
| --- | --- |
| `automation/0003_automationexecution_client_and_more.py` | Execution ownership/client fields, Phase 3 base. |
| `automation/0004_browser_automation.py` | Allowlists, artifacts and browser fields. |
| `automation/0005_phase5_execution_reliability.py` | Worker tokens, heartbeats, dispatch failure, failure history. |
| `automation/0006_actionexecution_and_more.py` | `ActionExecution` model, unique `(execution, action_index)` constraint, idempotency key, action indexes. |

Phase 5.3 also adds two choices-only migrations that were missing from committed
models: `branding/0023_alter_brandcollection_category.py` and
`community/0008_alter_onboardingsession_package_type.py`. `sqlmigrate` confirms
both produce no SQL; they clear `makemigrations --check --dry-run` drift without
changing data.

Migration `0006_actionexecution_and_more.py` **must be applied before enabling
any code or worker that writes `ActionExecution`**. There is no automatic
backfill; legacy rows are seeded from existing checkpoints when first processed.
Apply all migrations as a separate deployment step, verify them, then start
workers.

## 5. Redis setup

- Use a password-protected Redis instance on a private network; do not publish
  port `6379`.
- Use separate logical databases for broker, results and cache (Compose uses
  `0`, `1`, `2` respectively).
- Enable persistence (`appendonly yes`) and monitor memory.
- Redis connectivity alone does **not** prove Celery worker health. Use the
  health check with `--check-broker` and verify worker ping/inspection results.

## 6. Migration-first deployment sequence

```bash
# 1. Take a verified database backup/snapshot first.
# 2. Export secrets through the platform secret manager (never in Git). Include
#    DJANGO_ENV, SECRET_KEY, ALLOWED_HOSTS, SITE_URL, CSRF_TRUSTED_ORIGINS,
#    TRUSTED_PROXY_SSL, SECURE_SSL_REDIRECT, DATABASE_URL/POSTGRES_*,
#    REDIS_PASSWORD, CELERY_BROKER_URL, CELERY_RESULT_BACKEND, REDIS_URL and
#    AUTOMATION_CREDENTIAL_ENCRYPTION_KEY.
# 3. Validate the fully interpolated Compose file without printing secret values.
docker compose -f docker-compose.automation.prod.yml config >/dev/null
# 4. Build the images.
docker compose -f docker-compose.automation.prod.yml build web browser-worker

# 5. Apply migrations and one-time initialization as a dedicated job. The image
#    no longer migrates on start; this service runs
#    `migrate --noinput && initialize_onwebapp --skip-migrate`.
docker compose -f docker-compose.automation.prod.yml --profile migrate run --rm migrate

# 6. Verify Django and migration state.
docker compose -f docker-compose.automation.prod.yml run --rm web \
  python manage.py check
docker compose -f docker-compose.automation.prod.yml run --rm web \
  python manage.py makemigrations --check --dry-run

# 7. Start web, the standard and browser workers, and Beat.
#    Beat is required for automatic recovery and the other periodic tasks.
docker compose -f docker-compose.automation.prod.yml up -d web worker browser-worker beat
```

Beat is part of the default Compose topology and needs no profile. Run exactly
one Beat instance; multiple schedulers would duplicate every periodic task,
including recovery. The recovery task is idempotent, but duplicate schedules are
still operationally incorrect.

Rollback sequence: stop workers first, then stop web, restore the database
snapshot, and redeploy the previous image tag. Do not roll back code while newer
workers are still running against the newer schema. Because earlier code does
not understand `ActionExecution`, a schema rollback must be paired with a code
rollback and reviewed against the backup.

## 7. Health checks and operations

Non-mutating health check:

```bash
python manage.py automation_healthcheck --json
python manage.py automation_healthcheck --check-broker --json
python manage.py automation_healthcheck --check-broker --strict
```

States are `healthy`, `degraded`, `unavailable` and `not verifiable`. Without
`--check-broker`, broker/worker/browser checks are explicitly `not verifiable`.
Redis reachability never produces a healthy worker result; Celery ping and
inspection are required. The migration check reports both pending automation
migrations and a recorder/schema mismatch (missing `ActionExecution` table or
stale execution columns). The command emits environment variable **names**, never
values, and never writes execution data.

Celery Beat runs stale/undelivered/due-retry recovery automatically every five
minutes through `automation.recover_stale_executions`. The management command
below remains available for inspection and manual intervention:

```bash
# Inspect candidate recovery rows without changing them.
python manage.py requeue_stale_executions --dry-run

# Run one recovery pass manually. Escalates unresolved actions to review.
python manage.py requeue_stale_executions

# Encrypt legacy credentials after the dedicated key is configured.
python manage.py encrypt_automation_credentials
```

Worker restart:

1. Stop the affected worker with a grace period so in-flight tasks can finish.
2. Start the replacement worker on the same queue and hostname prefix.
3. Run `automation_healthcheck --check-broker --strict`.
4. Use `requeue_stale_executions --dry-run` before any non-dry recovery.
5. Review `needs_review` actions in the internal operations console; never
   auto-retry uncertain actions.

## 8. Artifact storage

Screenshots are stored under `AUTOMATION_ARTIFACT_ROOT` through
`automation/execution/artifacts.py`. Mount a persistent volume there. The path
must not be served by `MEDIA_URL`. Web and browser workers need write access;
the standard worker only needs read access for log/audit paths. Back up this
volume together with the database because artifact rows reference storage keys.

All application images use the fixed non-root identity `10001:10001` (the
existing browser UID/GID). The `artifact-init` one-shot service runs as root only
to `chown 10001:10001` the shared volume and `chmod 0750` it before web/browser
start. `Dockerfile` also creates the artifact root with that ownership so a new
named volume inherits it. Keep the volume private; do not share it with
PostgreSQL, Redis, the reverse proxy or unrelated containers. The web image
pre-creates `/app/staticfiles`, `/app/media` and `/app/private_media` owned by
`10001:10001`; if you bind-mount host directories over them, set the same
ownership on the host. `.dockerignore` excludes `.env`, `db.sqlite3`, `media`,
`private_media` and `staticfiles`, so local secrets and private artifacts are not
baked into image layers; do not remove those entries.

When upgrading a deployment whose artifact volume or bind-mounted media
directories were created by the previous root-running image, perform a one-time
recursive `chown -R 10001:10001` on those paths (and `chmod 0750` on the artifact
root) before starting the non-root services. New volumes inherit the image
ownership, but existing files may still be root-owned.

Both the default image command and the Compose web/worker/beat commands leave
migrations out. Only the `migrate` profile runs `migrate` and
`initialize_onwebapp`. Do not restore migrations to the Dockerfile `CMD`, or two
replicas may race on schema changes.

## 9. Security and network requirements

- Public traffic terminates TLS at the existing reverse proxy. Set
  `TRUSTED_PROXY_SSL=True` only when that proxy overwrites
  `X-Forwarded-Proto`; this makes Django set `SECURE_PROXY_SSL_HEADER`. Then set
  `SECURE_SSL_REDIRECT=True` and the HSTS variables. Django refuses SSL redirect
  without a trusted proxy, which prevents Coolify/Traefik redirect loops. Do not
  trust a client-supplied forwarded header.
- Production settings are fail-safe at import time: no insecure `SECRET_KEY`
  fallback, `DEBUG=False`, explicit `ALLOWED_HOSTS`, HTTPS `SITE_URL`, HTTPS CSRF
  origins, secure cookies, PostgreSQL required, dedicated credential encryption
  key required, and Celery/broker required. Development keeps HTTP/SQLite
  defaults.
- Resend/SMTP resolution is unchanged; missing production email settings still
  produce the existing warning rather than a credential value in logs.
- Keep internal RPA views staff-only. Customers do not receive bot
  configuration, credentials or internal operations access.
- SSRF protection blocks loopback, private, link-local and cloud metadata
  addresses by default. Keep `AUTOMATION_ALLOW_PRIVATE_OUTBOUND=False`.
- DNS rebinding cannot be fully prevented inside application code because
  resolution and connection are separate. Deploy an egress proxy/firewall that
  permits only approved destinations and ports; this is a required external
  control, not an application-only guarantee.
- Browser route interception is installed before page creation in the controlled
  fixture test. Production allowlists are per customer/hostname and must be
  reviewed before enabling new browser workflows.
- Logs and action records pass through central redaction helpers. Do not log
  request bodies, credentials or full URLs.
- Web, standard worker, migration, Beat and browser containers all run as the
  fixed non-root user `10001:10001`. The Docker image sets `USER appuser`; Compose
  also pins `user: "10001:10001"` per service so a build regression cannot
  silently restore root.
- The browser worker runs read-only, with `cap_drop: ALL`,
  `no-new-privileges`, a private `/tmp` tmpfs and no exposed debugging port. Keep
  it off the public network. It receives the `x-browser-env` allowlist, not the
  web/worker environments: no Stripe, Resend/SMTP or other unrelated application
  secrets. `migrate` and `beat` use the reduced `x-control-env` group and receive
  no application secrets either.
- Do not add payment/e-mail secrets to the browser service for convenience. Use a
  separate standard-queue workflow for those actions.

## 10. Known limitations

- No exactly-once external side-effect guarantee is claimed. Succeeded action
  rows are authoritative and uncertain outcomes go to `needs_review`.
- Duplicate Celery delivery is bounded by execution claims, action-state CAS and
  stable idempotency keys; it is not deduplicated by the broker.
- `0006` has no historical data backfill. Existing checkpoints seed action rows
  lazily on first processing.
- Redis result visibility and worker crash recovery depend on broker/worker
  configuration; run the health check and recovery command as separate
  operational steps.
- The `Dockerfile` runtime command is now Gunicorn only; migrations and
  `initialize_onwebapp --skip-migrate` run in the explicit `migrate` profile
  service. Coolify or other platforms must run an equivalent one-off migration
  job before starting web/workers, and must not override the container command to
  migrate on every boot.
- A browser workflow that also contains an email action will fail that email step
  in the browser worker because SMTP/Resend secrets were deliberately removed.
  Split browser and email work into separate workflows/executions.
- Production SSL redirect/HSTS are now explicit environment settings, but they
  have not been exercised behind a real Coolify/Traefik proxy. Staging must
  verify that the proxy overwrites `X-Forwarded-Proto` before enabling
  `SECURE_SSL_REDIRECT`.
- Local Docker, PostgreSQL, Redis, Celery and Chromium were unavailable during
  Phase 5.3, so container builds and live integration results remain pending.

## 11. Coolify compatibility

Coolify can deploy the same images and services, but do not assume this Compose
file is used verbatim:

- Map each Compose service to a separate Coolify service with the same image,
  environment and command.
- Put PostgreSQL and Redis on Coolify's private network; never expose them.
- Configure the browser worker as a separate service using `Dockerfile.browser`
  and `AUTOMATION_BROWSER_WORKER=True`. Give it only the variables listed in
  `x-browser-env`; do not copy the web service's full environment or its Stripe,
  Resend and SMTP secrets.
- Run `migrate` as a one-off/deployment command before starting web and workers.
  Keep the image default command as Gunicorn only.
- Run every application service as user/group `10001:10001`. If Coolify creates
  volumes as root, run a one-off `chown 10001:10001`/`chmod 0750` step (equivalent
  to `artifact-init`) before web/browser start.
- Mount the same persistent artifact volume path in web and browser services.
- Configure resource limits, restart policies, health checks and secret
  references in Coolify's UI, since Compose `deploy` keys may be ignored.
- Use Coolify's TLS termination for HTTPS. Configure Coolify to overwrite
  `X-Forwarded-Proto`, then set `DJANGO_ENV=production`, `DEBUG=False`,
  `TRUSTED_PROXY_SSL=True`, `SECURE_SSL_REDIRECT=True`, an explicit HTTPS
  `SITE_URL` and `CSRF_TRUSTED_ORIGINS`. Do not set `TRUSTED_PROXY_SSL=True`
  unless the proxy guarantees that header.
- Do not run multiple Beat instances.

## 12. Phase 5.3 repair record

### Root causes found

1. **SQLite schema drift:** the local database is the correct file
   (`BASE_DIR/db.sqlite3`; `.env` has no `DATABASE_URL`). Its migration recorder
   stopped at `automation.0004`, while `0005` and `0006` existed on disk. The
   `automation_automationexecution` table was missing the `0005` columns and the
   `automation_actionexecution` table did not exist. This was an ordinary
   unapplied-migration state, not a recorder/schema mismatch and not a different
   database file.
2. **Health-check blind spot:** `Migration.name` does not include the app label.
   The health check filtered pending migrations with
   `name.startswith('automation.')`, so it never reported `0005`/`0006`.
3. **Model/migration drift outside automation:** `branding.BrandCollection.category`
   and `community.OnboardingSession.package_type` choice lists had changed in
   committed models without matching migration files, so
   `makemigrations --check --dry-run` failed.
4. **Production settings were permissive:** insecure `SECRET_KEY` fallback,
   `DEBUG=True` default, no PostgreSQL enforcement, no HSTS/SSL redirect, and
   unconditionally trusted `X-Forwarded-Proto`.

### Repairs performed

- Fixed the health-check pending-migration label construction and its unit test.
- Backed up `db.sqlite3` to the local temp directory, then applied the real
  migrations with `python manage.py migrate --noinput`. No database was deleted,
  no table was dropped, no migration was faked and no history was reset.
- Added `branding/0023_alter_brandcollection_category.py` and
  `community/0008_alter_onboardingsession_package_type.py`; both are choices-only
  no-op migrations and were applied normally.
- Rewrote production settings around explicit `DJANGO_ENV`, fail-fast validation,
  secure cookies, HTTPS/HSTS and opt-in trusted-proxy header handling.
- Updated `docker-compose.automation.prod.yml` and `.env.example` with the new
  environment variables.

### SQLite verification and recovery procedure

After repair, the recorder contains `automation.0001`–`0006`,
`automation_actionexecution` exists with `action_index`, `idempotency_key` and
`state`, and `automation_automationexecution` contains `dispatch_failed`,
`failure_history`, `last_heartbeat_at`, `operator_retry_count` and
`worker_token`. Execution row count remained 0. The health check now reports
`migrations: healthy` with `all migrations applied and schema verified`.

For a similar deployment that has not applied `0005`/`0006`:

```bash
# 1. Back up the current database file/snapshot first.
cp db.sqlite3 /secure/backup/db.sqlite3.before-automation-migrations
# 2. Inspect the recorder and schema before changing anything.
python manage.py showmigrations automation
python manage.py automation_healthcheck --json
# 3. Apply the real migrations; never use --fake as a shortcut.
python manage.py migrate --noinput
# 4. Verify recorder, schema and health.
python manage.py showmigrations automation
python manage.py makemigrations --check --dry-run
python manage.py automation_healthcheck --json
```

### Static PostgreSQL review

Migrations use Django ORM fields (`JSONField`, `DateTimeField`,
`UniqueConstraint`, partial `UniqueConstraint` with `condition=Q(...)`), which
are supported by PostgreSQL. `ActionExecution` has both a unique
`idempotency_key` and a `UniqueConstraint(execution, action_index)`. Claims and
action transitions use conditional `UPDATE ... WHERE` plus worker tokens; this
was retained instead of `select_for_update()` so SQLite does not silently lose
the guarantee. Recovery commands document that SQLite `select_for_update()` is a
no-op. No PostgreSQL-specific SQL was added. Live PostgreSQL integration tests
exist in `automation/test_postgres_integration.py` but remain gated/skipped
until a real database is available.

### Validation limits

Docker/Compose, PostgreSQL, Redis, Celery workers, queue isolation and real
Chromium execution were **not** executed in Phase 5.3 because that
infrastructure is unavailable locally. No production deploy, worker enablement,
credential rotation, customer email or external transaction was performed. The
known protected-template assertion failure is unrelated to these repairs and
was left untouched.

### Exact staging deployment commands

Run these on the staging host with secrets supplied by the platform secret
manager, not committed to Git:

```bash
export SECRET_KEY='<managed secret>'
export ALLOWED_HOSTS='staging.example.test'
export SITE_URL='https://staging.example.test'
export CSRF_TRUSTED_ORIGINS='https://staging.example.test'
export DJANGO_ENV='staging'
export DEBUG='False'
export TRUSTED_PROXY_SSL='True'
export SECURE_SSL_REDIRECT='True'
export POSTGRES_DB='onwebapp'
export POSTGRES_USER='<managed user>'
export POSTGRES_PASSWORD='<managed secret>'
export REDIS_PASSWORD='<managed secret>'
export AUTOMATION_CREDENTIAL_ENCRYPTION_KEY='<managed Fernet key>'

python manage.py check
python manage.py makemigrations --check --dry-run
python manage.py test automation rpa_dashboard workload -v 1

docker compose -f docker-compose.automation.prod.yml config >/dev/null
docker compose -f docker-compose.automation.prod.yml build web browser-worker
docker compose -f docker-compose.automation.prod.yml --profile migrate run --rm migrate
docker compose -f docker-compose.automation.prod.yml up -d web worker browser-worker beat
docker compose -f docker-compose.automation.prod.yml exec web python manage.py automation_healthcheck --check-broker --strict
docker compose -f docker-compose.automation.prod.yml exec web python manage.py requeue_stale_executions --dry-run
```

Beat starts with the production stack and must run as exactly one instance. If
Beat is unavailable, automatic recovery stops; run the recovery command from
cron/systemd as a temporary fallback and alert on its output. Never run more than
one Beat instance or duplicate recovery schedule.
