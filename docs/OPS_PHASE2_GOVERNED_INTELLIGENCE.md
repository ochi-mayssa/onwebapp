# Phase 2 — Governed Read-Only Intelligence + Proposal / Approval

**Status:** foundational, additive, read-only. No autonomous execution.
**Date:** 2026-12-13
**Scope:** internal OnWebApp operations only. This is not a customer-facing RPA product, workflow builder, or execution engine.

---

## 1. What this phase delivers

Six additive Django apps that provide the *governance envelope* around the existing
`automation` execution engine:

| App | Responsibility |
| --- | --- |
| `ops_common` | Shared enums, correlation ids, error types, strict JSON-schema validator. |
| `ops_tools` | Explicitly registered, read-only, tenant-aware internal tools. |
| `ops_governance` | AI service principals, scopes, approval policies, kill switch, immutable audit chain. |
| `ops_intelligence` | Versioned prompts, provider abstraction, mock provider, redaction, token/cost budgets. |
| `ops_orchestrator` | Persistent proposals, lifecycle transitions, evidence, human approval records. |
| `ops_monitor` | Observation interface over the canonical `automation.AutomationExecution` ledger. |

Nothing in this phase executes a workflow, mutates business data on behalf of an
AI identity, or changes the automation engine. Phase 4 builds one internal
read-only analyst on top of this envelope; see
`docs/OPS_PHASE4_OPERATIONS_ANALYST.md`. Phase 5 later adds a separate,
human-controlled dispatch bridge while preserving this approval contract; see
`docs/OPS_PHASE5_APPROVAL_AND_EXECUTION.md`.

---

## 2. Architecture

```
                     ┌────────────────────────────────────────────┐
 human operator ───► │ ops_intelligence.analyze_request           │
                     │  kill switch → principal → prompt → budget │
                     └───────────────┬────────────────────────────┘
                                     │ mock / local ollama
                                     ▼
                     ┌────────────────────────────────────────────┐
                     │ validated structured output (strict schema)│
                     └───────────────┬────────────────────────────┘
                                     ▼
                     ┌────────────────────────────────────────────┐
                     │ ops_orchestrator.create_from_analysis      │
                     │  draft proposal + steps + evidence         │
                     └───────────────┬────────────────────────────┘
                     submit (human)  │
                                     ▼
                     ┌────────────────────────────────────────────┐
 human approver ───► │ record_decision (approve / reject)         │
                     │  can_approve · not requester · not AI      │
                     └───────────────┬────────────────────────────┘
                                     ▼
                     ┌────────────────────────────────────────────┐
                     │ approved / rejected  (NO execution)        │
                     └────────────────────────────────────────────┘

 ops_tools ◄── invoked with a server-side ToolContext (principal + tenant)
 ops_monitor ◄── observes automation.AutomationExecution rows only
 ops_governance.audit ◄── every state change appends an immutable event
```

The intelligence layer can read through `ops_tools`, but it cannot write. The
orchestrator records proposals and decisions, but it cannot execute. Execution
remains the exclusive responsibility of the existing `automation` engine.

---

## 3. Data model

### `ops_governance`

| Model | Key fields | Notes |
| --- | --- | --- |
| `AIServicePrincipal` | `name`, `token_prefix`, `token_hash`, `is_active`, `expires_at` | Not a Django user. `is_staff`/`is_superuser` are hard-coded `False`; `is_authenticated` is `False`. Raw token shown once at creation only. |
| `ToolScope` | `code` | e.g. `crm.read`, `automation.read`, `platform.read`, `ops.propose`. |
| `AIPrincipalScope` | `principal`, `scope`, `expires_at` | Unique per principal/scope; expired grants are ignored. |
| `ApprovalPolicy` | `risk_class`, `required_approvals`, `allowed_approver_groups` | Policy may raise thresholds; a hard floor prevents lowering high/critical below 2. |
| `KillSwitch` | `is_enabled`, `reason`, `updated_by`, `updated_at` | Singleton. Default `False` = intelligence blocked. |
| `AuditEvent` | `sequence`, `event_type`, `actor_type`, `actor_user_id`, `principal_id`, `object_type`, `object_id`, `action`, `decision`, `payload`, `payload_hash`, `previous_hash`, `event_hash` | Append-only, hash-chained. Actor ids are plain integers (no cascading FKs). |
| `AuditChainState` | `last_hash`, `last_sequence` | Singleton head pointer. Appends lock this row on databases that support `SELECT … FOR UPDATE`. |

### `ops_intelligence`

| Model | Key fields | Notes |
| --- | --- | --- |
| `PromptTemplate` | `name`, `version`, `system_prompt`, `user_template`, `output_schema`, `is_active`, `checksum` | Unique `(name, version)`. Checksum recomputed on save. Defaults registered idempotently. |
| `ModelInvocation` | `provider`, `model_name`, `prompt_template`, `prompt_name`, `prompt_version`, `prompt_sha256`, `principal`, `status`, `structured_output`, `input_tokens`, `output_tokens`, `cost_estimate`, `error_code`, `correlation_id` | Raw rendered prompt is never stored — only its SHA-256. |

### `ops_orchestrator`

| Model | Key fields | Notes |
| --- | --- | --- |
| `OperationalProposal` | `correlation_id`, `title`, `summary`, `intent`, `status`, `risk_class`, `reversible`, `confidence`, `tenant`, `requested_by_human`, `proposed_by_principal`, `model_invocation`, `plan`, `approvals_required`, `submitted_at`, `decided_at`, `approved_by`, `rejected_by`, `rejection_reason`, `expires_at` | Statuses: draft, submitted, approved, rejected, withdrawn, expired. |
| `ProposalStep` | `order`, `action`, `description` | Ordered, unique per proposal. Inert description only. |
| `EvidenceReference` | `source`, `reference` | Points at evidence; does not embed it. |
| `ApprovalRecord` | `approver`, `approver_user_id_snapshot`, `approver_username`, `decision`, `reason`, `correlation_id` | One decision per human per proposal. Snapshot survives user deletion. |

### `ops_monitor`

| Model | Key fields | Notes |
| --- | --- | --- |
| `ExecutionObservation` | `execution` (OneToOne to `automation.AutomationExecution`), `workflow_id`, `tenant_id`, `status`, `failure_code`, `attempt_count`, `execution_context` | Observes real engine rows only. |
| `OutcomeRecord` | `proposal`, `execution`, `outcome`, `metrics` | Links a later outcome to a proposal/execution without executing anything. |
| `IncidentLink` | `execution`, `incident` (`operations.Incident`), `reason` | Unique execution/incident pair. |

---

## 4. Permission model

### AI identity

- AI identities are `AIServicePrincipal` rows, **not** Django users.
- They cannot be staff, superuser, or authenticate through Django auth.
- A principal is inactive by default. Activation and scope grants are audited.
- Bearer tokens are stored only as SHA-256 hashes plus a short prefix.

### Scopes (deny by default)

Built-in tool scopes:

| Tool | Required scope | Tenant required |
| --- | --- | --- |
| `crm.customer_summary` | `crm.read` | yes |
| `automation.execution_summary` | `automation.read` | yes |
| `automation.execution_failures` (Phase 4) | `automation.read` | yes |
| `monitoring.platform_health` | `platform.read` | no |

Intelligence additionally requires `ops.propose` on the principal. A tool is
invoked only when the principal holds **all** declared scopes.

### Tenant boundary

- `ToolContext.tenant_id` is authoritative and is never read from the payload.
- `crm.customer_summary` filters by `pk=context.tenant_id`; a missing tenant
  returns an access error rather than confirming existence.
- `automation.execution_summary` filters internal executions by
  `client_id=context.tenant_id`.

### Approval

A proposal decision requires all of:

1. an authenticated, active Django user;
2. `automation.access.can_approve` (superuser, `RPA Approvers`, or `RPA Managers`);
3. the approver is not the requesting human (self-approval rejected);
4. the approver is not an AI principal (AI principals are not Django users);
5. one decision per human per proposal;
6. the proposal is `submitted`;
7. if a policy declares allowed groups, membership in one of them.

Thresholds: low/medium = 1, high/critical = 2 (policy may raise, never lower
below the floor).

### Kill switch

Intelligence runs only when **both** are true:

- `settings.OPS_INTELLIGENCE_ENABLED` (env `OPS_INTELLIGENCE_ENABLED`);
- the singleton `KillSwitch.is_enabled` is `True`.

The switch defaults to disabled, fails closed on read errors, and can only be
changed by an authenticated human `RPA Managers` member or superuser. Every
change is audited.

---

## 5. Enforcement points

| Requirement | Enforced in |
| --- | --- |
| No write-capable tools | `ToolSpec.__post_init__` + `ToolRegistry.register` reject non-read-only tools. |
| No dynamic imports | Tools are a fixed tuple in `ops_tools/builtin.py`; no dotted-path resolution. |
| Strict input/output validation | `ops_common.schema.validate` (`additionalProperties=False` by default) in `ToolRegistry.invoke`. |
| No secret leakage | `automation.security.redaction` is reused for tool output, audit payloads, prompt variables and model input. Audit payloads are size-capped. |
| Immutable audit | `AuditEvent.save` rejects updates; `delete`, queryset `update`/`delete`, `bulk_create`/`bulk_update` raise `AuditEventImmutable`; hash chain is verifiable. |
| AI cannot approve | `ops_orchestrator.services._require_human` rejects non-`is_authenticated` actors; `AIServicePrincipal.is_authenticated` is `False`. |
| No self-approval | `record_decision` compares approver id to `requested_by_human_id`. |
| No autonomous execution | No service imports or calls the automation engine; approval only writes proposal/approval/audit rows. |
| Canonical execution truth | `ops_monitor.services` only accepts `automation.AutomationExecution` and explicitly rejects `rpa_dashboard`. |
| Provider lock-down | `providers.factory` supports only `mock` and loopback-only `ollama`; anything else raises `ProviderNotConfigured`. See `docs/OPS_PHASE3_OLLAMA_LOCAL_INTEGRATION.md`. |

---

## 6. Tests

Phase 2 suites (53 tests; 69 total after the Phase 3 Ollama tests; 86 total
after the Phase 4 operations-analyst tests):

- `ops_tools.tests` — read-only enforcement, registration, scopes, tenant
  isolation, input/output validation, output size caps, inactive principals.
- `ops_governance.tests` — identity isolation, token authentication, scope
  expiry, kill switch authorization/fail-safe, audit append-only and hash chain,
  payload redaction, approval policy floors.
- `ops_intelligence.tests` — mock provider, provider lock-down, determinism,
  kill switch gate, inactive/unauthorized principals, input budget,
  prompt-variable redaction, no raw prompt persistence. Local Ollama HTTP tests
  live in `test_ollama.py`.
- `ops_orchestrator.tests` — proposal lifecycle, thresholds, rejection,
  withdrawal, approval authorization, self-approval rejection, AI approver
  rejection, duplicate decision rejection, no execution side effects.
- `ops_monitor.tests` — observation of canonical executions, rejection of
  legacy simulated runs, outcome/incident links, static check that the monitor
  does not import `rpa_dashboard`.

Regression: `automation.test_access`, `test_intake`, `test_customer_errors`,
`test_phase2`, `test_execution` — 59 tests pass.

Commands run:

```
python manage.py check
python manage.py makemigrations --check --dry-run   # No changes detected
python manage.py test ops_common ops_tools ops_governance ops_intelligence ops_orchestrator ops_monitor
```

---

## 7. Security limitations

- **Mock is the default provider.** A local, loopback-only Ollama provider was
  added in Phase 3 for development; no hosted LLM is connected and output must
  not be treated as production analysis.
- **No execution.** Approved proposals do not trigger workflows. That is a
  deliberate Phase 3/4 decision, including for the Phase 4 analyst draft.
- **Audit immutability is application-level.** Ordinary ORM updates/deletes are
  blocked, but a database superuser or raw SQL can still rewrite rows. Production
  hardening should add database-level permissions, append-only storage, or an
  external WORM sink.
- **Hash chain is tamper-evident, not tamper-proof.** It can detect rewriting
  only if an external anchor of the latest hash is kept.
- **Token model is minimal.** No rotation UI, no per-principal rate limit, no
  mTLS/short-lived credentials, and no revocation cache.
- **Approval policy groups are optional.** When empty, any user with
  `can_approve` may decide; configure explicit groups before production use.
- **No URLs/views/UI.** This phase is a service/model foundation. Operators
  currently interact through Django admin/shell or future governed views.
- **SQLite is the local dev database.** `select_for_update` is skipped when the
  backend does not support it; chain serialization under high concurrency should
  be re-verified on PostgreSQL.
- **No external secret store.** Redaction is pattern/key based and can miss
  novel secret formats.

---

## 8. Unresolved decisions

1. **Vendor and data residency** for a non-local/production provider — a local
   Ollama provider is available for development only; hosted providers remain
   blocked. See `docs/OPS_PHASE3_OLLAMA_LOCAL_INTEGRATION.md`.
2. **Which operations are approved for later execution**, and how an approved
   proposal maps to an `AutomationExecution` without broadening the engine
   contract. Phase 4 deliberately leaves this unresolved.
3. **Retention policy** for audit events, invocations and proposals.
4. **Approval group design** — whether to reuse `RPA Approvers/Managers` or add
   dedicated operations-approval groups.
5. **Tenant model** — `crm.Customer` is used as the tenant today; multi-tenant
   organizations may need a distinct tenant entity.
6. **Audit anchoring** — whether to publish the chain head to an external store
   for stronger tamper evidence.
7. **Operator UI** — proposal inbox, approval screen and kill-switch control
   panel are not part of this phase.

---

## 9. Enabling safely

Intelligence remains off by default. To run the mock provider — or the local
Ollama provider described in `docs/OPS_PHASE3_OLLAMA_LOCAL_INTEGRATION.md` — in a
controlled environment:

1. Set `OPS_INTELLIGENCE_ENABLED=True` for the deployment.
2. Create an `AIServicePrincipal` with `ops.propose` (and only the read scopes
   it needs), then activate it.
3. Have an `RPA Managers` member or superuser enable the kill switch with a
   reason; the change is audited.
4. Run `ops_intelligence.services.analyze_request`, then create a proposal via
   `ops_orchestrator.services.create_from_analysis`.
5. Submit and approve through `submit_proposal` / `record_decision`.
6. For the bounded failure analyst, call
   `ops_intelligence.agent.analyze_execution_failures` with a tenant id; it
   creates one draft proposal only. See
   `docs/OPS_PHASE4_OPERATIONS_ANALYST.md`.

Disable the kill switch to stop intelligence immediately.
