# Phase 3 — Playwright Browser RPA

This document describes the browser automation capability that is present in the
repository and the infrastructure that must be configured for it. Browser jobs
are **not enabled by production defaults**. Nothing in this change enables
Celery, starts a browser worker, or modifies the existing web deployment.

## 1. Architecture

- The existing `AutomationExecution`, approved `WorkflowVersion`, Celery task
  `automation.execute_workflow`, checkpoints, redaction and billing rules remain
  canonical.
- Browser workflows are detected from the **approved version config** and routed
  by `dispatch_execution()` to `AUTOMATION_BROWSER_QUEUE` (default `browser`).
  Non-browser email/HTTP workflows continue on the normal Celery queue.
- Browser actions are rejected at enqueue time when:
  - the workflow is not internal (`managed_internally=True`),
  - the execution context is not `internal`,
  - `AUTOMATION_EXECUTION_MODE` is not `celery`
    (unless `DEBUG=True` and `AUTOMATION_ALLOW_INLINE_BROWSER=True` for local tests).
- A browser process starts only when `AUTOMATION_BROWSER_WORKER=True`, which
  should be set **only** in the dedicated browser worker service.
- One `BrowserSession` is created per execution attempt. It launches Chromium,
  creates a fresh in-memory browser context, and closes the page, context,
  browser and Playwright driver in a `finally` block after success, failure,
  timeout, cancellation or unexpected exception.
- No persistent profile, cookie jar, storage state or user data dir is used.
  No browser debugging port is opened.
- The Playwright route guard is registered before `new_page()` so page
  initialisation requests cannot bypass the client allowlist and SSRF checks.

## 2. Python and browser dependencies

`requirements.txt` includes:

```text
playwright>=1.48,<2.0
```

The Python package alone is not enough. The browser binary and OS libraries must
be installed in the browser worker image:

```bash
pip install -r requirements.txt
python -m playwright install --with-deps chromium
```

`Dockerfile.browser` performs exactly this and runs the worker as a non-root
user. It also sets `AUTOMATION_BROWSER_WORKER=True`,
`AUTOMATION_EXECUTION_MODE=celery`, and `AUTOMATION_BROWSER_QUEUE=browser`, so a
browser job cannot accidentally run in the web process. Its Celery command uses
`--concurrency=1`, `--max-tasks-per-child=20`, and soft/hard time limits of
`840/900` seconds. Keep those above
`AUTOMATION_EXECUTION_TIMEOUT_SECONDS` so the engine can persist its timeout
state before Celery kills the child. Build it only for the browser-worker
service:

```bash
docker build -f Dockerfile.browser -t onwebapp-browser-worker:phase5 .
```

The regular web image also runs as non-root `10001:10001`, but it does not
contain Chromium and must **not** run browser jobs.

## 3. Celery worker commands

Normal worker (email/HTTP automation and other existing tasks):

```bash
celery -A websity_project worker -l info --concurrency=2
```

Dedicated browser worker (browser queue only):

```bash
celery -A websity_project worker \
  --queue=browser \
  --hostname=browser@%h \
  --concurrency=1 \
  --max-tasks-per-child=20 \
  --soft-time-limit=840 \
  --time-limit=900 \
  --loglevel=info
```

`--concurrency=1` and process recycling bound memory use. The queue name must
match `AUTOMATION_BROWSER_QUEUE`. Do not give the browser worker the default
`celery` queue.

## 4. Environment variables

The production Compose file gives the browser worker a dedicated
`x-browser-env` allowlist rather than inheriting the web service environment.
Set **only** these in the browser-worker service. Do not copy `STRIPE_*`,
`RESEND_API_KEY`, `EMAIL_HOST*`, `REDIS_URL`, CSRF/proxy/HSTS settings or other
web-only secrets. `automation/test_container_security.py` fails if the allowlist
grows unexpected keys.

| Variable | Required | Default | Purpose |
| --- | --- | --- | --- |
| `DJANGO_ENV` | yes | `production` | Same deployment mode as the application. |
| `DEBUG` | yes | `False` | Must be false in production. |
| `SECRET_KEY` | yes | empty | Django core signing key. |
| `ALLOWED_HOSTS` | yes | empty | Required by production fail-fast checks. |
| `SITE_URL` | yes | empty | Required HTTPS site URL in production. |
| `DATABASE_URL` | yes | SQLite | PostgreSQL connection for credentials, allowlists and action state. |
| `PLAYWRIGHT_BROWSERS_PATH` | yes | image default | Read-only Chromium path (`/opt/ms-playwright`). |
| `AUTOMATION_BROWSER_WORKER` | yes | `False` | Must be `True` only in the browser worker. |
| `AUTOMATION_EXECUTION_MODE` | yes | derived | Must be `celery`. |
| `USE_CELERY` | yes | `False` | Must be `True` for asynchronous execution. |
| `CELERY_BROKER_URL` | yes | local Redis | Shared broker. |
| `CELERY_RESULT_BACKEND` | recommended | broker URL | Shared result backend. |
| `AUTOMATION_BROWSER_QUEUE` | no | `browser` | Dedicated queue name. |
| `AUTOMATION_PLAYWRIGHT_BROWSER` | no | `chromium` | Only Chromium is currently approved. |
| `AUTOMATION_BROWSER_HEADLESS` | no | `True` | Must stay true in production. |
| `AUTOMATION_BROWSER_NAVIGATION_TIMEOUT_SECONDS` | no | `15` | Per-navigation ceiling. |
| `AUTOMATION_BROWSER_ACTION_TIMEOUT_SECONDS` | no | `10` | Per-action ceiling. |
| `AUTOMATION_BROWSER_VIEWPORT_WIDTH` / `AUTOMATION_BROWSER_VIEWPORT_HEIGHT` | no | `1280` / `720` | Bounded viewport. |
| `AUTOMATION_BROWSER_JS_HEAP_MB` | no | `256` | Chromium JS heap cap. |
| `AUTOMATION_BROWSER_MAX_SCREENSHOT_BYTES` | no | `5242880` | Screenshot size cap. |
| `AUTOMATION_BROWSER_MAX_EXTRACT_FIELDS` | no | `25` | Extraction field cap. |
| `AUTOMATION_BROWSER_MAX_TEXT_CHARS` | no | `4000` | Per extracted value cap. |
| `AUTOMATION_BROWSER_MAX_VALUES_PER_FIELD` | no | `50` | Multi-value cap. |
| `AUTOMATION_ARTIFACT_ROOT` | no | `<PRIVATE_MEDIA_ROOT>/automation` | Private storage location; must be on a persistent volume. |
| `AUTOMATION_CREDENTIAL_ENCRYPTION_KEY` | yes | empty | Existing Fernet key for `IntegrationConnection`. |
| `AUTOMATION_INTERNAL_REQUIRE_SUBSCRIPTION` | no | `False` | Must match the worker so engine billing policy is consistent. |
| `AUTOMATION_ALLOW_PRIVATE_OUTBOUND` | must be false | `False` | Never enable in production. |
| `AUTOMATION_ALLOW_INLINE_BROWSER` | must be false | `False` | Local development only. |

The browser worker does not receive `REDIS_URL`; its cache/channel setting falls
back to `CELERY_BROKER_URL`. Beat and migration services do not receive browser
flags or the artifact root.

The web service should leave `AUTOMATION_BROWSER_WORKER=False`. The same
encrypted credential key, database and broker must be available to the browser
worker.

Because SMTP/Resend secrets are intentionally absent, an email action inside a
browser-routed workflow cannot be delivered by the browser worker. Split browser
and email steps into separate workflows/executions instead of adding email
secrets to this service.

## 4a. Runtime user and filesystem

Both images run as the fixed non-root user/group `10001:10001`. The browser
service also uses a read-only root filesystem, `cap_drop: ALL`,
`no-new-privileges`, and a private `/tmp` tmpfs. Only the private artifact volume
is writable. The one-shot `artifact-init` service sets that volume to
`10001:10001` with mode `0750` before web/browser start. Keep it private and do
not expose it under `MEDIA_URL`.

## 5. Client domain allowlists

Browser actions never read domains from workflow JSON. They load active rows
from `BrowserDomainAllowlist` for the execution's assigned client only.

Add entries through Django admin (`Browser domain allowlists`) or migrate a
trusted configuration. Each row stores a DNS hostname, an optional
`include_subdomains` flag, and `is_active`. IP literals are rejected. All
navigation, redirect and subresource URLs are validated against this list and
the existing SSRF policy.

Seed the demo workflow only for a website the client explicitly authorized:

```bash
python manage.py seed_website_data_collection_demo \
  --customer-id 123 \
  --start-url https://authorized-fixture.example.com/demo \
  --confirm-authorized
```

This creates an unapproved version; review and approve it in the existing
internal RPA UI before execution.

## 6. Execution result and artifacts

- `AutomationExecution.result` stores checkpoints, step details,
  `final_result` and `summary`.
- Screenshots are written through private Django storage to
  `AUTOMATION_ARTIFACT_ROOT`. Their `AutomationArtifact` rows are linked to both
  the execution and the customer.
- Results and staff pages show only `artifact:<id>` references. Storage keys,
  file paths and public URLs are never returned.
- Credential-injected fields and password inputs are cleared before a screenshot
  is captured.

## 7. Action configuration reference

All actions are sequential steps in an approved `WorkflowVersion.config`.

```json
{
  "steps": [
    {"type": "navigate", "config": {"url": "https://allowed.example.com/page", "wait_for": {"selector": "h1", "state": "visible"}}},
    {"type": "wait", "config": {"selector": "#rows .row", "state": "visible"}},
    {"type": "click", "config": {"selector": "#next"}},
    {"type": "fill", "config": {"selector": "#username", "variable": "{{connection.12.username}}"}},
    {"type": "extract", "config": {"fields": [{"name": "title", "selector": "h1", "type": "text", "required": true}]}},
    {"type": "save_result", "config": {"data": {"source": "authorized-page"}, "refs": {"title": "extract.title"}}},
    {"type": "screenshot", "config": {"full_page": true}}
  ]
}
```

`fill` accepts exactly one of:

- `value`: non-secret literal text only;
- `connection_id` + `credential_key`: credential from the execution client's
  active `IntegrationConnection`;
- `variable`: `{{connection.<id>.<credential_key>}}`.

Credential values never appear in step logs, results, artifacts or responses.

## 8. Egress and Coolify setup

Application-level checks validate scheme, credentials, ports, DNS results,
allowlist membership and redirects. They **cannot fully prevent DNS rebinding**
or control raw sockets. Production must add network-level controls:

1. Put the browser worker behind an outbound HTTP(S) proxy that allows only the
   approved client domains and ports `80/443/8443`.
2. Deny browser-worker egress to RFC1918, loopback, link-local, CGNAT, IPv6 ULA
   and cloud metadata ranges by default.
3. Deny all inbound traffic to the browser worker. Do not publish or forward any
   port. Do not expose Chromium DevTools/remote debugging.
4. Mount the private artifact volume only where needed and keep it outside any
   public `MEDIA_URL`/WhiteNoise path.
5. Use a read-only root filesystem where possible; allow only required temp and
   artifact paths.

Coolify steps:

1. Create the existing web and Redis services as documented in
   `docs/AUTOMATION_DEPLOYMENT.md`.
2. Create a new service from `Dockerfile.browser`; do **not** attach a public
   domain or port.
3. Set **only** the browser environment allowlist above, especially
   `AUTOMATION_BROWSER_WORKER=True`, `AUTOMATION_EXECUTION_MODE=celery`,
   `AUTOMATION_BROWSER_QUEUE=browser`, database, broker and credential key. Do
   not copy the web service's Stripe, Resend/SMTP or unrelated secrets.
4. Apply network policy/egress proxy at the Coolify/server or firewall layer.
5. Attach a persistent private volume to `AUTOMATION_ARTIFACT_ROOT` if screenshots
   must survive container replacement, and ensure it is owned by `10001:10001`
   with mode `0750`. Run the browser container as user/group `10001:10001`.
6. Deploy the normal worker separately; it consumes only the default queue.
7. Run migrations/initialization as a one-off job before starting web/browser.
   The image `CMD` no longer migrates.

## 9. Health checks

From a container with broker access:

```bash
python manage.py automation_healthcheck --json
python manage.py automation_healthcheck --check-broker --strict
celery -A websity_project inspect ping -d browser@<container-hostname>
celery -A websity_project inspect registered -d browser@<container-hostname>
```

Verify the browser binary inside the worker image:

```bash
python -m playwright --version
python -c "from playwright.sync_api import sync_playwright; p=sync_playwright().start(); print(p.chromium.executable_path); p.stop()"
```

Confirm the queue is isolated:

```bash
celery -A websity_project inspect active_queues -d browser@<container-hostname>
```

A practical application-level check is to queue an internal demo execution and
confirm its `AutomationExecution.status`, artifacts and step logs are written by
the browser worker.

## 10. Known limitations

- DNS rebinding and non-HTTP egress require the infrastructure controls in
  section 8; application checks alone are not a complete sandbox.
- Cancellation is checked at action boundaries and by bounded action timeouts;
  a long-running Chromium call is not interrupted instantly.
- Retries are deliberately limited to transient navigation failures. Click,
  fill, extract, screenshot and save-result failures are terminal to avoid
  duplicate external side effects.
- A crash after an external side effect but before a checkpoint can still
  duplicate that side effect, as with the existing engine.
- Only Chromium is approved in the default worker image.
- This phase adds no scheduling, webhooks, AI, OCR, drag-and-drop builder,
  desktop automation or customer-facing browser service.
