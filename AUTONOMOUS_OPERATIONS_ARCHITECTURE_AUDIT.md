# OnWebApp Autonomous Operations Platform — Phase 1 Architecture Audit

**Status:** Inspection-only deliverable. No application code, migrations, permissions, templates, or data were modified.
**Date:** 2026-12-13
**Repository:** `C:\Users\meyssa\Desktop\onwebapp (v1) (2)\onwebapp (v1)\OnWebApp v6\OnWebApp v1`
**Basis:** live read-only inspection of the current working tree, which includes uncommitted P0 RPA remediation.
**Audience:** engineering leadership, operations leadership, security review.

> **Business framing.** RPA is an internal capability used by OnWebApp to operate its own business processes. This audit does not propose a customer-facing RPA product, a workflow builder, or arbitrary customer execution. The existing `automation` engine is the execution layer to preserve and reuse, not replace.

---

## Executive assessment

OnWebApp already has a credible, production-oriented **execution layer**: a mature workflow/version model, idempotent enqueue, worker ownership tokens, heartbeats, bounded retries, stale-execution recovery, SSRF-protected HTTP actions, an isolated Playwright browser worker, encrypted integration credentials, and dedicated RPA access groups. This is the strongest part of the platform and should not be rewritten.

What does **not** exist is the intelligence and control plane required for autonomous operations:

| Capability | Current state | Verdict |
|---|---|---|
| Workflow/execution engine | Mature, tested, hardened | **Reuse as-is** |
| Browser RPA isolation | Dedicated worker, allowlists, SSRF checks | **Reuse as-is** |
| Internal RPA console / operator UX | Exists (`/rpa/`, `/automation/internal/`, `/automation/admin/queue/`) | **Extend** |
| AI / LLM analysis | None — no provider, prompt registry, embeddings, or agent loop | **Build** |
| Natural-language request understanding | None | **Build** |
| Planning / task decomposition | None | **Build** |
| Tool registry for safe internal reads | None | **Build** |
| Persistent AI proposal + approval object | None | **Build** |
| Runtime scheduler / event trigger runtime | Only `manual` is wired; `schedule`/`event`/`webhook` are data choices only | **Build** |
| Operations monitor / SLO / incident lifecycle | Read-only dashboards and manual `operations.Incident`; no automated lifecycle | **Build** |
| Policy engine / autonomy levels | None | **Build** |
| AI identity, scopes, audit ledger | None | **Build** |

**Bottom line:** the platform is ready for *assisted* operations now, and *supervised autonomy* after a governance foundation. It is not ready for unsupervised autonomous execution. Phase 2 should build the read-only intelligence + proposal/approval + policy foundation and route every side effect through the existing engine.

---

## Scope, method, and limits

**In scope:** automation engine, AI integration surface, business-operation modules, security/permissions, deployment/test posture, target architecture fit, module structure, roadmap, first three operations.

**Out of scope:** implementing code, changing migrations, changing permissions, committing/staging, touching the pending White Header/Navbar work.

**Method:** static inspection plus targeted Django management checks. Five parallel read-only audit streams covered engine, AI, business modules, security, and infrastructure. Runtime integrations requiring PostgreSQL, Redis/Celery, or a real Chromium instance were inspected in code and test-gating logic, not executed end-to-end.

**Protected/pending work not touched:**
- `templates/automation/workflow-vs-workload-automation.html`
- `templates/home/index.html`
- `templates/base.html`
- `templates/_nav_auth_menus.html`
- `static/css/styles.css`

**Working-tree note:** the P0 remediation is present but uncommitted. This audit describes the tree as inspected; Phase 2 should begin only after that work is reviewed and committed.

---

## 1. Existing components and exact file paths

### 1.1 Automation engine

#### 1.1.1 Data model — `automation/models.py`

| Model | Purpose | Key facts |
|---|---|---|
| `AutomationRequest` | Internal review record for a requested automation | Statuses `draft/submitted/reviewing/approved/rejected/active/suspended/cancelled`; `source` ∈ `manual/consultation/chatbot`; `converted_request` links from intake apps; append-only-by-convention `history` JSON; `approve()`, `reject()`, `log_event()` |
| `AutomationWorkflow` | Configured workflow owned by a `Customer` | Statuses `draft/approved/testing/active/paused/suspended/cancelled`; `trigger` free-text default `manual`; `managed_internally` hides it from customers; `request` FK links intake; `activate()` only permits `approved/testing/paused` |
| `WorkflowVersion` | Immutable execution input | `config`, `change_log`, `approved`, `approved_by`; engine refuses to run without an approved version |
| `IntegrationConnection` | Tenant-scoped external credentials | Statuses include `active/inactive`; encrypted credential envelope; `get_credentials()` |
| `AutomationExecution` | One execution attempt record | Statuses `queued/running/succeeded/failed/timed_out/cancelled`; `trigger` ∈ `manual/webhook/schedule/event`; `execution_context` ∈ `customer/internal`; unique `execution_key`; `attempt_count`, `current_step`, `worker_token`, `last_heartbeat_at`, `failure_history`, `operator_retry_count`, `dispatch_failed`, `payload`, `result` |
| `ExecutionLog` | Detailed audit trail | Redacted message/payload per step |
| `ActionExecution` | Per-action durable state | Idempotency key, attempt/failure classification, provider metadata |
| `BrowserDomainAllowlist` | Browser destination policy | Per-customer allowed domains |
| `AutomationArtifact` | Screenshots/evidence | `public_reference`, content type, byte size |
| `Plan`, `Subscription`, `UsageRecord`, `BillingEvent` | Billing/quota | `Plan` here is a **billing plan**, not a task planner |

Indexes exist for `(workflow,status)`, `(subscription,status)`, `(status,next_retry_at)`, `(execution_context,status)`, `(client,created_at)`, `(status,last_heartbeat_at)`, plus workflow `(customer,status)`, `(customer,managed_internally,status)`, `(request,status)`.

#### 1.1.2 Execution lifecycle and status transitions

Entry points in `automation/execution/engine.py`:

1. `enqueue_workflow_execution(...)` (line 275) — validates workflow/version/tenant/scope, computes a unique `execution_key`, creates `AutomationExecution` in `queued`, then dispatches.
2. `dispatch_execution(execution_id)` (line 415) — chooses inline vs Celery based on `AUTOMATION_EXECUTION_MODE`; marks `dispatch_failed` if broker publish fails.
3. `run_execution(execution_id)` (line 900) — claims the row (`_claim_execution`, line 826), rotates `worker_token`, runs steps, heartbeats (`_heartbeat`, line 881), writes state through owner-checked updates (`_owned_update`, line 890), and finalizes with `_finish` (line 611) / `_fail` (line 722).

Terminal/early-failure codes observed: `tenant_mismatch`, `approved_version_required`, `workflow_not_active`, `subscription_inactive`, `action_outcome_unknown`, `retry_exhausted`, `unexpected_error`.

Lifecycle:

```
queued ──claim──> running ──finish──> succeeded
  │                 │
  │                 ├──retryable──> queued (next_retry_at)
  │                 ├──timeout────> timed_out
  │                 └──fatal──────> failed
  └──cancelled (operator/system)
```

`WorkflowVersion` is resolved before execution via `resolve_approved_version` (line 130). An execution cannot silently pick up an unapproved version.

#### 1.1.3 Approval and safety gates

- **Engine-level:** active workflow + approved `WorkflowVersion`; tenant/scope validation (`_validate_execution_scope`, line 170); internal-vs-customer context; optional internal subscription policy (`AUTOMATION_INTERNAL_REQUIRE_SUBSCRIPTION`).
- **Browser-level:** `_validate_browser_execution_policy` (line 209) requires internal context, `managed_internally=True`, and the dedicated browser worker.
- **Operator identity:** `_require_staff_operator` (line 162); internal service paths (`automation/services.py`) also require staff (`_require_staff`, line 151).
- **Human side-effect gate:** operator retry requires the exact literal `SIDE_EFFECT_CONFIRMATION = 'I understand this may repeat an external side effect.'` (`automation/services.py:30`).
- **No per-action human approval inside a running workflow.** Once a version is approved and active, its steps run without an intra-run approval checkpoint. This matters for autonomous design: approvals must happen *before* enqueue or at explicit plan boundaries.

#### 1.1.4 Idempotency, retries, recovery, and audit

- **Enqueue idempotency:** `AutomationExecution.execution_key` is unique.
- **Action idempotency:** `ActionExecution` carries a durable per-action idempotency key; HTTP actions send `idempotency-key` scoped to the logical action (`actions.py:340-344`).
- **Retry bounds:** `AUTOMATION_MAX_EXECUTION_ATTEMPTS` (default 3), `AUTOMATION_MAX_OPERATOR_RETRIES` (default 2), `AUTOMATION_RETRY_BACKOFF_SECONDS` (default 2). `_action_retry_allowed` only retries actions whose failure is safe or provider-idempotent.
- **Unsafe outcomes:** email and mutating HTTP calls with unknown post-send state are **not** auto-retried (`email_delivery_outcome_unknown`, `http_outcome_unknown`).
- **Stale recovery:** `_stale_execution_seconds` default 900; `automation/management/commands/requeue_stale_executions.py`; Celery task `automation.recover_stale_executions`; beat entry `recover-stale-automation-executions-every-5-minutes` every 300 s.
- **Worker safety:** `acks_late=True`, `reject_on_worker_lost=True`, `max_retries=0` on the task; the engine owns bounded retries. `CELERY_TASK_TIME_LIMIT=300`, soft limit 240.
- **Audit surfaces:** `ExecutionLog`, `ActionExecution`, `AutomationExecution.failure_history`, `AutomationRequest.history`, and Djang-admin logs. History is mutable JSON (see risk R-09).

#### 1.1.5 Supported actions — `automation/execution/actions.py`

`REGISTRY` (line 871) is an explicit allowlist. There is **no** `eval`, `exec`, dynamic import, or customer-supplied Python path.

| Action type | Purpose | Safety notes |
|---|---|---|
| `email` | Send email | Recipient cap (`AUTOMATION_MAX_EMAIL_RECIPIENTS`, default 20), body cap, validated addresses; unknown delivery is never retried |
| `http_request` | Outbound HTTP | Requires tenant-scoped `IntegrationConnection`; SSRF validation; disallowed transport/sensitive headers; `retry_safety` required for mutating retries; action-scoped idempotency key |
| `navigate` | Browser navigation | Browser worker only; CSS selectors; URL policy |
| `wait` | Wait for selector/state | CSS selectors only |
| `click` | Click selector | Browser worker only |
| `fill` | Fill a field | Literal non-secret text, `{{connection.<id>.<key>}}`, or connection credential; secrets never logged |
| `extract` | Structured extraction | Max fields; sensitive field names forbidden; results capped |
| `screenshot` | Evidence capture | Artifacts stored via `automation/execution/artifacts.py` |
| `save_result` | Persist structured result | Sensitive keys forbidden; size-capped |

#### 1.1.6 Supported triggers

- `AutomationWorkflow.trigger` is a free-text `CharField` (default `manual`).
- `AutomationExecution.TRIGGER_CHOICES` lists `manual`, `webhook`, `schedule`, `event` (`automation/models.py:245-250`).
- **Only `manual` is wired end-to-end**:
  - customer/staff trigger: `automation/views.py:workflow_trigger` (line 217)
  - internal console start: `automation/views.py:internal_execution_create` (line 632) and `rpa_dashboard` start
- There is **no workflow webhook receiver**, no scheduler that enqueues workflows, no event subscriber, no DAG/branching/parallelism, and no cross-workflow coordination.
- The existing Stripe webhook route (`/automation/billing/webhook/stripe/` → `views.stripe_webhook`) is **billing only**, not a workflow trigger.
- `platform_monitoring/views.py:task_scheduler_view` merely renders `settings.CELERY_BEAT_SCHEDULE`; it is a display, not a scheduling runtime.

#### 1.1.7 Celery / workers

- App: `websity_project/celery.py`
- Tasks: `automation/tasks.py`
  - `automation.execute_workflow`
  - `automation.record_execution_log`
  - `automation.recover_stale_executions`
- Settings: `websity_project/settings.py`
  - `USE_CELERY` (default `False`)
  - `AUTOMATION_EXECUTION_MODE` (`inline`/`celery`, defaults from `USE_CELERY`)
  - `CELERY_BROKER_URL`, `CELERY_RESULT_BACKEND`
  - `AUTOMATION_BROWSER_QUEUE` (default `browser`)
  - `AUTOMATION_BROWSER_WORKER`, `AUTOMATION_ALLOW_INLINE_BROWSER`
- Production fail-fast requires `USE_CELERY=True` and `AUTOMATION_EXECUTION_MODE=celery` (settings lines 519-523).
- Beat already runs recovery every 5 minutes; it does not start scheduled workflows.

#### 1.1.8 Browser automation and isolation

- Implementation: `automation/execution/browser.py`
- URL/SSRF policy: `automation/security/ssrf.py` (`validate_browser_url`, `validate_outbound_url`, private/reserved IP blocking, port allowlist)
- Artifacts: `automation/execution/artifacts.py`, `AutomationArtifact`, `AUTOMATION_ARTIFACT_ROOT`
- Allowlist: `BrowserDomainAllowlist`
- Isolation:
  - internal context + `managed_internally=True` only
  - dedicated hardened `browser-worker` in `docker-compose.automation.prod.yml`
  - `Dockerfile.browser`
  - fresh in-memory Playwright Chromium context per action runtime
  - downloads blocked
  - `AUTOMATION_BROWSER_HEADLESS`, viewport/heap/timeout caps
  - test fixture: `automation/fixtures/browser_demo_fixture.html`

#### 1.1.9 Management commands, operations helpers, billing

- `automation/management/commands/automation_healthcheck.py`
- `automation/management/commands/requeue_stale_executions.py`
- `automation/management/commands/encrypt_automation_credentials.py`
- `automation/management/commands/seed_website_data_collection_demo.py`
- Read/ops helpers: `automation/operations.py` (`internal_workflow_queryset`, `internal_execution_queryset`, `compute_dashboard_metrics`, `safe_logs`, `safe_failure_reason`, `step_history`, `action_state_history`, `visible_artifacts`, `browser_allowlist_for`, `workflow_work_items`, `version_uses_browser_actions`)
- Retry service: `automation/services.py` (`create_internal_execution`, `retry_internal_execution`, `retry_risk`, `retry_blockers`)
- Billing: `automation/billing/service.py`, `automation/billing/stripe_adapter.py`, `automation/billing/base.py`

#### 1.1.10 Test layout

- `automation/tests.py`, `automation/test_execution.py`, `automation/test_phase2.py`, `automation/test_reliability.py`
- `automation/test_access.py`, `automation/test_intake.py`, `automation/test_customer_errors.py`
- `automation/test_action_safety.py`, `automation/test_security.py`, `automation/test_healthcheck.py`, `automation/test_billing.py`
- Gated integration suites:
  - `automation/test_postgres_integration.py` — requires `DATABASE_URL` PostgreSQL
  - `automation/test_celery_integration.py` — requires reachable broker
  - `automation/test_browser.py` — requires Playwright Chromium
  - `automation/test_container_security.py` — Compose checks gated on PyYAML

---

### 1.2 AI integration

**Finding: there is no AI/LLM capability in the repository.**

| Expected AI artifact | Status |
|---|---|
| LLM provider SDK / API client | **Absent.** `requirements.txt` contains only `textblob>=0.17.1` as NLP; no `openai`, `anthropic`, `langchain`, `transformers`, `sentence-transformers`, `faiss`, `pinecone`, `chromadb`, `torch`, `scikit-learn` |
| AI settings (model, key, timeout, temperature) | **Absent.** `websity_project/settings.py` has Stripe, PageSpeed, GA4, call-center settings only; no AI keys; `.env.example` has none |
| Prompt registry / versioning | **Absent.** `branding.CritiqueTemplate.prompts` is a human critique checklist, not an LLM prompt |
| Agent loop / planner | **Absent** |
| Embeddings / vector store / RAG | **Absent** |
| AI service identity / scopes | **Absent** |
| AI audit log | **Absent** |

**Chatbot (`chatbot/`)** is deterministic, not generative:
- regex intent matching, deterministic slot filling
- BM25 lexical retrieval over pickled page text (`chatbot/search.py` explicitly states “There is no language model here”)
- knowledge corpus under `.chatbot_index`
- human handoff; no internal tool calling

**Branding “AI” tools** (concepts, analysis, refinements, designer) are deterministic rules/templates, not LLM calls.

**SEO analyzer** is deterministic crawling/analysis, not generative.

**Community** has an “AI-ready” comment and deterministic pricing rules; no model.

**Conclusion:** the platform cannot currently analyze a natural-language operational request, classify operational intent, recommend actions, select tools, or compile a plan into a workflow. All of that is new work.

**Safe data sources a future Operations Intelligence can read** (existing, read paths):
- `automation/operations.py` — execution/workflow operational metrics
- `workload/selectors.py` — `dashboard_metrics`, `monitoring_snapshot`, `live_operational_alerts`, `automation_candidates`, `team_capacity_rows`, `resource_utilization_rows`
- `root_dashboard/services/queries.py` — user/customer/project/subscription/revenue/service metrics, `get_platform_health`, `get_alerts`, `get_recent_activity`; exposed at `/root/api/health/`, `/root/api/infrastructure/`, `/root/api/search/`
- `seo_analyzer/models.py` — `SEOMonitoringSnapshot`, `SEOIssue`, `SEOHistoricalReport`, `URLIntelligenceResult`
- `crm/models.py` — `Customer`, `ServiceRequest`, `Interaction`, `OrderSnapshot`, `InvoiceSnapshot`
- `projects/models.py` — project/phase/task/deliverable state
- `documents/models.py` — `Document`, `DocumentEvent`, `DocumentSignature`, billing profiles
- `operations/models.py` — `OperationsTask`, `Incident`, `LeaveRequest`
- intake: `home.models` (`APIRequest`, `RPAConsultationRequest`, `WebsiteBuildRequest`, `ConsultationRequest`), `dashboard_inquiry.DashboardInquiry`, `chatbot.ChatLead`, `automation.AutomationRequest`
- `branding/reports.py` and branding analytics models

---

### 1.3 Business operations — modules and integration points

| Domain | Existing modules / models | Routes | Notes |
|---|---|---|---|
| Customer request intake | `home/models.py`: `ConsultationRequest`, `WebsiteBuildRequest`, `APIRequest`, `RPAConsultationRequest`, status logs; `contact/`; `dashboard_inquiry/models.py:DashboardInquiry`; `chatbot/models.py:ChatSession`, `ChatMessage`, `CallRequest`, `ChatLead`; `community/models.py:WebsiteIntake`, `OnboardingSession`; `automation/models.py:AutomationRequest` | `/contact/`, `/software/quote/`, `/chatbot/`, `/community/`, `/automation/request/` | Multiple intake silos; P0 added idempotent conversion for consultations/chat leads into `AutomationRequest` |
| CRM / customer management | `crm/models.py`: `Customer`, `Interaction`, `ServiceRequest`, `CRMWorkflow`, `WorkflowStep`, `ClientTracking`, `OrderSnapshot`, `InvoiceSnapshot`, `StockAllocation`, `ClientNotification`, `NotificationLog`; `crm/tasks.py` health scoring | `/crm/dashboard/`, `/crm/customers/`, `/crm/my-*` | Internal CRM plus client portal; `crm.WorkflowStep` is **not** the automation engine |
| Project & task management | `projects/models.py`: `Project`, `ProjectPhase`, `PhaseAssignment`, `PhaseTask`, `ProjectDeliverable`, `ProjectFeedback`, `Invoice`, `KPIHistory`; `workload/models.py`: `WorkloadTeam`, `WorkloadSkill`, `WorkloadResource`, `ResourceCapacity`, `WorkloadPolicy`, `WorkItem`, `WorkAssignment`, `WorkloadAlert`, `WorkloadHistory`, `WorkloadMetric`; `operations/models.py:OperationsTask`; `branding` design workflow models | `/projects/`, `/workload/`, `/operations/`, `/branding/` | `workload.WorkItem` is the natural unit for orchestrator-created work |
| Website & service monitoring | `platform_monitoring/models.py`: `PerformanceCheck`, `GA4Property`, `GA4Report`; `root_dashboard/services/queries.py`; `automation_healthcheck`; `home.views.api_status` | `/platform-monitoring/`, `/root/health/`, `/root/api/health/`, `/root/api/infrastructure/`, `/api/status/` | Read-only health/infra APIs are good AI tool surfaces |
| SEO analysis & reporting | `seo_analyzer/models.py`: `SEOTask`, `SEOResult`, `SEOPageAudit`, `SEOIssue`, `SEOHistoricalReport`, `URLIntelligenceTask/Result/Issue`, `SEOMonitoringSnapshot`, `SEONotificationEndpoint`; `seo_analyzer/urls.py` | `/seo/`, `/seo/monitoring/`, `/seo/executive-kpi-dashboard/` | Strong candidate for read-only intelligence + report drafting |
| ERP / external API integrations | `users/models.py:UserERP`, `UserApiKey`; `integration/`; `payments/`; `documents` billing/invoices; `automation.IntegrationConnection`; `automation/billing/stripe_adapter.py`; `branding` webhooks (`BrandingWebhook`, `WebhookDelivery`); `services/models.py` social tracking | `/integration/`, `/payments/`, `/documents/`, `/automation/billing/` | No general ERP sync layer; external writes flow through engine actions or app-specific clients |
| Support & internal admin | `chatbot` call center (`CallRequest`), `forum/`, `users/`, `operations` HR (`EmployeeProfile`, `LeaveRequest`, `OperationsTask`, `Incident`, `PerformanceReport`), `documents` (`DocumentEvent`, `DocumentEmail`, `DocumentSignature`), Django admin customizations (`home/admin.py`, `automation/admin.py`) | `/chatbot/`, `/forum/`, `/users/`, `/operations/`, `/admin/` | `operations.Incident` is an existing manual incident model; the monitor should reuse it |

Root URL map: `websity_project/urls.py`. Installed apps: `websity_project/settings.py` `INSTALLED_APPS` (line ~105). Note `platform_legacy/`, `builder/`, `analytics/`, `tools/` are **not** installed.

**Duplicate/legacy surface to be aware of:** `rpa_dashboard/models.py` defines a separate simulated RPA model (`RPAWorkflow`, `WorkflowRun`, `WorkflowStep`, status `SIMULATION`). The real console reads `automation.AutomationExecution`; the legacy pages remain at `/rpa/legacy/` and are labelled historical simulation. `platform_monitoring/views.py:execution_logs_view` still reads `rpa_dashboard.WorkflowRun`. A new Operations Monitor must treat `automation` as the single source of truth and not aggregate legacy simulation runs into operational KPIs.

---

### 1.4 Security and permissions

#### Access control
- `automation/access.py`: dedicated groups `RPA Operators`, `RPA Approvers`, `RPA Managers`; superuser bypass; `is_staff` grants **nothing**; anonymous → login redirect; authenticated unauthorized → 403.
- Migration: `automation/migrations/0008_rpa_access_groups.py` creates groups with no membership backfill.
- Applied to internal dashboards, lists, details, exports, retries, approvals, intake conversion, version approval, workflow/version create/edit (`automation/views.py`, `rpa_dashboard/views.py`).

#### Approvals
- Request approval: `AutomationRequest.approve()` / `reject()`; `automation/views.py:approve_request`.
- Version approval: `WorkflowVersion.approved` + `approved_by`; `automation/views.py:internal_version_approve`.
- Engine enforces approved version and active workflow.
- Operator retry: exact `SIDE_EFFECT_CONFIRMATION` string.
- **Gap:** no dual-control requirement, no step-up authentication, no approval object for AI proposals, no expiry/delegation model.

#### Tenant boundaries
- Customer workflow/execution querysets: `automation/views.py` (`_customer_workflows`, `_client_execution_qs`), `automation/operations.py` (`internal_*` querysets).
- Engine scope validation: `_validate_execution_scope`; cross-tenant is `404` (indistinguishable from missing).
- Internal vs customer separation: `managed_internally`, `execution_context`.
- **Gap:** `automation/views.py:admin_queue` and intake conversion are scoped to all requests (internal staff view), not per tenant; acceptable for internal-only but must be explicit in the policy model.

#### Secrets and credentials
- `automation/security/crypto.py`: Fernet envelope, key from `AUTOMATION_CREDENTIAL_ENCRYPTION_KEY`; development derives from `SECRET_KEY`.
- `IntegrationConnection` is tenant-scoped; `get_credentials()` decrypts.
- `automation/security/redaction.py`: `redact_text`, `redact_mapping`, `customer_safe_text`, `customer_safe_mapping`; `automation/operations.py` `safe_logs`/`safe_result`/`safe_failure_reason`.
- **Gap:** `decrypt_json` still accepts legacy plaintext dictionaries (line ~113) for backward compatibility; `encrypt_automation_credentials` exists to migrate. Should be retired before AI can read credentials.

#### Audit
- `ExecutionLog`, `ActionExecution`, `AutomationExecution.failure_history`, `AutomationRequest.history`, document events, CRM interactions.
- **Gap:** `AutomationRequest.history` is mutable JSON; no append-only, tamper-evident audit ledger; no AI decision/proposal audit.

#### Sensitive-operation restrictions
- Action allowlist only; no shell/eval.
- SSRF: `automation/security/ssrf.py` resolves and blocks private/reserved addresses, enforces port allowlist; **residual DNS-rebinding risk** documented in the module.
- Browser: internal-only, allowlist, isolated worker, downloads blocked.
- CSRF + POST for state changes.
- **Gap:** no rate limiting on the internal console, no per-action scopes, no policy engine, no autonomous-action kill switch.

#### Additional permission risks
- `workload/permissions.py:is_global_manager` returns true for any `is_staff` user (lines 67-82). This is a different app but a broad internal privilege that an operations AI must not inherit.
- Superuser bypass in `automation/access.py` means a compromised superuser has full RPA control.

---

### 1.5 Infrastructure and delivery

- Production fail-fast (`websity_project/settings.py`):
  - `DATABASE_URL` must be PostgreSQL
  - `USE_CELERY=True`
  - `AUTOMATION_EXECUTION_MODE=celery`
  - `CELERY_BROKER_URL`
  - `AUTOMATION_CREDENTIAL_ENCRYPTION_KEY`
  - `AUTOMATION_ALLOW_PRIVATE_OUTBOUND=False`
  - `ALLOWED_HOSTS` without `*`, `SITE_URL` HTTPS, trusted proxy for SSL redirect
- `REDIS_URL` falls back to `CELERY_BROKER_URL`; Channels/cache switch to Redis when present.
- Deploy artifacts: `Dockerfile`, `Dockerfile.browser`, `docker-compose.automation.prod.yml`.
- **No CI workflows found** (no `.github/`); integration tests are gated and must be run manually.
- Static manifest (`staticfiles/`) is gitignored; local template tests can fail until `collectstatic` runs.

---

## 2. Reusable components

| Component | Path | Reuse in target architecture | Change needed |
|---|---|---|---|
| Execution engine | `automation/execution/engine.py` | **Sole execution path** for all autonomous actions | None; treat as frozen contract |
| Action registry | `automation/execution/actions.py` | Tool implementations for side effects | Add new action types only via explicit registry review |
| Browser runtime | `automation/execution/browser.py`, `automation/security/ssrf.py` | Browser RPA fallback | None |
| Credentials | `automation/security/crypto.py`, `IntegrationConnection` | Scoped credentials for tools | Retire legacy plaintext fallback |
| Redaction | `automation/security/redaction.py`, `automation/operations.py` | Safe AI inputs/outputs and customer rendering | Extend for AI prompt/response logging |
| RPA roles | `automation/access.py`, migration `0008` | Human approver/operator identity | Add policy scopes, dual control |
| Intake conversion | `automation/intake.py` | Canonical request normalization | Extend to more intake sources |
| Internal console | `automation/views.py`, `rpa_dashboard/views.py`, templates | Approval and monitoring UI | Add proposal/approval queues |
| Operational metrics | `automation/operations.py` | Monitor + intelligence read model | None |
| Workload selectors | `workload/selectors.py` | Capacity, alerts, automation candidates | Expose via typed tool adapters |
| Root health APIs | `root_dashboard/services/queries.py`, `/root/api/health/`, `/root/api/infrastructure/` | Read-only platform health tools | None |
| SEO snapshots | `seo_analyzer/models.py` | Analysis/reporting tools | None |
| CRM/projects/documents | `crm/models.py`, `projects/models.py`, `documents/models.py` | Read-only context tools | None |
| Incident model | `operations/models.py:Incident` | Monitor incident lifecycle | Add linkage to executions/proposals |
| Celery | `websity_project/celery.py`, `automation/tasks.py` | Async execution, recovery, scheduled jobs | Add orchestrator/monitor tasks |
| Billing | `automation/billing/` | Internal cost/quota reference | None |
| Test harness | `automation/testing.py`, `automation/test_*.py` | Regression safety | Add AI/policy/monitor tests |

---

## 3. Missing components

| Target component | Exists? | Evidence / what is absent |
|---|---|---|
| **Operations Intelligence** (analysis, recommendations) | **No** | No LLM client, prompt registry, analysis models, recommendation objects, or evaluation harness |
| **Operations Orchestrator** (planning, scheduling, triggers) | **No** | `trigger` is data-only; only manual enqueue; no plan model (the `Plan` model is billing), no scheduler runtime, no DAG, no event bus, no cross-workflow coordination |
| **Operations Monitor** | **Partial** | Read-only dashboards and `operations.Incident`; no SLO rules, signal ingestion, automated incident lifecycle, or outcome tracking tied to proposals |
| **Approval Layer** | **Partial** | Request + version approval and `admin_queue`; no generic approval object, no proposal approval, no dual control/step-up, no expiry/delegation |
| **Internal API / tool registry** | **No** | Existing services are callable Python but not typed, scoped, versioned, or permission-checked for AI use |
| **Policy engine** | **No** | No autonomy levels, allow/deny rules, per-tool scopes, risk classification, or kill switch |
| **Incident / recovery manager** | **Partial** | Stale recovery and retry exist; no incident creation from failure patterns, no runbook automation, no escalation policy |
| **Autonomous loop / agent registry** | **No** | No agent identity, loop controller, budget, or termination conditions |
| **AI audit ledger** | **No** | No immutable record of proposal → decision → approval → execution |
| **Secrets retirement** | **Partial** | Legacy plaintext credential fallback remains |
| **Rate limiting / abuse controls** | **No** | No throttling on internal console or future AI endpoints |
| **CI** | **No** | No `.github/` workflows |

---

## 4. Integration risks and security concerns

### Risk register

| ID | Risk | Severity | Why it matters | Mitigation direction |
|---|---|---|---|---|
| R-01 | **No AI identity or scopes** | Critical | Any AI integration would run as a human/superuser or ambient process, with no least privilege | Service principal, explicit read-only tool scopes, no Django admin session |
| R-02 | **No persistent proposal/approval object** | Critical | AI recommendations would be ephemeral or mutate state directly; no accountability | `Proposal`/`ApprovalRequest` models with evidence, risk, reversibility, approver, decision, expiry |
| R-03 | **No policy engine / autonomy levels** | Critical | Cannot express “read freely, draft with review, execute only reversible low-risk actions” | Declarative policy + per-action risk class + kill switch |
| R-04 | **No tool registry** | High | Ad-hoc AI access to ORM/services invites tenant leaks and unbounded writes | Typed, versioned, permission-checked adapters; read-only by default |
| R-05 | **No scheduler/event runtime** | High | “Autonomous” would still mean a human clicking Run | Scheduler + event dispatcher that enqueues through the existing engine |
| R-06 | **Audit history is mutable JSON** | High | AI decisions and approvals need tamper-evident records | Append-only audit table/ledger with hash chaining or WORM storage |
| R-07 | **Privilege breadth** (`is_superuser` bypass, `is_staff` ⇒ workload global manager) | High | A compromised AI/human account can exceed intended scope | Explicit scopes, remove implicit `is_staff` privilege for ops, require dual control for high-risk |
| R-08 | **AI data exposure** | High | Customer PII/secret data could be sent to an external LLM | Redaction before prompting, data classification, provider DPA, regional hosting, no secrets in prompts |
| R-09 | **Prompt injection via intake/email/web** | High | Untrusted text can steer planning/tool selection | Treat all content as data, separate instructions from content, allowlisted tools, human approval |
| R-10 | **Browser RPA residual SSRF/DNS rebinding** | Medium | Documented residual risk in `ssrf.py` | Pin resolved IP where possible; keep browser internal-only; prefer APIs |
| R-11 | **Legacy plaintext credential fallback** | Medium | Credentials may be readable at rest | Complete `encrypt_automation_credentials` migration; remove fallback |
| R-12 | **No rate limiting/throttling** | Medium | Cost blowups and abuse of AI/console | Per-user/per-tool quotas, LLM token budgets, backoff |
| R-13 | **Duplicate automation sources of truth** (`rpa_dashboard` legacy simulation, `platform_monitoring` reading `WorkflowRun`) | Medium | Wrong metrics, false confidence, confusing operator UX | Canonicalize on `automation.AutomationExecution`; quarantine legacy read paths |
| R-14 | **No CI; gated integration suites** | Medium | Regressions in engine/security may ship undetected | CI with Postgres/Redis/Playwright jobs or hermetic substitutes |
| R-15 | **Uncommitted P0 work** | Medium | Phase 2 would build on an unreviewed baseline | Review, commit, and tag the P0 baseline first |
| R-16 | **Protected pending UI work** | Low | Merge conflicts/regressions in navbar/header | Keep Phase 2 changes out of those files; coordinate separately |
| R-17 | **External provider dependency** | Medium | LLM outage/rate limit can stall operations | Fallback to deterministic rules; queue and degrade gracefully |
| R-18 | **Cost/quota ambiguity** | Medium | Autonomous loops can burn tokens/executions | Budgets per workflow/tenant/day; hard stops |

### Detailed concerns

1. **Approval must precede enqueue, not live inside the run.** The engine has no intra-run human checkpoint. Any autonomous design must place approvals at plan/version boundaries and keep the engine’s “approved version + active workflow” invariant.
2. **The engine is not a planner.** It executes a linear step list from `WorkflowVersion.config`. Branching, fan-out, conditional retries, and cross-workflow dependencies are new orchestrator concerns; they must compile down to engine-supported steps or run as separate approved executions.
3. **Side-effect classification is action-level, not intent-level.** `retry_safety`, `post_send_unknown`, and `SIDE_EFFECT_CONFIRMATION` are good primitives, but the platform lacks a business-level “reversible/irreversible” label attached to a proposal.
4. **Tenant isolation is per-request, not per-AI-tool.** A tool registry must enforce tenant scope at the adapter boundary, never rely on the caller to pass a safe filter.
5. **`admin_queue` is global.** That is appropriate for a small internal team but must be a deliberate policy decision, not an implicit default, once AI proposes actions across customers.
6. **Legacy simulation must not feed operational decisions.** `platform_monitoring.execution_logs_view` reading `rpa_dashboard.WorkflowRun` is a correctness risk for a future monitor.

---

## 5. Proposed target architecture

### Design principles

1. **One execution path.** All side effects go through `automation.execution.engine` and the action registry.
2. **Intelligence is read-only by default.** AI can read via typed tools; it cannot write directly to business tables or call arbitrary HTTP.
3. **Propose, don’t act.** AI produces a `Proposal`; a human or policy approves; the orchestrator enqueues an approved workflow.
4. **Policy before autonomy.** Autonomy level is a property of the operation + policy, not a global switch.
5. **Everything is auditable.** Proposal, evidence, model/prompt version, decision, approval, execution, outcome.
6. **Prefer APIs/DB services over browser RPA.** Browser is a fallback with allowlists and isolation.
7. **Reuse the console.** Extend `/rpa/` and `/automation/admin/queue/` rather than building a second operations UI.

### Architecture diagram

```
                         ┌──────────────────────────────────────────────┐
                         │ Internal humans: operators, approvers,       │
                         │ managers (RPA groups + policy scopes)        │
                         └───────────────────┬──────────────────────────┘
                                             │ session/SSO, CSRF, 403
        ┌────────────────────────────────────▼────────────────────────────────────┐
        │ Presentation & control                                                  │
        │  /rpa/ console · /automation/internal/ · /automation/admin/queue/        │
        │  ops_monitor dashboards · proposal/approval inbox                        │
        └───────────────┬──────────────────────────────────────┬──────────────────┘
                        │                                      │
        ┌───────────────▼──────────────────┐      ┌────────────▼──────────────────┐
        │ OPERATIONS INTELLIGENCE (new)     │      │ OPERATIONS ORCHESTRATOR (new) │
        │ - request understanding           │      │ - plan/compile                │
        │ - intent + entity extraction      │      │ - schedule / event / manual   │
        │ - tool selection (read-only)      │      │ - dispatch via engine         │
        │ - recommendation + evidence       │      │ - dependency/coordination     │
        │ - proposal drafting               │      │ - budget + kill switch        │
        └───────────────┬──────────────────┘      └────────────┬──────────────────┘
                        │ typed, scoped tool calls              │ enqueue_workflow_execution
        ┌───────────────▼──────────────────┐      ┌────────────▼──────────────────┐
        │ INTERNAL TOOL REGISTRY (new)      │      │ AUTOMATION ENGINE (existing)   │
        │ read-only adapters by default     │      │ gates · idempotency · retries  │
        │ crm · workload · seo · monitoring │      │ worker claims · recovery       │
        │ documents · intake · automation   │      │ action safety · audit          │
        └───────────────┬──────────────────┘      └────────────┬──────────────────┘
                        │                                      │
        ┌───────────────▼──────────────────┐      ┌────────────▼──────────────────┐
        │ Existing Django services / DB     │      │ Celery workers                 │
        │ read models (no direct AI writes) │      │ default queue · browser queue  │
        └───────────────────────────────────┘      └────────────┬──────────────────┘
                                                                 │
                                                      ┌──────────▼──────────────┐
                                                      │ Browser worker (isolated)│
                                                      │ Playwright · allowlist   │
                                                      └──────────────────────────┘

        ┌─────────────────────────────────────────────────────────────────────────┐
        │ CROSS-CUTTING GOVERNANCE (new)                                          │
        │ Approval Layer: proposals, dual control, step-up, expiry                │
        │ Policy Engine: tool scopes, risk classes, autonomy levels, allow/deny   │
        │ Operations Monitor: SLOs, signals, incidents, outcome correlation       │
        │ AI Audit Ledger: immutable proposal → decision → approval → execution   │
        └─────────────────────────────────────────────────────────────────────────┘
```

### Request-to-outcome flow

1. **Capture** — intake record or operator request enters the platform (`AutomationRequest`, `WorkItem`, etc.).
2. **Understand** — Intelligence reads allowed context through the tool registry and produces a structured `Proposal` (intent, steps, tools, risk, reversibility, evidence, confidence, model/prompt version).
3. **Constrain** — Policy engine checks tool scopes, tenant, data classification, budget, and autonomy level; it may reject, require approval, or allow.
4. **Approve** — Human approver (RPA Approvers/Managers or delegated business owner) reviews evidence and approves the proposal/version. High-risk actions require dual control.
5. **Compile** — Orchestrator creates/updates an `AutomationWorkflow` + unapproved `WorkflowVersion` from the proposal, with explicit steps and no hidden dynamic code.
6. **Execute** — Orchestrator calls `enqueue_workflow_execution`; the engine enforces active workflow + approved version, idempotency, retries, and safety.
7. **Observe** — Monitor correlates `AutomationExecution`, `ActionExecution`, `ExecutionLog`, artifacts, and business outcome; opens/updates `operations.Incident` on failure patterns.
8. **Learn** — Outcomes feed evaluation metrics; proposals and prompts are versioned; policy thresholds are tuned. No silent self-modification.

### Trust boundaries

- **Untrusted input:** intake text, email bodies, web pages, chatbot messages, customer-provided documents.
- **Trusted control:** authenticated operators/approvers, policy engine, engine invariants.
- **Restricted:** credentials (never to LLM), cross-tenant data, browser destinations, outbound network.
- **Audited:** every proposal, approval, execution, retry, and policy override.

---

## 6. Recommended Django app/module structure

Additive apps only. Do **not** create a second execution engine or a customer-facing builder. Use an `ops_` prefix to avoid colliding with the existing `operations` app (HR/ops).

```
ops_common/                 # shared enums, risk classes, IDs, tenant helpers
    enums.py                # RiskClass, AutonomyLevel, ProposalStatus, ApprovalStatus
    ids.py                  # ULID/UUID helpers, correlation IDs

ops_tools/                  # internal tool registry (read-only by default)
    registry.py             # registration, discovery, versioning
    contracts.py            # ToolSpec: name, version, scopes, input/output schema, risk
    permissions.py          # per-tool scope checks, tenant enforcement
    adapters/
        crm.py              # crm.models read queries
        workload.py         # workload.selectors
        seo.py              # seo_analyzer snapshots/issues
        monitoring.py       # root_dashboard queries + health APIs
        documents.py        # documents models/events
        intake.py           # home/chatbot/dashboard_inquiry intake records
        automation_ops.py   # automation.operations metrics
    tests/

ops_intelligence/           # AI analysis + proposals (no side effects)
    models.py               # AnalysisRun, Proposal, ProposalStep, Evidence, ModelInvocation
    services.py             # analyze_request(), propose_plan(), explain()
    providers/
        base.py             # provider interface (timeout, retries, redaction hooks)
        fake.py             # deterministic test provider
        <vendor>.py         # one adapter per approved provider
    prompts/                # versioned prompt templates, never inline secrets
    policies.py             # prompt-injection defenses, content/data classification
    views.py                # proposal review UI (staff-only)
    tests/

ops_orchestrator/           # plans, schedules, triggers, dispatch (no new executor)
    models.py               # Plan, PlanStep, Schedule, TriggerBinding, DispatchLink
    compiler.py             # Proposal -> AutomationWorkflow/WorkflowVersion
    scheduler.py            # due schedules -> engine enqueue
    triggers/
        manual.py
        schedule.py
        event.py
        webhook.py          # signed, replay-protected, internal-only
    services.py             # dispatch via automation.execution.engine
    tasks.py                # Celery: due schedules, event fan-out
    tests/

ops_monitor/                # execution + outcome monitoring
    models.py               # MonitorRule, Signal, ExecutionOutcome, IncidentLink
    services.py             # correlate engine records, compute SLOs
    incident.py             # create/update operations.Incident, runbooks
    views.py                # monitor dashboards (reuse /rpa/ shell)
    tasks.py                # periodic evaluation
    tests/

ops_governance/             # policy, approvals, AI identity, audit
    models.py               # AIPrincipal, ToolScope, Policy, ApprovalRequest,
                            # ApprovalDecision, AutonomyGrant, AuditEvent
    policy.py               # evaluate(proposal | action) -> allow/deny/require_approval
    approvals.py            # dual control, step-up, expiry, delegation
    audit.py                # append-only ledger; hash chaining
    identity.py             # service principal, credential isolation
    views.py                # approval inbox; policy admin (manager-only)
    tests/
```

### What stays where

- **`automation/`** — execution engine, action registry, browser, credentials, engine-level audit. **Frozen semantics.**
- **`rpa_dashboard/`** — operator console UI. Extend for monitor/proposal views; keep legacy simulation quarantined.
- **`automation/admin_queue`** — becomes one approval surface; `ops_governance` supplies generic proposal approvals and dual control.
- **`operations/`** — HR/ops models; reuse `Incident`, `OperationsTask` rather than duplicating.
- **`workload/`** — `WorkItem` is the work unit for triage/routing; reuse selectors.
- **`root_dashboard/`** — health/infra read APIs; reuse, do not duplicate.

### Integration contracts

- **Tool call contract:** `ToolSpec(name, version, scopes, tenant_required, input_schema, output_schema, risk_class, read_only)`; adapters must enforce tenant and return redacted, bounded payloads.
- **Proposal contract:** `{intent, summary, steps[], tools[], required_scopes[], risk_class, reversible, evidence[], confidence, model, prompt_version}`.
- **Approval contract:** `{proposal_id, requested_by, approver, decision, reason, expires_at, dual_control}`.
- **Dispatch contract:** orchestrator may only call `enqueue_workflow_execution` with an approved version; it must never write `AutomationExecution` state or call action handlers directly.
- **Monitor contract:** read-only over `automation` models; may write `ops_monitor` signals and `operations.Incident`.

### Do-not-do list

- Do not add a second workflow/execution engine.
- Do not let AI call the ORM, admin, or arbitrary HTTP directly.
- Do not expose proposals, workflows, or execution to customers.
- Do not auto-approve irreversible actions in Phase 2.
- Do not store secrets or raw PII in prompts, proposals, logs, or audit records.
- Do not make `is_staff` or superuser the AI’s identity.
- Do not aggregate legacy simulation runs into operational KPIs.

---

## 7. Phased implementation roadmap

### Phase 2 — Governed foundation (assisted, no autonomy)

**Goal:** make it safe to introduce AI and proposals without granting execution power.

Deliverables:
1. **AI identity + policy skeleton** — `ops_governance.AIPrincipal`, `ToolScope`, `Policy`, `AutonomyLevel`; deny-by-default; no production write scopes.
2. **Read-only tool registry** — adapters for CRM, workload, SEO, monitoring, documents, intake, automation operations. Typed, tenant-scoped, bounded, redacted.
3. **Proposal + approval persistence** — `Proposal`, `ProposalStep`, `Evidence`, `ApprovalRequest`, `ApprovalDecision`; UI in the existing internal console.
4. **LLM provider abstraction** — one approved provider behind an interface, with deterministic `fake` provider for tests; redaction before send; token/timeout/budget caps; no tool-calling to write tools.
5. **Immutable audit ledger** — append-only `AuditEvent` with correlation IDs and hash chaining; link proposal → decision → approval → execution.
6. **Prompt-injection and data-classification controls** — untrusted content separation, allowlisted tools, output validation.
7. **Policy/approval hardening** — dual control for high-risk, step-up auth, approval expiry, rate limits, kill switch.
8. **Engine-adjacent scheduler spike** — a `Schedule` model and a due-schedule task that *proposes*, not executes, behind a feature flag.

**Exit criteria:** AI can analyze a request and produce a reviewable proposal with evidence; a human can approve; approval can create an unapproved draft workflow/version; nothing executes without the existing engine gates; audit is complete; all read tools are tenant-scoped and tested.

### Phase 3 — Assisted operations (human-in-the-loop execution)

**Goal:** convert approved proposals into real executions while keeping a human gate on every side effect.

Deliverables:
1. **Proposal → workflow compiler** — deterministic mapping to approved action types; no dynamic code.
2. **Approval-driven dispatch** — approver approves proposal + version; orchestrator enqueues; engine executes.
3. **Operations Monitor v1** — execution/outcome correlation, failure classification, stuck/dispatch-failed views; reuse `automation.operations` and `operations.Incident`.
4. **First three operations live** (Section 8), starting read-only/draft-only, then approved execution.
5. **Evaluation harness** — proposal quality, approval rate, false positives, time saved, failure rate.
6. **Cost/quota controls** — per-tool and per-day budgets.

**Exit criteria:** at least one operation runs end-to-end with human approval, measurable outcomes, and no unreviewed side effects.

### Phase 4 — Supervised autonomy (bounded, policy-gated)

**Goal:** allow pre-approved, reversible, low-risk operations to run on schedule/event without a per-run human click.

Deliverables:
1. **Runtime scheduler + event triggers** — signed webhooks, event subscriptions, replay protection.
2. **Autonomy grants** — per operation/customer/tool, bounded by risk class, reversibility, budget, and time window.
3. **Auto-approval for reversible actions** — e.g., draft creation, read-only analysis, internal notifications; irreversible actions still require a human.
4. **Incident-driven recovery** — auto-retry only where `retry_safety` permits; escalate unknown outcomes.
5. **Continuous evaluation + drift alerts** — monitor proposal/execution quality; auto-suspend on threshold breach.
6. **Kill switch and blast-radius controls** — global, per-customer, per-workflow.

**Exit criteria:** supervised operations run unattended within policy for a defined period with no safety incidents, and a documented rollback path.

### Phase 5 — Bounded autonomy at scale

**Goal:** expand coverage while keeping the same safety invariants.

Deliverables:
1. **More operations** (billing reconciliation, client reporting, onboarding, document follow-ups) added one at a time with risk review.
2. **Cross-workflow orchestration** — dependency graphs compiled to sequential approved executions, not a new engine.
3. **Policy learning** — thresholds tuned from outcomes, with human approval for policy changes.
4. **Resilience** — multi-provider LLM fallback, degraded deterministic mode, disaster recovery for audit ledger.
5. **Assurance** — periodic access reviews, red-team prompt injection, audit sampling.

**Exit criteria:** sustained reliability, cost, and security metrics; formal autonomy review per operation.

---

## 8. The first three internal operations

These are chosen for **low risk, high reuse, and clear human value**. Each starts read-only/draft-only and graduates to approved execution.

### Operation 1 — Intake triage and routing

**What:** Read new customer/internal requests, normalize them, classify intent/urgency/required service, detect duplicates, and propose an owner and next action. Create a draft `WorkItem`/`CRM Interaction` only after approval.

**Why first:** highest volume, lowest risk, immediately useful, and already has canonical intake models.

**Existing data sources:**
- `home/models.py` — `ConsultationRequest`, `WebsiteBuildRequest`, `APIRequest`, `RPAConsultationRequest`
- `dashboard_inquiry/models.py` — `DashboardInquiry`
- `chatbot/models.py` — `ChatLead`, `CallRequest`
- `automation/models.py` — `AutomationRequest` (canonical RPA request)
- `crm/models.py` — `Customer`, `ServiceRequest`, `Interaction`
- `workload/models.py` — `WorkItem`, `WorkAssignment`
- `workload/selectors.py` — capacity/assignment helpers

**Proposed flow:**
1. Read new records via `ops_tools/adapters/intake.py`.
2. Intelligence extracts intent, service line, urgency, missing info, duplicate likelihood, and suggested owner.
3. Produce a `Proposal` with evidence links and confidence.
4. Human approves in the internal console.
5. On approval, create a draft `WorkItem` and/or `Interaction`; do not message the customer automatically.
6. Monitor tracks time-to-triage and rework.

**Human gates:** all writes require approval in Phase 2–3; no outbound customer email.

**Risk:** low. Read + internal draft only. Main risk is misclassification; mitigate with confidence thresholds and easy override.

**Success metrics:** triage time, % auto-classified correctly, duplicate detection rate, rework rate.

---

### Operation 2 — Execution failure triage and recovery

**What:** Continuously inspect `AutomationExecution` records for failures, stuck runs, `dispatch_failed`, retry exhaustion, and `action_outcome_unknown`; correlate `ExecutionLog`/`ActionExecution`; propose retry, escalate, or open an incident.

**Why second:** directly improves the RPA platform’s reliability, uses the strongest existing data, and has a safe, bounded action set.

**Existing data sources:**
- `automation/operations.py` — `compute_dashboard_metrics`, `stuck_execution_queryset`, `dispatch_failed_queryset`, `due_retry_queryset`, `needs_review_queryset`, `safe_logs`, `safe_failure_reason`, `step_history`, `action_state_history`
- `automation/models.py` — `AutomationExecution`, `ActionExecution`, `ExecutionLog`
- `automation/services.py` — `retry_risk`, `retry_blockers`, `retry_internal_execution`, `SIDE_EFFECT_CONFIRMATION`
- `automation/management/commands/requeue_stale_executions.py`
- `operations/models.py` — `Incident`

**Proposed flow:**
1. Monitor polls/streams internal executions and classifies failures.
2. Intelligence explains likely cause using redacted logs and step history; recommends retry vs. fix vs. incident.
3. Proposal includes risk, side-effect classification, and required confirmation.
4. Operator approves; orchestrator calls `retry_internal_execution` (which requires `SIDE_EFFECT_CONFIRMATION` for side-effecting retries) or creates an `operations.Incident`.
5. Monitor records the outcome and updates the recommendation model.

**Human gates:** retries with external side effects require explicit confirmation; unknown-outcome actions escalate, never auto-retry.

**Risk:** medium-low. Must never retry unsafe actions; reuse engine’s `retry_safety` and `RETRYABLE_FAILURE_CODES`.

**Success metrics:** mean time to recovery, retry success rate, unsafe-retry count (must be zero), incident precision.

---

### Operation 3 — Weekly SEO and platform-health operations brief

**What:** Read SEO monitoring snapshots/issues and platform health/infrastructure metrics, identify regressions and priorities, and draft an internal (and later client-safe) brief. Sending requires approval.

**Why third:** read-only, high-value, and exercises the “analysis → draft → approve → deliver” pattern without touching production state.

**Existing data sources:**
- `seo_analyzer/models.py` — `SEOMonitoringSnapshot`, `SEOIssue`, `SEOHistoricalReport`, `URLIntelligenceIssue`, `SEOPageAudit`
- `platform_monitoring/models.py` — `PerformanceCheck`, `GA4Report`
- `root_dashboard/services/queries.py` — `get_platform_health`, `get_alerts`, `get_service_overview`
- `/root/api/health/`, `/root/api/infrastructure/`
- `automation/operations.py` — RPA reliability context
- `documents/models.py` — optional report/PDF generation

**Proposed flow:**
1. Gather snapshots and health signals for the period.
2. Intelligence ranks regressions, explains likely causes, and drafts a brief with evidence.
3. Approver reviews; on approval, save as an internal document/report and optionally send to a defined internal list.
4. Monitor tracks delivery and follow-up actions.

**Human gates:** external/client delivery always requires approval; no automatic publishing.

**Risk:** low. Read-only analysis + draft. Main risk is incorrect conclusions; mitigate with evidence citations and confidence.

**Success metrics:** report production time, issues identified, action follow-through, client/internal satisfaction.

---

## 9. Phase 2 recommendation and blockers

### Recommendation

**Proceed to Phase 2 with a narrow, governance-first scope: “Governed Read-Only Intelligence + Proposal/Approval Foundation.”**

Phase 2 should:
1. Establish an AI service principal with deny-by-default, read-only tool scopes.
2. Build a typed internal tool registry over existing services (no writes).
3. Persist proposals, evidence, approvals, and an immutable audit ledger.
4. Add one LLM provider behind an abstraction with a deterministic fake for tests, strict redaction, budgets, and no write tools.
5. Extend the existing internal console for proposal review and approval.
6. Add policy/autonomy-level primitives and a kill switch, but keep **all** execution behind the existing engine and human approval.
7. Add a scheduler/trigger *proposal* spike behind a feature flag; do not enable unattended execution.

Phase 2 must **not**:
- modify engine lifecycle semantics, retry rules, or safety gates;
- add AI write access to business tables;
- add per-run autonomous approvals;
- expose anything to customers;
- touch the protected White Header/Navbar files.

### Blockers

**Hard blockers (must resolve before Phase 2 code):**

1. **P0 baseline is uncommitted.** Review, test, and commit the current P0 remediation so Phase 2 has a stable baseline.
2. **No LLM provider decision.** Choose vendor/model, data residency, retention, and whether customer data may leave the boundary. Complete a DPIA/security review.
3. **No AI identity model.** Define service principal, credential storage, scopes, and rotation.
4. **No proposal/approval persistence.** Define the objects and approval semantics (single vs. dual control, expiry, delegation).
5. **No tool registry.** Define `ToolSpec`, tenant enforcement, redaction, and versioning.
6. **No policy/autonomy model.** Define risk classes, reversibility, allowed tool scopes, and kill switch.
7. **Audit immutability gap.** Decide the ledger design and retention.
8. **Rate limiting/dual control gaps.** Add throttling and step-up for high-risk approvals.
9. **Legacy credential fallback.** Complete encryption migration and remove plaintext acceptance.

**Soft blockers / dependencies:**

10. **No CI.** Add automated checks; integration tests currently need PostgreSQL/Redis/Playwright and are skipped locally.
11. **Staging environment** with Postgres, Redis, and a real browser worker for end-to-end validation.
12. **Ownership and on-call** for autonomous operations, incident response, and model/provider failures.
13. **Budget/cost controls** for LLM tokens and execution volume.
14. **Pending White Header/Navbar work** should land or be explicitly coordinated to avoid template conflicts.
15. **UI scope discipline** — reuse `/rpa/` and `/automation/internal/`; avoid new customer-facing surfaces.

### Suggested Phase 2 acceptance tests

- An AI principal cannot read outside its tenant or call a write tool.
- A proposal cannot execute; only an approved version enqueued through the engine can.
- Cross-tenant proposal/tool access returns 404/403 consistently.
- Secrets and PII are absent from prompts, proposals, logs, and audit records.
- Prompt-injection fixtures cannot select unapproved tools or bypass approval.
- Every proposal/approval/execution has a correlated, append-only audit trail.
- Rate limits and budgets stop runaway loops.
- Engine regression suite remains green (including gated suites in staging).

---

## Appendix A — Exact path index

**Engine and execution**
- `automation/models.py`
- `automation/execution/engine.py`
- `automation/execution/actions.py`
- `automation/execution/browser.py`
- `automation/execution/artifacts.py`
- `automation/execution/action_state.py`
- `automation/execution/errors.py`
- `automation/security/crypto.py`
- `automation/security/redaction.py`
- `automation/security/ssrf.py`
- `automation/services.py`
- `automation/operations.py`
- `automation/tasks.py`
- `automation/access.py`
- `automation/intake.py`
- `automation/views.py`
- `automation/urls.py`
- `automation/billing/{base,service,stripe_adapter}.py`
- `automation/management/commands/{automation_healthcheck,encrypt_automation_credentials,requeue_stale_executions,seed_website_data_collection_demo}.py`

**Infrastructure**
- `websity_project/settings.py`
- `websity_project/celery.py`
- `websity_project/urls.py`
- `Dockerfile`
- `Dockerfile.browser`
- `docker-compose.automation.prod.yml`

**Operator console**
- `rpa_dashboard/views.py`
- `rpa_dashboard/urls.py`
- `rpa_dashboard/models.py` (legacy simulation)
- `automation/templates/automation/internal/*.html`
- `automation/templates/automation/admin_queue.html`
- `automation/templates/automation/automation_detail.html`

**Business modules**
- `crm/models.py`, `crm/tasks.py`, `crm/urls.py`
- `projects/models.py`, `projects/urls.py`
- `workload/models.py`, `workload/selectors.py`, `workload/permissions.py`, `workload/api_urls.py`
- `platform_monitoring/models.py`, `platform_monitoring/views.py`, `platform_monitoring/urls.py`
- `seo_analyzer/models.py`, `seo_analyzer/urls.py`
- `operations/models.py`, `operations/urls.py`
- `documents/models.py`, `documents/urls.py`, `documents/tasks.py`
- `dashboard_inquiry/models.py`, `dashboard_inquiry/urls.py`
- `home/models.py`, `home/urls.py`, `home/views.py`
- `chatbot/models.py`, `chatbot/search.py`, `chatbot/urls.py`
- `community/models.py`, `community/services.py`
- `branding/models.py`, `branding/reports.py`, `branding/api/`, `branding/tasks.py`
- `root_dashboard/services/queries.py`, `root_dashboard/urls.py`

**Tests**
- `automation/test_*.py`, `automation/tests.py`, `automation/testing.py`
- `rpa_dashboard/tests.py`, `rpa_dashboard/test_phase4.py`
- `home/tests_rpa.py`, `chatbot/tests.py`, `chatbot/tests_handoff.py`

**Migrations (current working tree)**
- `automation/migrations/0001_initial.py` … `0008_rpa_access_groups.py`
- `home/migrations/0007_rpaconsultationrequest_converted_request.py`
- `chatbot/migrations/0007_chatlead_converted_request.py`

---

## Appendix B — Relevant settings and environment keys

| Key | Default / requirement |
|---|---|
| `DJANGO_ENV` | `production`/`prod`/`staging` enable production checks |
| `DEBUG` | Must be `False` in production |
| `DATABASE_URL` | PostgreSQL required in production; SQLite fallback in dev |
| `REDIS_URL` | Optional; falls back to `CELERY_BROKER_URL` |
| `USE_CELERY` | Default `False`; `True` required in production |
| `CELERY_BROKER_URL` | Default `redis://localhost:6379/0`; required in production |
| `AUTOMATION_EXECUTION_MODE` | `inline`/`celery`; `celery` required in production |
| `AUTOMATION_CREDENTIAL_ENCRYPTION_KEY` | Required in production |
| `AUTOMATION_EXECUTION_TIMEOUT_SECONDS` | 60 |
| `AUTOMATION_MAX_EXECUTION_ATTEMPTS` | 3 |
| `AUTOMATION_MAX_OPERATOR_RETRIES` | 2 |
| `AUTOMATION_RETRY_BACKOFF_SECONDS` | 2 |
| `AUTOMATION_STALE_EXECUTION_SECONDS` | 900 |
| `AUTOMATION_MAX_STEPS` | 20 |
| `AUTOMATION_MAX_PAYLOAD_BYTES` | 65536 |
| `AUTOMATION_INTERNAL_REQUIRE_SUBSCRIPTION` | `False` |
| `AUTOMATION_CLIENT_REPORTS_ENABLED` | `False` |
| `AUTOMATION_ALLOW_PRIVATE_OUTBOUND` | `False`; must be false in production |
| `AUTOMATION_ALLOWED_OUTBOUND_PORTS` | `80,443,8443` |
| `AUTOMATION_OUTBOUND_TIMEOUT_SECONDS` | 10 |
| `AUTOMATION_MAX_HTTP_RESPONSE_BYTES` | 1048576 |
| `AUTOMATION_MAX_EMAIL_RECIPIENTS` | 20 |
| `AUTOMATION_WEBHOOK_MAX_BODY_BYTES` | 1048576 |
| `AUTOMATION_BROWSER_WORKER` | `False`; `True` only in browser worker |
| `AUTOMATION_ALLOW_INLINE_BROWSER` | `False` |
| `AUTOMATION_BROWSER_QUEUE` | `browser` |
| `AUTOMATION_PLAYWRIGHT_BROWSER` | `chromium` |
| `AUTOMATION_BROWSER_HEADLESS` | `True` |
| `AUTOMATION_BROWSER_NAVIGATION_TIMEOUT_SECONDS` | 15 |
| `AUTOMATION_BROWSER_ACTION_TIMEOUT_SECONDS` | 10 |
| `AUTOMATION_BROWSER_VIEWPORT_WIDTH/HEIGHT` | 1280/720 |
| `AUTOMATION_BROWSER_JS_HEAP_MB` | 256 |
| `AUTOMATION_BROWSER_MAX_SCREENSHOT_BYTES` | 5242880 |
| `AUTOMATION_BROWSER_MAX_EXTRACT_FIELDS` | 25 |
| `AUTOMATION_BROWSER_MAX_TEXT_CHARS` | 4000 |
| `AUTOMATION_BROWSER_MAX_VALUES_PER_FIELD` | 50 |
| `AUTOMATION_ARTIFACT_ROOT` | Configured artifact directory |
| `AUTOMATION_STRIPE_WEBHOOK_SECRET` | Billing webhook verification |
| `CELERY_TASK_TIME_LIMIT` / `SOFT_TIME_LIMIT` | 300 / 240 |

---

## Appendix C — Verification performed during this audit

Read-only inspection plus targeted Django checks; no application code or migrations modified.

| Check | Result |
|---|---|
| `manage.py check` | `System check identified no issues (0 silenced).` |
| `manage.py makemigrations --check --dry-run` | `No changes detected` |
| Targeted P0 suites (`automation.test_access`, `test_intake`, `test_customer_errors`) | 18 tests OK |
| Affected suites (`automation.test_phase2`, `rpa_dashboard.test_phase4`, `rpa_dashboard.tests`, `home.tests_rpa`) | 84 tests OK |
| Full RPA/logic suite (`automation`, `rpa_dashboard`, `home.tests_rpa`) | 256 tests OK (skipped=15) |
| `home.tests_rpa` | 28 tests OK |
| `chatbot` | 138 tests, 1 pre-existing failure tied to pending White Header/Navbar work |

The 15 skips are platform-gated: PostgreSQL (`DATABASE_URL`), Celery/Redis broker, real Playwright Chromium, and PyYAML-gated Compose checks.

**This audit did not:** modify code, migrations, permissions, templates, or data; stage, commit, or push; touch the protected White Header/Navbar files.

---

*End of Phase 1 audit.*
