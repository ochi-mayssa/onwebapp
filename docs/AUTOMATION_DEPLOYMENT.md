# Automation Execution & Billing — Deployment Notes

This document describes the production requirements for the `automation` app. It
records what is **actually present in the repository** and what still has to be
configured manually. It is not a statement that production is ready.

Phase 5 reliability hardening is documented in
[`docs/PHASE5_PRODUCTION_READINESS.md`](PHASE5_PRODUCTION_READINESS.md). The
repository now includes atomic claims, ownership tokens, heartbeats,
dispatch-failure recovery, bounded operator retries, and a non-mutating health
check. These are code controls, not deployed infrastructure.

Phase 3 browser RPA has additional requirements in
[`docs/BROWSER_AUTOMATION.md`](BROWSER_AUTOMATION.md), including a dedicated
Chromium/Celery worker, queue isolation, private artifact storage and network
egress policy.

## 1. Current repository findings (verified 2026-10-26)

| Area | Finding |
| --- | --- |
| Coolify config | No Coolify service definition, `docker-compose.yml`, or `coolify.json` is present in the repository. |
| Dockerfile | Runs one Gunicorn process (`--workers 1 --threads 8`) as non-root `appuser` UID/GID `10001:10001`. It no longer migrates or initializes on startup; no worker or beat process. |
| `nixpacks.toml` | Only starts Gunicorn. No worker or beat process. |
| Celery app | `websity_project/celery.py` exists and auto-discovers tasks. |
| Celery default | `USE_CELERY=False` unless set in the environment. `CELERY_BROKER_URL` defaults to `redis://localhost:6379/0`. |
| Automation mode | `AUTOMATION_EXECUTION_MODE` defaults to `celery` when `USE_CELERY=True`, otherwise `inline`. |
| Redis | No Redis service is defined in the repository. `REDIS_URL` is optional and only changes Channels/cache behavior. |
| Worker / beat | Configured in `docker-compose.automation.prod.yml`; not started by `Dockerfile` or `nixpacks.toml`. Beat is required for scheduled recovery. |
| Existing payments Stripe | `payments.views.webhook` exists for the legacy user subscription flow. It is separate from automation billing and does not deduplicate provider events. |
| Automation billing | Uses the existing `automation.Plan`, `Subscription`, `BillingEvent`, and `UsageRecord` models, with a provider adapter in `automation/billing/`. |

**Conclusion:** the current repository cannot process asynchronous automation
executions in production. Until Redis + a Celery worker (and exactly one beat
instance for scheduled recovery) are configured in Coolify,
`AUTOMATION_EXECUTION_MODE` must not be left at `inline` in production. Inline mode runs inside the web request and is
a local-development/testing fallback only.

## 2. Required Coolify services

Create these as separate processes/services (or as separate Coolify "services"
inside the same project):

1. **Web** — existing Dockerfile/Gunicorn process.
2. **Redis** — a persistent Redis 7 service (or managed Redis).
3. **Celery worker** — the automation task consumer.
4. **Celery beat** — required. It runs stale/undelivered/due-retry execution
   recovery every five minutes (`automation.recover_stale_executions`) and the
   other jobs in `CELERY_BEAT_SCHEDULE`. Run exactly one Beat instance. Manual
   `requeue_stale_executions --dry-run` remains available for inspection.
5. **Migration job** — a required one-off command run before web/worker start:
   `python manage.py migrate --noinput && python manage.py initialize_onwebapp --skip-migrate`.
   The Dockerfile default command no longer runs either command.

Web, worker, Beat, migration and browser use the same code image but **not** the
same environment. In `docker-compose.automation.prod.yml`:

- `migrate` and `beat` receive only Django core, PostgreSQL, broker and automation
  credential settings (`x-control-env`).
- `web` receives the full application environment (`x-web-env`), including
  Stripe, Resend/SMTP, CSRF/proxy/HSTS and client-reporting flags.
- `worker` receives automation/email settings but no Stripe or web-only flags
  (`x-worker-env`).
- `browser-worker` receives only execution/browser settings (`x-browser-env`).

All application containers run as the fixed non-root user `10001:10001`.
`automation/test_container_security.py` enforces these boundaries.

## 3. Required environment variables

Values in angle brackets are supplied by the operator. Do not commit real values.

| Variable | Required | Purpose |
| --- | --- | --- |
| `SECRET_KEY` | yes | Existing Django secret. |
| `DEBUG` | yes | Must be `False` in production. |
| `ALLOWED_HOSTS` | yes | Production hosts. |
| `DATABASE_URL` | yes | PostgreSQL connection string. |
| `SITE_URL` | yes | Absolute URL used for Stripe return URLs. |
| `USE_CELERY` | yes | Set `True` in production. |
| `CELERY_BROKER_URL` | yes | Redis broker, e.g. `redis://<redis-host>:6379/0`. |
| `CELERY_RESULT_BACKEND` | recommended for task runners | Redis result backend. Web, worker and browser only; Beat/migrate use the broker default. |
| `REDIS_URL` | recommended for web/worker | Same Redis URL; used by Channels/cache. Omit it from Beat, migrate and the browser worker. |
| `AUTOMATION_EXECUTION_MODE` | yes | `celery` in production. |
| `AUTOMATION_CREDENTIAL_ENCRYPTION_KEY` | yes | Fernet key for integration credentials. Generate once and store in the secret manager. |
| `STRIPE_SECRET_KEY` | yes, for billing (web only) | Existing Stripe secret key. Do not give it to worker/Beat/migrate/browser. |
| `STRIPE_PUBLISHABLE_KEY` | recommended (web only) | Existing Stripe publishable key. |
| `AUTOMATION_STRIPE_WEBHOOK_SECRET` | yes, for automation billing (web only) | Signing secret for the `/automation/billing/webhook/stripe/` endpoint. If omitted it falls back to `STRIPE_WEBHOOK_SECRET`, which is only correct if both endpoints share the same secret (usually they do not). |
| `AUTOMATION_EXECUTION_TIMEOUT_SECONDS` | optional | Default `60`. |
| `AUTOMATION_MAX_EXECUTION_ATTEMPTS` | optional | Default `3`; bounded in-task retries per execution attempt. |
| `AUTOMATION_MAX_OPERATOR_RETRIES` | optional | Default `2`; hard cap on staff-initiated retries per execution. Keep small because the failed step may be non-idempotent. |
| `AUTOMATION_STALE_EXECUTION_SECONDS` | optional | Default `900`. A `running` row whose heartbeat is younger than this is never executed twice; keep above the Celery task time limit. |
| `AUTOMATION_RETRY_BACKOFF_SECONDS` | optional | Default `2`. |
| `AUTOMATION_MAX_STEPS` | optional | Default `20`. |
| `AUTOMATION_MAX_PAYLOAD_BYTES` | optional | Default `65536`. |
| `AUTOMATION_MAX_EMAIL_RECIPIENTS` | optional | Default `20`. |
| `AUTOMATION_OUTBOUND_TIMEOUT_SECONDS` | optional | Default `10`. |
| `AUTOMATION_MAX_HTTP_RESPONSE_BYTES` | optional | Default `1048576`. |
| `AUTOMATION_ALLOWED_OUTBOUND_PORTS` | optional | Default `80,443,8443`. |
| `AUTOMATION_ALLOW_PRIVATE_OUTBOUND` | optional | Must remain `False` in production. |
| `AUTOMATION_WEBHOOK_MAX_BODY_BYTES` | optional | Default `1048576`. |
| `EMAIL_*` / `RESEND_API_KEY` | for email action (web and standard worker) | Existing Resend SMTP configuration (see `docs/RESEND_SETUP.md`). Not given to Beat, migrate or the browser worker. |

Generate the credential key once:

```bash
python -c "from cryptography.fernet import Fernet; print(Fernet.generate_key().decode())"
```

Store it as a secret. Rotating it makes existing `IntegrationConnection`
ciphertext unreadable; re-save credentials after rotation. Never put the key in
`SECRET_KEY`.

Production (`DEBUG=False`) refuses to derive a key from `SECRET_KEY`. Only local
development may omit the variable, in which case a development-only key is
derived and a warning is logged.

## 4. Exact process commands

Web (existing image):

```bash
gunicorn websity_project.wsgi:application --bind 0.0.0.0:8000 --workers 2 --threads 8 --timeout 120
```

Celery normal worker (Linux production; email/HTTP automation and other tasks):

```bash
celery -A websity_project worker -l info --concurrency=2
```

Do **not** give the normal worker the `browser` queue. Browser jobs are routed
separately by `dispatch_execution()`. Use the `Dockerfile.browser` service for
them; it sets `AUTOMATION_BROWSER_WORKER=True`, consumes only
`AUTOMATION_BROWSER_QUEUE` (default `browser`), and uses `--concurrency=1` with
`--max-tasks-per-child=20`.

On Windows development only, prefork is unavailable; use `--pool=solo`. Do not
use `solo` as the production worker command.

Celery beat (required for scheduled recovery and the other periodic tasks;
exactly one instance):

```bash
celery -A websity_project beat -l info \
  --pidfile=/tmp/celerybeat.pid \
  --schedule=/tmp/celerybeat-schedule
```

One-off migration and initialization (run once before web/workers):

```bash
python manage.py migrate --noinput
python manage.py initialize_onwebapp --skip-migrate
python manage.py check --deploy
```

Encrypt any legacy plaintext integration credentials after setting the key:

```bash
python manage.py encrypt_automation_credentials --dry-run
python manage.py encrypt_automation_credentials
```

Recover executions abandoned by a crashed worker, lost broker publish, or lost
scheduled retry. Celery Beat runs this automatically every five minutes; the
command below is for inspection or manual recovery. It never touches live rows
with a recent heartbeat:

```bash
python manage.py requeue_stale_executions --dry-run
python manage.py requeue_stale_executions --limit 100
```

Non-mutating application health check (reports configuration, database, stuck
rows, undelivered rows, private artifact storage, credential key, and browser
worker state; it never starts a worker, launches Chromium, writes files, or
changes database rows):

```bash
python manage.py automation_healthcheck
python manage.py automation_healthcheck --check-broker --json
python manage.py automation_healthcheck --check-broker --strict
```

Redis health / worker check:

```bash
redis-cli -u "$CELERY_BROKER_URL" ping
celery -A websity_project inspect ping
```

## 5. Stripe webhook configuration

Create a Stripe endpoint:

```text
https://<your-domain>/automation/billing/webhook/stripe/
```

Subscribe at minimum to:

- `checkout.session.completed`
- `customer.subscription.created`
- `customer.subscription.updated`
- `customer.subscription.deleted`
- `customer.subscription.paused`
- `customer.subscription.resumed`
- `invoice.paid`
- `invoice.payment_succeeded`
- `invoice.payment_failed`
- `invoice.payment_action_required`

Copy that endpoint's signing secret into
`AUTOMATION_STRIPE_WEBHOOK_SECRET`. Do not reuse the legacy payments endpoint
secret unless it is genuinely the same endpoint.

The checkout success URL only renders a message. It never grants access. Access
is granted exclusively by a signature-verified, deduplicated webhook that
maps the provider event to the local subscription.

## 6. Manual verification checklist (do not skip)

- [ ] Redis reachable from the worker container.
- [ ] `celery -A websity_project inspect ping` returns a pong.
- [ ] Worker logs show `automation.execute_workflow` registered.
- [ ] `AUTOMATION_EXECUTION_MODE=celery` and `USE_CELERY=True`.
- [ ] `AUTOMATION_CREDENTIAL_ENCRYPTION_KEY` set and backed up.
- [ ] Stripe webhook signature secret is for the automation endpoint.
- [ ] Test mode: trigger a workflow and confirm `AutomationExecution.status` reaches
      `succeeded` through the worker, not inline.
- [ ] Test mode: duplicate webhook delivery produces one `BillingEvent` row.
- [ ] Test mode: failed payment moves the subscription to `past_due` and blocks
      new executions.
- [ ] Test mode: change `AUTOMATION_MAX_EXECUTION_ATTEMPTS` and confirm retries are
      bounded.
- [ ] `python manage.py automation_healthcheck --check-broker --strict` passes in
      every automation service, with `--json` captured for the deployment log.
- [ ] A duplicate Celery delivery of one `AutomationExecution.id` produces one
      set of side effects (verify in staging with a harmless action).
- [ ] `requeue_stale_executions --dry-run` reports zero stuck/undelivered rows
      after a normal worker restart.
- [ ] Retry a failed internal execution twice and confirm the third attempt is
      refused by `AUTOMATION_MAX_OPERATOR_RETRIES`.
- [ ] Run `python manage.py test automation automation.test_reliability rpa_dashboard workload`.

## 7. Known limitations / decisions still required

- **No Coolify definition in the repo:** `docker-compose.automation.prod.yml` is a
  production-oriented Compose topology, but Coolify service definitions remain
  outside this repository and must be created in the Coolify UI. See
  [`docs/AUTOMATION_PRODUCTION_DEPLOYMENT.md`](AUTOMATION_PRODUCTION_DEPLOYMENT.md)
  for the required adaptations.
- **Inline mode risk:** if `USE_CELERY` is false in production and the operator
  explicitly sets `AUTOMATION_EXECUTION_MODE=inline`, execution happens in the web
  worker. This is documented but not enforced as a startup error.
- **DNS rebinding:** outbound URL validation resolves the host and rejects
  private/loopback/link-local/reserved addresses, and re-validates redirects. A
  determined DNS-rebinding attack between resolution and connection is mitigated
  only by running egress through a policy-enforcing proxy.
- **Retry semantics:** completed steps are checkpointed and skipped on retry. A
  durable `ActionExecution` row now records each logical action; succeeded rows
  are authoritative even if the execution checkpoint is stale. A crash after an
  external side effect with an uncertain outcome is marked `outcome_unknown` or
  `needs_review` and is never auto-replayed. Operator retries require explicit
  server-side confirmation for uncertain actions. HTTP actions reuse a stable
  `Idempotency-Key`; SMTP cannot be made exactly-once, and no exactly-once
  guarantee is claimed for either transport.
- **Usage billing:** one accepted execution consumes one quota unit even if the
  action later fails. This is an explicit product decision, not a refund model.
- **Stripe event ordering:** the adapter applies events in arrival order. Stripe
  normally delivers in order, but a delayed older `customer.subscription.updated`
  event could overwrite a newer state. Add provider event timestamps/version
  comparison before relying on strict ordering.
- **Legacy payments webhook:** `payments.views.webhook` still exists and lacks the
  deduplication used by automation billing. It was intentionally not rewritten
  because it drives a separate user-plan flow. Unifying the two billing systems
  needs a product decision.
- **Pending unrelated migrations:** `makemigrations --check` reports pre-existing
  pending migrations in `branding` and `community`, unrelated to this change. Do
  not deploy the automation migration alongside unplanned unrelated migrations
  without review.

### Phase 5 verified code controls (2026-11-23)

These controls are present in code and covered by tests; they are not a claim
that Redis, Chromium, workers, or private storage have been deployed:

- `AutomationExecution` has `worker_token`, `last_heartbeat_at`,
  `failure_history`, `operator_retry_count`, `dispatch_failed`, and an index on
  `(status, last_heartbeat_at)` (migration `0005_phase5_execution_reliability`).
- Claims are single conditional `UPDATE ... WHERE` operations, so duplicate
  Celery deliveries cannot both execute side effects. This is required because
  SQLite makes `select_for_update()` a no-op; the same pattern remains correct on
  PostgreSQL.
- Every step heartbeat and rechecks ownership immediately before and after the
  external action. A superseded worker cannot checkpoint or finish the row.
- Terminal failures append a bounded, redacted `failure_history` while
  `ExecutionLog` remains the detailed audit trail.
- A publish failure after the queued row commits sets `dispatch_failed=True`
  instead of stranding the row.
- Operator retries are capped by `AUTOMATION_MAX_OPERATOR_RETRIES` (default `2`),
  excluded for browser workflows, and only allowed for a small set of transient
  transport failures. Failed-step replay is still possible; see section 7.
- Cross-origin redirects drop `Authorization`, caller-defined credential
  headers, cookies, and idempotency keys.
- `Dockerfile.browser` sets `AUTOMATION_BROWSER_WORKER=True` and isolates the
  browser queue. Its Compose service uses the `x-browser-env` allowlist, so it
  does not receive Stripe, Resend/SMTP, CSRF/proxy or unrelated secrets. A browser
  workflow that also contains an email action must be split into separate
  executions.
- Web, worker, migration, Beat and browser containers run as `10001:10001`.
  Migrations are a dedicated one-off service, not part of the image start
  command.
