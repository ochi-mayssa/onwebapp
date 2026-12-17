# OnWebApp — RPA Platform Audit

**Date:** 2026-12-11
**Scope:** RPA/BPA product surface of the OnWebApp Django project (`rpa_dashboard`, `automation`, `home` RPA funnel, browser worker, billing, deployment)
**Method:** static code review (full read of engine, actions, browser, security, billing, dashboard, portal, settings, Compose, Dockerfiles, tests), route-resolution probes via the Django test client, `manage.py check`, DB state inspection. **No files were modified.**
**Repository state:** working tree includes uncommitted CSS/nav work unrelated to RPA; DB is SQLite dev instance.

---

## 1. Executive summary

OnWebApp contains a **genuine RPA execution engine** — not a simulation — plus a customer portal, two staff consoles, a Stripe billing layer, and a marketing/lead funnel. The engineering quality is sharply bimodal:

- **The engine is the strong half.** Durable per-action state, execution-level and action-level idempotency, CAS-based worker ownership with tokens/heartbeats, bounded retries with conservative "never blindly replay a possible side effect" policy, SSRF-hardened HTTP, Fernet-encrypted credentials, redaction at write and render time, a hardened Playwright worker, and signature-verified billing webhooks. This is well above typical internal automation tooling.
- **The product layer is the weak half.** The customer portal's entry page (`/automation/`) is statically shadowed by the marketing page; internal access is granted to *any* Django staff user; two overlapping operations consoles split capabilities; the marketing lead model never enters the engine; anti-spam is minimal; and the feature is effectively unexercised in this environment (0 workflows, 0 executions, 0 plans in the DB).

**Scorecard (audit opinion):**

| Area | Score | Verdict |
|---|---|---|
| Execution engine & action safety | 8.5 / 10 | Mature, defense-in-depth, good tests |
| Security (SSRF, secrets, redaction) | 8 / 10 | Strong; residual DNS-rebinding TOCTOU + lazy legacy migration |
| Access control | 5 / 10 | Tenant scoping is good; internal gate is too broad (`is_staff`) |
| Internal ops console(s) | 7 / 10 | Feature-rich `/rpa/` but fragmented across two consoles |
| Customer portal | 5.5 / 10 | Functional pages, broken entry route, 404s for staff/customer-less users |
| Marketing funnel | 6 / 10 | Solid conversion page; CTA leak and no lead→engine bridge |
| Reliability & ops | 7.5 / 10 | Excellent recovery/CAS; some healthcheck and lifecycle gaps |
| Test coverage | 7.5 / 10 | Impressive for engine and safety; gaps at integration seams |

**Bottom line:** the platform is **credible for internal/supervised RPA operations today**, but is **not yet a coherent self-serve RPA product**. The single most damaging issues are product-level (route shadowing, funnel disconnect, over-broad internal access), not engine-level.

---

## 2. What exists (three layers)

### Layer 1 — Marketing & lead capture (`home` app)
| Route | Purpose | Evidence |
|---|---|---|
| `/automation/` | Long-form automation marketing page | `home/urls.py:12`, `templates/automation/automationhome.html` |
| `/automation/rpa-bpa/` | RPA vs BPA explainer | `home/urls.py:16`, `templates/automation/RPA & BPA.html` |
| `/automation/rpa-solutions/` | Conversion page + consultation form | `home/urls.py:17`, `templates/automation/rpa_solutions.html` |
| `/automation/website-automation/`, `/enterprise-automation/`, `/workflow-automation-vs-workload-automation/` | Supporting SEO pages | `home/urls.py:13-15` |

Lead model: `RPAConsultationRequest` (`home/models.py:157-287`) with reference code `RPA-XXXXXXXXXX`, status workflow (`new → under_review → proposal_sent → in_progress → completed`), staff-only notes, status log, client notification on status change. Submission flow: `home/views.py:69-116` — honeypot field `website`, 24-hour exact-match duplicate guard, admin + client emails via `home/notifications.py`, one-time success reference in session.

### Layer 2 — Customer automation portal (`automation` app)
Overview, request form, "my automations", workflow detail, manual trigger, execution status JSON, execution history, billing dashboard/checkout/success/cancel, Stripe webhook (`automation/urls.py:7-22`). All customer pages scope querysets by ownership (`automation/views.py:73-101`) and return 404 for cross-tenant access.

### Layer 3 — Internal RPA operations (two consoles)
- **`/rpa/`** (`rpa_dashboard`): KPI dashboard (success rate, running, failed, timed out, needs review, stuck, dispatch failures), filters (status/workflow/customer/operator/date), execution list (paginated 25) + detail, start, retry with explicit side-effect confirmation, redacted CSV export (formula-injection safe, `rpa_dashboard/views.py:71-76`), legacy simulation pages.
- **`/automation/internal/`** (`automation` app): workflow create/edit, **version create/approve**, execution create/list/detail.
- Both gated by `is_global_manager` (`workload/permissions.py:67-81`) = `is_superuser OR is_staff OR Administrators group`.

### Legacy simulation (clearly separated)
`rpa_dashboard/models.py:5-67` (`RPAWorkflow`/`WorkflowRun`/`WorkflowStep`) — simulated runs, labelled SIMULATION, excluded from KPIs. 14 rows exist in the dev DB; 0 rows in every real-engine table.

---

## 3. Execution engine architecture (the strongest component)

### Data model (`automation/models.py`)
| Model | Role |
|---|---|
| `AutomationWorkflow` (68-117) | Mutable config, status; can only activate from approved/testing/paused (107-113); `managed_internally` flag hides it from customers |
| `WorkflowVersion` (119-135) | Immutable approved config; unique per workflow+number |
| `AutomationExecution` (205-332) | Durable run: context (`customer`/`internal`), unique `execution_key`, worker token, heartbeat, retry counters, `dispatch_failed`, failure history |
| `ActionExecution` (357-437) | Per-action durable identity `(execution, action_index)`, unique idempotency key, 6-state machine incl. `outcome_unknown`/`needs_review` |
| `IntegrationConnection` (137-202) | Fernet-enveloped credentials; lazy legacy-plaintext re-encrypt on save |
| `BrowserDomainAllowlist` (439-506) | Staff-managed, client-scoped hostname allowlist; IP literals rejected |
| `AutomationArtifact` (509-547) | Private screenshots; opaque `artifact:<pk>` references |
| `Plan`/`Subscription`/`UsageRecord`/`BillingEvent` (550-681) | Billing & metering |

### Pipeline
1. `enqueue_workflow_execution()` (`automation/execution/engine.py:276-412`): validates workflow active + trigger, tenant/scope, payload ≤64 KB, idempotency by `execution_key`, resolves **approved** version only, browser preflight, **atomically reserves** usage under a locked active subscription → creates `queued` row → dispatches after commit (publish failure marks `dispatch_failed` for recovery).
2. Celery task `automation.execute_workflow` (`automation/tasks.py:22-38`, `acks_late`, `reject_on_worker_lost`) → `run_execution()` (`engine.py:900-1378`).
3. Claim via CAS on `(status, worker_token, attempt_count)` (`engine.py:826-869`); preflight, resumability from checkpoints, ambiguous-action guard escalates to `needs_review` instead of replaying.
4. Per action: heartbeat + ownership check → CAS begin → execute → CAS complete → **checkpoint after action success** (checkpoint order prevents lost side effects from being replayed).
5. Failure classification: `pre_send` retryable (bounded, backoff); `post_send_unknown` never auto-retried; email/HTTP ambiguity escalated.
6. Recovery: `requeue_stale_executions` (Beat every 300 s) handles stale `running`, `dispatch_failed`, and due retries via CAS; refuses replay when unresolved action states exist.

### Supported actions (`automation/execution/actions.py:871-891`)
`email`, `http_request`, `navigate`, `wait`, `click`, `fill`, `extract`, `screenshot`, `save_result`. **No shell/code/eval action** — hard allowlist only.

### Browser automation (Playwright)
Separate `browser` queue + dedicated image (`Dockerfile.browser`), Chromium only, `read_only` container, `cap_drop: ALL`, `no-new-privileges`, tmpfs. Session enforces: internal-context workflow only, worker-process flag, active allowlist required, cross-origin request interception re-validated per request, downloads disabled, CSS-only selectors, sensitive-field scrubbing before screenshots, private artifact storage with PNG signature/size checks. Credentials injected only from the **same client's** active `IntegrationConnection`.

---

## 4. Security posture

### Verified strengths
- **SSRF:** http/https only, no URL credentials, internal hostname denylist, port allowlist (80/443/8443), DNS resolution with private/loopback/link-local/metadata/ULA blocks, manual redirect chain (max 3) revalidated per hop, sensitive headers stripped cross-origin, response size cap (`automation/security/ssrf.py`). Production forces `AUTOMATION_ALLOW_PRIVATE_OUTBOUND=False` (`websity_project/settings.py:554-560`).
- **Secrets:** Fernet envelope; production **fails closed** without `AUTOMATION_CREDENTIAL_ENCRYPTION_KEY`; plaintext legacy rows accepted read-only until re-save; tests assert ciphertext at rest and failure on wrong key (`automation/test_security.py`).
- **Redaction:** applied on log write (`engine.py:456-463`), failure history, action metadata/checkpoints, billing payloads, and again at render time in staff/customer views; path-like keys stripped from operation views.
- **Billing:** webhook is `@csrf_exempt` but signature-verified, size-capped, idempotent by provider event ID, tenant-asserted; the success redirect **cannot** activate a subscription — only a verified webhook can.
- **Authorization:** customer querysets filter before object load; conflicts return 404.

### Findings (by severity)

**High — internal console access = any `is_staff` user.**
`is_global_manager()` returns True for *every* Django staff account (`workload/permissions.py:77-81`). Verified live: a non-superuser staff account (`Echrak`) receives HTTP 200 on `/rpa/`, `/rpa/executions/export/`, `/automation/internal/`, and `/automation/admin/queue/` — i.e., can read all tenants' internal executions, export redacted-but-operational data, create executions and approve workflow versions. No dedicated RPA operator role or object-level restriction. **Recommendation:** introduce an `RPA operators` group (or `users.has_perm('automation.*')` checks) and gate both consoles on it.

**Medium — DNS-rebinding TOCTOU for outbound HTTP and browser navigation.**
Validation resolves DNS, but `requests`/Chromium later connect by hostname; the gap is explicitly documented in `ssrf.py:12-14`. Mitigations exist (revalidation after browser navigation, per-request route checks) but no IP pinning. Residual risk: internal-host resolution flipping between check and connect. **Recommendation:** resolve once, connect to the pinned IP with `Host` header preserved (or use a `requests` adapter with connect-time sockaddr checks).

**Medium — lazy legacy-plaintext credential migration.**
`decrypt_json()` still returns legacy plaintext until a row is saved (`crypto.py:109-116`, `models.py:175-179`). The `encrypt_automation_credentials` command exists (with `--dry-run`) but nothing enforces completion; no key-rotation workflow exists for already-enveloped data. **Recommendation:** add a startup/deploy healthcheck assertion for zero plaintext rows, and a documented rotation procedure (decrypt-old/re-encrypt-new).

**Medium — `error_message` rendered raw on the customer workflow detail page.**
`automation/templates/automation/automation_detail.html:44-46` renders `error_message` without redaction, while the JSON status endpoint redacts defensively (`automation/views.py:266`). Current engine writes are pre-redacted, so risk is legacy/manual rows — but it breaks the defense-in-depth contract. **Recommendation:** apply `redact_text` in the view or template filter.

**Low/Medium — no rate limiting on the public trigger or lead endpoints.**
Quota/billing bounds execution count, but there is no per-user/IP throttle on `workflow_trigger` or the RPA consultation form (`home/views.py:69-116`). Spam protection = honeypot + 24 h exact-match duplicate only — trivially bypassed by rephrasing/another email. **Recommendation:** add `django-ratelimit` (or cache-based throttle) to both endpoints, and consider a captcha on the form.

**Low — form-encoded trigger payload lacks explicit size check.**
The JSON path enforces `AUTOMATION_MAX_PAYLOAD_BYTES`; the `application/x-www-form-urlencoded` path relies on Django's global request-size limit (`automation/views.py:208-223`). **Recommendation:** normalize both paths through one payload validator.

---

## 5. Reliability & operations

### Strengths
- CAS everywhere that matters; worker tokens prevent superseded workers from writing; heartbeat-based stale takeover; duplicate delivery is a no-op; checkpoint-after-action ordering is correct.
- Recovery command is idempotent, supports `--dry-run/--limit`, and refuses to replay unresolved actions (escalates to review).
- Operator retries are bounded (`AUTOMATION_MAX_OPERATOR_RETRIES=2`), require explicit side-effect confirmation, and are blocked for browser workflows and non-transient failures.
- Production settings fail closed: `AUTOMATION_EXECUTION_MODE` must be `celery`, `USE_CELERY`, broker URL, encryption key, `ALLOW_PRIVATE_OUTBOUND=False` (`settings.py:506-560`).
- Compose segregation is genuinely least-privilege (`docker-compose.automation.prod.yml`): migrate/beat without payment/email secrets; browser worker without web/email secrets; artifact volume writable only for browser worker/init; all app containers UID/GID 10001; browser worker read-only + dropped caps. `test_container_security.py` asserts this statically.
- `automation_healthcheck` covers DB, migrations, artifact storage, credential key, stuck/undelivered executions, needs-review actions, workers (with `--check-broker`).

### Gaps
1. **Web container healthcheck omits broker checks** (`docker-compose.automation.prod.yml:212`) — web reports healthy while dispatch is broken.
2. **Beat healthcheck only checks its pid file** (`:341-346`) — a wedged Beat passes.
3. **In-task retry uses `time.sleep`** (`engine.py:1282-1284`) — holds a worker slot during backoff; interacts awkwardly with Celery soft limits (240 s soft / 300 s hard vs 60 s engine timeout).
4. **Migrations are a manual Compose profile** — easy to ship with schema drift.
5. **No artifact retention/cleanup and no backup automation** in the reviewed RPA code — unbounded growth; backups are external.
6. **Dispatch failure is user-visible** (`queue_unavailable`) even though the row is safely queued for recovery — API semantics are confusing but safe.
7. **Legacy simulation runner is synchronous** (blocking `run()` called directly, `rpa_dashboard/views.py:334-337`) with per-step sleeps and a 10% random failure in the step API — fine for a labelled demo, ugly if mistaken for the real engine.

---

## 6. Product & UX findings

### Confirmed defects (verified with route probes)
1. **`/automation/` is shadowed (High).** `websity_project/urls.py:39-40` mounts `home.urls` before `automation.urls`; `home.urls:12` owns `/automation/`. Probe: `resolve('/automation/')` → `home.views.automation_home`; `reverse('automation:overview')` → `/automation/`. Result: the customer portal overview is unreachable, and any link built from `automation:overview` silently lands on the marketing page.
2. **`/automation/request/` and `/automation/billing/` 404 for users without a CRM `Customer`** (`automation/views.py:284-286` and the request view). Verified: superuser `admin` → 404 on both; staff user with Customer → 200.
3. **Two internal consoles, split capabilities (High).** Version approval/creation exists only in `/automation/internal/`; retry/export/legacy only in `/rpa/`. Console B's execution list has **no pagination** and only 3 filters (`automation/views.py:574-587`) vs console A's paginated, 5-filter list.
4. **Marketing lead → engine gap (High).** `RPAConsultationRequest` has no FK or conversion path to `AutomationRequest`/`AutomationWorkflow`; chatbot consults create yet a third record type. Staff must manually rebuild context.
5. **Funnel leak (Medium).** `/automation/rpa-bpa/` CTAs go to generic `/contact/` and the page never links to the purpose-built consultation form on `/automation/rpa-solutions/` (`templates/automation/RPA & BPA.html:17,302-303`).
6. **UX inconsistencies (Low/Medium):** all status badges gray in main lists (`badge bg-secondary`) while failure sections use semantic colors; no cancel operation (acknowledged in UI — engine has no safe live cancellation); billing 404 instead of explanatory empty state; dead `report_pdf.html` with broken `yesno` colors; legacy models not in admin.

### UX strengths
The `/rpa/` dashboard is genuinely operational (attention counts, review queues, stuck/undelivered sections, date filters with validation, empty states). Execution detail surfaces actions, artifacts (opaque refs only), sanitized logs, failure reason, and a guarded retry form. The public form has real accessibility work (error summary with field links, `aria-invalid`, `aria-busy`, focus management, off-screen honeypot).

### Runtime state of this environment
`manage.py check` → **0 issues** (only the pre-existing WeasyPrint Windows library warning). DB: **0** workflows, versions, executions, plans, subscriptions, connections, action states; **0** RPA leads; **14** legacy simulation runs. The real RPA stack is built but has never been exercised here — no demo/seed data, no plan configured, no Stripe test config active.

---

## 7. Test coverage

Suites exist for every layer (≈3,500+ lines): `automation/test_execution.py`, `test_action_safety.py`, `test_reliability.py`, `test_browser.py`, `test_security.py`, `test_billing.py`, `test_healthcheck.py`, `test_container_security.py`, `test_celery_integration.py`, `test_postgres_integration.py`, `test_phase2.py`; `rpa_dashboard/tests.py`, `test_phase4.py`; `home/tests_rpa.py` (27 methods).

**What is asserted well:** idempotency/dedupe, CAS ownership and superseded-worker protection, retry classification (pre-send vs post-send-unknown), recovery/requeue semantics, SSRF blocks (private/IP/metadata/redirect), credential encryption+redaction, cross-origin header stripping, browser allowlist/tenant isolation/screenshot privacy, billing webhook signature/idempotency/tenant assertions, container env segregation, staff-only console access, honeypot/duplicate/confirmation-once funnel behavior, CSV formula-injection safety.

**Coverage gaps:**
- No test for the `/automation/` shadowing (it passes because nobody asserts `automation:overview` renders).
- No marketing→engine handoff test (no handoff exists).
- No real broker/Postgres multi-process race tests (mocks/inline only); no live container/egress tests.
- No tests for webhook CSRF-exempt path edge cases, refund/dispute events, `billing_dashboard` 404, console parity (pagination/badges), legacy synchronous runner, or artifact retention.

*Full-suite run (executed for this audit):* `manage.py test automation rpa_dashboard home.tests_rpa` → **231 tests, 1 failure, 15 skipped, 209 s**. The single failure is itself instructive: `automation.test_execution.TriggerEndpointTests.test_public_automation_page_shows_pricing_plans` asserts the heading `"Automation That Scales With Your Business"`, but `templates/automation/automationhome.html:802` has read `"Automation that scales with your business."` since commit `7373403` — a **pre-existing stale test**, unrelated to the current uncommitted header work. The 15 skips are the environment-dependent suites (real Playwright/Chromium, Postgres, broker integration).

---

## 8. Prioritized recommendations

### P0 — before any self-serve launch
1. **Fix route shadowing:** move `path('automation/', …)` from `home.urls` (or mount `automation.urls` before `home.urls`), and add a regression test asserting `resolve('/automation/')` hits the portal (or rename the marketing route, e.g. `/automation/overview/`). Do **not** break existing marketing links; alias as needed.
2. **Restrict internal consoles** to a dedicated operator group/permission; stop granting every `is_staff` user all-tenant RPA access.
3. **Bridge the funnel:** give `RPAConsultationRequest` a conversion action (staff "create workflow from lead") or a nullable FK to `AutomationRequest`; unify chatbot consult intake.

### P1 — security & trust
4. Pin resolved IPs for outbound HTTP (and document browser residual risk); add a deploy check that no plaintext credentials remain; document/add key rotation.
5. Redact `error_message` in the customer workflow template.
6. Add rate limiting to `workflow_trigger` and the consultation form; normalize trigger payload validation across JSON/form paths.
7. Fix the RPA & BPA CTA to point at the consultation form; add JSON-LD to the solutions page (it exists on the website-automation page).

### P2 — product & ops polish
8. Merge the two consoles or make them task-complete: pagination + operator/date filters in `/automation/internal/executions/`; semantic status badges everywhere; one navigation model.
9. Healthchecks: web check with `--check-broker`; Beat liveness beyond pid file; artifact retention command; scheduled backups documented.
10. Replace in-task `time.sleep` backoff with scheduled re-dispatch (or cap it); reconcile Celery time limits with the engine deadline.
11. Customer UX: friendly empty state instead of 404 for customer-less accounts; consider explicit cancel (engine-level) or a queued-execution cancel that is strictly safe.
12. Seed a demo tenant (plan, workflow, version, allowlist) for QA/staging smoke tests.

---

## 9. Verified evidence appendix

| Check | Result |
|---|---|
| `manage.py check` | 0 issues (WeasyPrint warning is pre-existing, unrelated) |
| `resolve('/automation/')` | `home.views.automation_home` (portal overview shadowed) |
| `reverse('automation:overview')` | `/automation/` (still resolves to marketing page) |
| `resolve('/rpa/')` | `rpa_dashboard.views.dashboard` |
| URL mount order | `websity_project/urls.py:39` (`home.urls`) before `:40` (`automation.urls`) |
| Staff probe (`admin`, superuser) | `/rpa/*` 200; `/automation/` 200; `/automation/request/` **404**; `/automation/billing/` **404**; `/automation/internal/*` 200 |
| Staff probe (`Echrak`, non-superuser, has Customer) | All internal RPA console routes **200** — confirms broad `is_staff` access |
| Anonymous | `/rpa/` and `/automation/internal/` → 302 to `/users/login/?next=…` |
| DB state | 0 workflows/versions/executions/plans/subscriptions/connections/leads; 14 legacy simulation runs |
| Test suite (`automation rpa_dashboard home.tests_rpa`) | 231 tests: 215 pass, 1 pre-existing stale-copy failure (`test_public_automation_page_shows_pricing_plans`), 15 env-dependent skips |

---

*This audit is read-only. No application code, settings, data, or deployment files were changed.*
