# Phase 5 / 5.1 — Production Readiness, Reliability and Recovery

This document separates **code controls verified in this repository** from
**infrastructure that must be configured and verified in the target
environment**. It does not deploy services, enable Celery in production, modify
production environment variables, or claim that real Chromium/Redis integration
was verified locally.

Phase 5.1 extends the Phase 5 execution engine with durable per-action identity
and state. It prevents ordinary recovery, duplicate Celery deliveries, and
automatic retries from replaying an external action whose outcome is complete
or uncertain. It does **not** claim exactly-once delivery: stable keys and
provider idempotency reduce risk only when the external provider honors them.

## Verified environment limitations (local verification host)

Checked directly on 2026-11-23:

- `docker --version` → command not found.
- TCP connect to `127.0.0.1:6379` → error `10035` (Redis refusing/unavailable).
- `importlib.util.find_spec('playwright')` → `False`.
- `from playwright.sync_api import sync_playwright` → `ModuleNotFoundError`.
- Celery Python package is installed (`5.6.3`), but no broker/worker was running.

Therefore `automation.test_browser.RealPlaywrightFixtureTests` was **not run**;
it is gated by `@skipUnless(...)` and reported as skipped. No real browser or
Redis end-to-end result is claimed here.

## Verified code controls

| Control | Implementation |
| --- | --- |
| Single-execution claim | `automation/execution/engine.py::_claim_execution` uses one conditional `UPDATE ... WHERE` on status/heartbeat/attempt count. No `select_for_update()` dependency, so it is correct on SQLite and PostgreSQL. |
| Duplicate delivery guard | `run_execution()` exits immediately for live `running` rows and for any second claim that loses the CAS race. |
| Durable action identity | `ActionExecution` stores one row per `(execution, action_index)` with a stable `act-<hash>` key derived from execution key, approved version, index, and action type. Duplicate deliveries and retries reuse that identity. |
| Action state CAS | `pending`, `running`, `succeeded`, `failed`, `outcome_unknown`, and `needs_review` transitions use conditional `UPDATE ... WHERE` checks on state and worker token; no SQLite row locks are required. |
| Action-before-checkpoint durability | A successful action is marked `succeeded` before the execution-level result checkpoint. Recovery trusts the action row, so a lost execution checkpoint does not replay the side effect. |
| Worker ownership | `worker_token` is rotated on claim; heartbeats, `_owned_update()`, and per-action leases gate every step, checkpoint, and terminal write. |
| Heartbeat-based staleness | `last_heartbeat_at` with fallback to `started_at` for legacy rows; stale rows can be recovered only after the configured window. |
| Timeout accounting | Timeouts are checked before steps **and** after a completed step; the completed step is checkpointed so its side effect is not replayed. |
| Failure history | Bounded append-only `failure_history` on `AutomationExecution`; `ExecutionLog` remains the detailed redacted audit trail, and `ActionExecution` records per-action classification and sanitized metadata. |
| Ambiguous outcome guard | Uncertain HTTP responses/exceptions and all SMTP exceptions set `outcome_unknown` (later `needs_review`) and are never automatically retried. Recovery escalates them instead of dispatching. |
| HTTP retry policy | The stable action key is sent only to the authorized endpoint and is dropped on cross-origin redirects. GET/HEAD preserve safe retries. Mutating methods require an approved workflow `retry_safety` of `provider_idempotency` or `safe` for automatic retry; `none`/unspecified execute once and do not auto-retry. |
| Email acceptance | Email intent is recorded before send, a client `Message-ID` is generated for correlation, provider IDs are stored when available, and only confirmed acceptance is treated as success. |
| Dispatch failure recovery | Broker publish failure after row commit sets `dispatch_failed=True`; recovery redispatches only when no unresolved action exists. |
| Bounded operator retry | `AUTOMATION_MAX_OPERATOR_RETRIES` default `2`; only internal, approved, non-browser, eligible failures. Side-effect-risk retries require the exact server-side confirmation `I understand this may repeat an external side effect.`; only non-succeeded action rows are reset to `pending` with their stable keys preserved, and all attempts are retained in failure history and audit logs. |
| Redirect credential safety | `safe_http_request()` drops `Authorization`, `Cookie`, `Proxy-Authorization`, `X-Api-Key`, `X-AUTH-TOKEN`, CSRF headers, idempotency keys, and caller-supplied credential headers on cross-origin redirects. |
| Browser route guard | `BrowserSession.start()` registers the Playwright route guard before `new_page()`. |
| Staff-only monitoring | Operations helpers and dashboard context are scoped to `execution_context='internal'`; all state-changing views remain staff-only POST with CSRF. |
| Needs-review visibility | The internal dashboard shows a needs-review KPI/list and each execution detail page shows durable action states, failure classification, attempt count, and a redacted key prefix. Customer executions are never included. |
| Private artifacts | Screenshots remain under `AUTOMATION_ARTIFACT_ROOT`; templates expose only artifact references, never storage keys or paths. |
| Browser image | `Dockerfile.browser` sets `AUTOMATION_BROWSER_WORKER=True` and consumes only `AUTOMATION_BROWSER_QUEUE` (default `browser`). Its Compose environment is the least-privilege `x-browser-env` allowlist, with no Stripe, Resend/SMTP or unrelated secrets. |
| Container identity | `Dockerfile` and `Dockerfile.browser` run as fixed non-root `appuser` UID/GID `10001:10001`; Compose pins the same user for `migrate`, `web`, `worker`, `beat` and `browser-worker`. |
| Migration boundary | The image `CMD` is Gunicorn only. Only the one-off `migrate` profile runs `migrate --noinput && initialize_onwebapp --skip-migrate`. |
| Service environment split | Each Compose service gets an exact allowlist: `migrate`/`beat` 10 keys (control plane), `web` 33, `worker` 22, `browser-worker` 18, and `artifact-init` none. Stripe is web-only; Resend/SMTP is web+worker; Beat/migrate/browser receive neither. |
| Container check tests | `automation/test_container_security.py` statically verifies the per-service env allowlists, browser worker secret exclusions, required Django/DB/broker/automation settings, Compose structure, non-root users, migration separation, artifact ownership and Beat presence. |

## Required infrastructure (not verified locally)

1. PostgreSQL (recommended) or another durable shared database. The current
   settings default to SQLite; that is why row-lock-free CAS updates are used.
2. Redis 7 broker and result backend, reachable from every worker.
3. One normal Celery worker consuming the default queue. It must **not** set
   `AUTOMATION_BROWSER_WORKER=True` and must **not** consume `browser`.
4. One isolated browser worker built from `Dockerfile.browser`, consuming only
   `AUTOMATION_BROWSER_QUEUE`, with no public port, read-only root filesystem
   where possible, and a persistent private artifact volume. Give it only the
   `x-browser-env` variables; never Stripe, Resend/SMTP or the full web env.
5. Exactly one Celery Beat instance. It runs stale/undelivered/due-retry
   recovery every five minutes via `automation.recover_stale_executions`, plus
   the existing periodic tasks in `CELERY_BEAT_SCHEDULE`.
6. Network-level egress enforcement. Application SSRF validation cannot fully
   prevent DNS rebinding or non-HTTP socket egress.
7. Alerting on recovery failures. The scheduled task logs start, output,
   completion, and failures, and re-raises errors so Celery marks the run failed;
   also monitor needs-review counts and the recovery command output.
8. Non-root runtime identity `10001:10001` on every application container, with
   `staticfiles`, `media`, `private_media` and the private artifact root writable
   only by that user. Run the `artifact-init` ownership step (or an equivalent
   host/volume `chown` with mode `0750`) before web/browser start.
9. A dedicated one-off migration/initialization job. Do not restore
   `manage.py migrate` to the image `CMD` or to web/worker start commands.

## Exact process commands

Web:

```bash
gunicorn websity_project.wsgi:application --bind 0.0.0.0:8000 --workers 2 --threads 8 --timeout 120
```

Normal Celery worker:

```bash
celery -A websity_project worker -l info --concurrency=2
```

Browser Celery worker (in the `Dockerfile.browser` image):

```bash
AUTOMATION_BROWSER_WORKER=True AUTOMATION_EXECUTION_MODE=celery \
celery -A websity_project worker \
  --queue="${AUTOMATION_BROWSER_QUEUE:-browser}" \
  --hostname=browser@%h \
  --concurrency=1 \
  --max-tasks-per-child=20 \
  --soft-time-limit=840 \
  --time-limit=900 \
  --loglevel=info
```

One-off migration, initialization and health:

```bash
python manage.py migrate --noinput
python manage.py initialize_onwebapp --skip-migrate
python manage.py check
python manage.py makemigrations --check --dry-run automation rpa_dashboard
python manage.py automation_healthcheck --check-broker --strict
python manage.py automation_healthcheck --check-broker --json
```

The production Compose file runs the first two commands in its `migrate` profile
service. Web, worker, Beat and browser services never migrate on start.

Migration `automation/0006_actionexecution_and_more.py` creates the
`ActionExecution` table and its constraints. It **must be applied before** code
that writes action state is enabled on workers. There is no data backfill:
pre-5.1 executions are seeded from their existing checkpoints when next run,
and a legacy execution without action rows is treated as side-effect-risky for
operator retry.

Stale/undelivered/due-retry recovery runs automatically every five minutes
through Celery Beat (`automation.recover_stale_executions`). The same logic is
available manually after migrations:

```bash
python manage.py requeue_stale_executions --dry-run
python manage.py requeue_stale_executions --limit 100
```

Recovery never replays a `running`, `outcome_unknown`, or `needs_review` action.
It escalates unresolved actions to `needs_review`, fails the execution with
`action_outcome_unknown`, and prints a separate `needs-review` summary. Safe
`pending` actions on stale rows may still be requeued, and `succeeded` actions
are preserved. Alert on the needs-review count. After checking the external
system, an authorized operator can use the confirmed retry control; only then
are non-succeeded actions reset to `pending` under a fresh bounded budget.

Real Chromium verification in a suitable environment:

```bash
docker build -f Dockerfile.browser -t onwebapp-browser-worker:phase5 .
docker run --rm onwebapp-browser-worker:phase5 python -m playwright --version
docker run --rm onwebapp-browser-worker:phase5 \
  python -c "from playwright.sync_api import sync_playwright; p=sync_playwright().start(); print(p.chromium.executable_path); p.stop()"
python manage.py test automation.test_browser.RealPlaywrightFixtureTests -v 2
```

Redis/worker inspection:

```bash
redis-cli -u "$CELERY_BROKER_URL" ping
celery -A websity_project inspect ping
celery -A websity_project inspect active_queues -d browser@<container-hostname>
```

## Test results recorded for Phase 5 / 5.1

- `python manage.py check`: 0 issues.
- `python manage.py makemigrations --check --dry-run automation rpa_dashboard`:
  no changes detected.
- `automation.test_reliability`: 16 tests, 16 passed.
- `automation.test_action_safety`: 15 tests, 15 passed.
- Combined `automation.test_phase2`, `automation.test_execution`,
  `automation.test_browser`, `automation.test_security`,
  `automation.test_reliability`, `automation.test_action_safety`,
  `rpa_dashboard`, `workload`: 234 tests, 232 passed, 1 failed, 1 skipped.
  - The only failure is the known unrelated marketing-template assertion
    `test_public_automation_page_shows_pricing_plans`. The user-modified
    `templates/automation/workflow-vs-workload-automation.html` was not touched.
  - The only skip is
    `automation.test_browser.RealPlaywrightFixtureTests.test_real_chromium_collects_fixture_and_captures_screenshot`
    with reason `Playwright Chromium is not installed in this environment`.
  - `automation.test_browser` alone: 20 tests, 19 passed, 1 skipped (the same
    real Chromium test).

## Remaining risks

- This is **at-most-once for uncertain outcomes**, not exactly-once delivery. A
  completed action is never replayed in ordinary recovery; an uncertain action
  is escalated to `needs_review` and is replayed only by an explicitly confirmed
  staff retry. Stable action keys reduce HTTP duplicates only when the provider
  actually honors `Idempotency-Key`; SMTP has no equivalent guarantee.
- A confirmed operator retry resets non-succeeded action rows to `pending`,
  preserves their stable keys, and is fully audited. Operators must verify the
  external system before confirming; the server cannot prove that a prior
  attempt did not reach it.
- Pending actions on a stale `running` execution may still be requeued. That
  window is before any action lease is acquired, but a crash in the gap between
  the last ownership check and `begin_action()` is classified conservatively
  as `running` and therefore goes to review, not to automatic replay.
- DNS rebinding and raw non-HTTP egress require the network-level controls in
  section 8 of `docs/BROWSER_AUTOMATION.md`.
- No checked-in Compose/Kubernetes/systemd definitions, restart policies,
  resource limits, or broker/browser healthcheck orchestration exist. These must
  be added in the deployment platform.
- Many Phase 3–5.1 files are uncommitted/untracked, including
  `automation/execution/action_state.py`, `automation/test_action_safety.py`,
  and migration `0006_actionexecution_and_more.py`. A git-based deploy of the
  current commit would omit them; commit and review the full change set first.
