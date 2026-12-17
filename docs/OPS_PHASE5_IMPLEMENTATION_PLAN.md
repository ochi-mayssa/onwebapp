# Phase 5 — Implementation Plan (pre-code)

**Status:** preflight complete; implementation plan recorded before any Phase 5 code changes.
**Date:** 2026-12-16
**Scope:** minimal, human-governed approval and controlled execution bridge on top of the existing `automation` engine.

---

## 1. Preflight findings

### Working tree

- `git status --short --untracked-files=all`: **1,244 entries**.
- Staged files: **24**; unstaged files: **679**; untracked entries: **947**.
- `websity_project/settings.py` remains `MM` with pre-existing staged changes plus earlier assistant unstaged Phase 2–4 changes.
- Protected UI files already had pre-existing changes before Phase 5:
  - `templates/base.html`
  - `templates/home/index.html`
  - `templates/_nav_auth_menus.html`
  - `templates/automation/workflow-vs-workload-automation.html`
  - `static/css/styles.css`
- No Phase 5 conflicts were found. No existing change will be overwritten, reset, discarded, stashed, staged, committed, or pushed.

### Documentation read

- `AUTONOMOUS_OPERATIONS_ARCHITECTURE_AUDIT.md`
- `docs/OPS_PHASE2_GOVERNED_INTELLIGENCE.md`
- `docs/OPS_PHASE3_OLLAMA_LOCAL_INTEGRATION.md`
- `docs/OPS_PHASE4_OPERATIONS_ANALYST.md`

### Existing `ops_*` implementation

- Six additive service/model apps exist; there are no `ops_*` views, URLs, admin files, tasks, or `ready()` hooks.
- `OperationalProposal` statuses currently: `draft`, `submitted`, `approved`, `rejected`, `withdrawn`, `expired`.
- `submit_proposal`, `record_decision`, `withdraw_proposal` and `expire_proposal` already use `@transaction.atomic` and `select_for_update()`.
- Human approval already requires `is_authenticated`, `is_active`, `automation.access.can_approve`, non-self-approval, optional approver groups, one decision per human, and risk thresholds.
- AI principals hard-code `is_authenticated = False`, so they cannot approve.
- `AuditEvent` is append-only, hash-chained, redacted and size-capped at the application layer.
- Tool registry accepts only `read_only` tools. No write or execute scope exists.
- `OperationalProposal.plan` is unversioned JSON. `analysis_key` is dedup metadata only. There is no approved-content hash, no execution intent, and no execution mapping.
- `expire_proposal()` exists but has no caller.

### Existing automation lifecycle

- Canonical side-effect entry point: `automation.execution.engine.enqueue_workflow_execution(...)`.
- It validates workflow status, tenant, context, staff operator, approved immutable `WorkflowVersion`, payload size, browser policy, and billing/quota; it uses unique `execution_key` and handles insert races.
- `dispatch_execution(...)` chooses Celery or inline execution. Worker `execute_workflow_task` has `max_retries=0`; engine owns bounded retries and action idempotency.
- Unsafe outcomes (`post_send_unknown`, `worker_lost`, mutating HTTP ambiguity) are not auto-retried.
- Existing action allowlist includes `email`, `http_request`, browser actions, and `save_result`.
- `save_result` is the only existing action with no external network/browser side effect; it writes bounded, sanitized result metadata only.
- No existing business-level reversible action exists. Rather than add a new automation action type, Phase 5 will allowlist only `save_result` with server-built parameters.

### Migrations inspected

- `ops_governance/migrations/0001_initial.py`
- `ops_intelligence/migrations/0001_initial.py`
- `ops_orchestrator/migrations/0001_initial.py`
- `ops_monitor/migrations/0001_initial.py`, `0002_initial.py`
- `automation/migrations/0001_initial.py` through `0008_rpa_access_groups.py`

Phase 5 will add one new `ops_orchestrator` migration. No `automation` migration is planned.

---

## 2. Design decisions

1. **Extend, do not replace, the proposal lifecycle.** Add `executing`, `completed` and `failed` to `ProposalStatus`; keep existing statuses and transition helpers.
2. **Separate approval from dispatch.** `record_decision()` will seal the approved plan hash but will not enqueue, call the engine, create a workflow, or execute anything.
3. **One executable proposal type.** Only Phase 4 `execution_failure_analysis` proposals with a current, verified plan may execute.
4. **One allowlisted action.** Server-built `save_result` with fixed keys and no network, browser, shell, filesystem, HTTP, email, or arbitrary parameters.
5. **No new AI scopes and no write tools.** The bridge is server-side, invoked only by an authenticated human with `automation.access.can_operate`.
6. **Stable idempotency.** The immutable execution intent carries a deterministic `execution_key` derived from proposal id, tenant id and approved plan hash. Reuse of the same intent cannot create a second `AutomationExecution`.
7. **Material-modification guard.** Store `plan_hash` and `approved_plan_hash`; recompute from canonical `plan`, ordered steps and evidence at dispatch. A mismatch blocks execution.
8. **Evidence revalidation.** At dispatch, verify evidence references against `EvidenceReference` rows and confirm execution refs belong to `automation.AutomationExecution` rows for the proposal tenant and internal context.
9. **Kill switch.** Add a separate deployment flag `OPS_EXECUTION_ENABLED` that, together with the existing human-controlled `KillSwitch`, gates new dispatch. The same switch can stop both intelligence and dispatch.
10. **Uncertain dispatch never becomes success.** Broker/publish uncertainty records an `uncertain` dispatch state and proposal `executing`; no automatic retry. A reconciliation helper may link an existing execution by idempotency key but must not enqueue again.
11. **No UI or customer endpoints.** Governance viewing is implemented as permission-checked server-side service functions; no templates or protected UI files will be touched.
12. **PostgreSQL concurrency will not be claimed from SQLite.** Tests will cover sequential duplicate/concurrent-shaped behavior and DB constraints; PostgreSQL-specific verification remains explicitly incomplete unless a PostgreSQL `DATABASE_URL` is available.

---

## 3. Planned code changes

### New files

- `ops_orchestrator/execution_policy.py`
  - Allowlist, schema validation, plan hashing, evidence validation, parameter builder.
- `ops_orchestrator/bridge.py`
  - `dispatch_approved_proposal`, `reconcile_execution_dispatch`, `refresh_execution_outcome`, and governance view helpers.
- `ops_orchestrator/test_execution_bridge.py`
  - Deterministic MockProvider/synthetic-data tests for all Phase 5 requirements.
- `ops_orchestrator/migrations/0002_phase5_execution_bridge.py`
  - Schema changes below.
- `docs/OPS_PHASE5_APPROVAL_AND_EXECUTION.md`

### Modified files

- `ops_common/enums.py`
  - Add `executing`, `completed`, `failed` to `ProposalStatus`; add dispatch status enum if needed.
- `ops_common/exceptions.py`
  - Add `ExecutionPolicyError`, `ExecutionDispatchError`, `ExecutionDispatchUncertain`.
- `ops_governance/kill_switch.py`
  - Add `assert_execution_enabled()` / `is_execution_enabled()` using `OPS_EXECUTION_ENABLED` plus the singleton kill switch.
- `ops_orchestrator/models.py`
  - Add `plan_version`, `plan_hash`, `approved_plan_hash` to `OperationalProposal`.
  - Add `plan_version`, `plan_hash`, `evidence_refs`, `policy_decision` to `ApprovalRecord`.
  - Add immutable `ExecutionIntent` and mutable `ExecutionDispatch` models.
- `ops_orchestrator/services.py`
  - Compute/store plan hash on creation and submission; seal approved hash and approval metadata in `record_decision()`; keep approval side-effect-free.
- `websity_project/settings.py`
  - Add `OPS_EXECUTION_ENABLED` only.
- Phase 2–4 docs
  - Add minimal Phase 5 links.

---

## 4. Lifecycle plan

```
draft ──submit──> submitted ──approve──> approved
                     │                     │
                   reject                  │ separate dispatch request
                     ▼                     ▼
                  rejected              executing
                                          ├── engine succeeded ──> completed
                                          └── engine failed ─────> failed

draft|submitted ──withdraw──> withdrawn
submitted ──expire──> expired
```

`executing`, `completed` and `failed` are new terminal/intermediate states. No existing equivalent state exists. A rejected, withdrawn or expired proposal can never dispatch.

---

## 5. Execution bridge flow

1. Resolve actor object; require authenticated human with `can_operate`.
2. Require explicit `tenant_id`; reject cross-tenant proposals.
3. Lock proposal row (`select_for_update`) and require `status=approved`.
4. Check expiration, plan type, risk/reversibility, required approvals, distinct approvers, self-approval and policy.
5. Recompute plan hash and compare with `approved_plan_hash`.
6. Revalidate evidence refs and tenant ownership.
7. Check `OPS_EXECUTION_ENABLED` and the human-controlled kill switch.
8. Create immutable `ExecutionIntent` with deterministic key and server-built `save_result` parameters.
9. Atomically move proposal `approved → executing` and create `ExecutionDispatch(planned)`.
10. Outside that transaction, call `enqueue_workflow_execution()` with the stable key, an internally managed workflow, and a server-approved `WorkflowVersion`.
11. Record `AutomationExecution` reference and dispatch status; link an `OutcomeRecord` through `ops_monitor.services.record_outcome`.
12. Append append-only audit events for intent, dispatch and outcome. Do not auto-retry uncertain outcomes.

---

## 6. Test plan

All tests use synthetic data and `MockProvider`; no real customer data and no live development database writes.

Coverage: authorized approval, unauthorized approval, AI self-approval, separation of duties, rejection reason, withdrawal, expiration, stale plan hash, invalid evidence, cross-tenant access/dispatch, invalid action, invalid parameters, kill switch, duplicate approval, duplicate dispatch, concurrent-shaped dispatch, crash before dispatch, uncertain dispatch, engine integration, success, failure, audit integrity, and no unauthorized side effects.

Commands after implementation:

```powershell
.\.venv\Scripts\python.exe manage.py check
.\.venv\Scripts\python.exe manage.py makemigrations --check --dry-run
.\.venv\Scripts\python.exe manage.py test ops_common ops_tools ops_governance ops_intelligence ops_orchestrator ops_monitor
.\.venv\Scripts\python.exe manage.py test automation.test_access automation.test_intake automation.test_customer_errors automation.test_phase2 automation.test_execution
```

---

## 7. Safety constraints during implementation

- Do not stage, commit, push, reset, stash or discard.
- Do not use `git add .`.
- Do not touch the protected White Header/Navbar files.
- Do not modify `automation` execution semantics or add an action handler.
- Do not introduce an agent loop, automatic business retry, or large frontend dashboard.
- Do not expose internal governance to customers.
- Preserve all pre-existing staged, unstaged and untracked work.
