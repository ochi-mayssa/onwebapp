# Phase 5.1 — Reliability and Production-Readiness Audit

**Date:** 2026-12-16
**Decision:** **BLOCKED — do not enable Phase 5 controlled execution yet.**
**Blocking reason:** PostgreSQL concurrency could not be verified in the authoring workspace. All 17 PostgreSQL-gated tests (10 new Phase 5/5.1 + 7 existing automation) were skipped because `DATABASE_URL` was unset and the local backend was SQLite.

This report audits the current Phase 5 implementation without expanding scope. No new agent, business action, write tool, retry loop, UI, workflow rewrite, customer endpoint, or unrelated module change was introduced.

---

## 1. Scope and governing constraints

Audited surfaces:

- `ops_orchestrator`: proposals, approvals, expiration, execution intents, dispatches, bridge, strict execution policy.
- `automation.execution`: `save_result`, enqueue, claim/ownership, terminal writes, action state, recovery, Celery entry points.
- `ops_governance`: kill switch, policies, append-only hash-chained audit.
- Production topology in `docker-compose.automation.prod.yml`.

Preserved constraints:

- Phases 1–4 remain intact.
- `save_result` was not changed.
- No phase-5.1 migration was added; `makemigrations --check --dry-run` reports `No changes detected`.
- Local configuration stayed `DEBUG=True`, SQLite, `USE_CELERY=False`, `OPS_EXECUTION_ENABLED=False`, `OPS_INTELLIGENCE_ENABLED=False`.
- No live development or production database was migrated.
- No Git index operation was performed.

---

## 2. Method and classification

Classification used below:

- **Verified** — supported by code inspection plus deterministic tests that ran locally.
- **Partially verified** — deterministic/static evidence exists, but a PostgreSQL, Celery, or live-topology check remains outstanding.
- **Not verified** — no adequate evidence was collected.
- **Blocked** — cannot be claimed until a named gate passes.

SQLite was used only for deterministic logic tests. It is never treated as proof of `select_for_update()`, PostgreSQL unique-race, or multi-connection behavior.

---

## 3. Minimal reliability fix applied

During the audit, `docs/OPS_PHASE5_IMPLEMENTATION_PLAN.md` claimed `expire_proposal()` used `@transaction.atomic` and `select_for_update()`, but the implementation read and wrote a caller-supplied snapshot. A concurrent approval could therefore be overwritten with `expired`.

Changed:

- `ops_orchestrator/services.py`: `expire_proposal()` now runs in `transaction.atomic()`, re-reads the proposal with `select_for_update()`, and applies both status and expiry checks to the locked row.
- `ops_orchestrator/tests.py`: added `test_expire_does_not_overwrite_approval_from_a_stale_snapshot`.

This is the only production-code change in Phase 5.1. No other lifecycle service was modified.

---

## 4. `save_result` audit — **Verified**

`execute_save_result_action()` in `automation/execution/actions.py`:

- accepts only `data` and `refs`;
- rejects sensitive keys recursively via `is_sensitive_key()`;
- enforces `DEFAULT_MAX_RESULT_BYTES = 64 * 1024`;
- performs an in-memory `result_patch` merge only;
- has no browser, filesystem, shell, path, external HTTP, or business-side-effect path.

Phase 5 narrows this further through `EXECUTION_PARAMETERS_SCHEMA`:

- `data` may contain only `phase5_proposal`, `analysis_category`, `evidence_count`, and `summary`;
- `refs` must be an empty object;
- `additionalProperties` is false at every level;
- parameters are rebuilt server-side from redacted, verified proposal metadata;
- the model-selected action, URL, workflow, and parameters are never accepted.

**Conclusion:** the Phase 5 invocation of `save_result` is a bounded result-recording action, not a general write tool. It needs no code change.

---

## 5. Crash and recovery windows — **Partially verified**

Evidence:

- `enqueue_workflow_execution()` commits the queued row before dispatch. A publish failure marks `dispatch_failed=True` so recovery can requeue it.
- `execute_workflow_task` uses `acks_late`, `reject_on_worker_lost`, `max_retries=0`; retries are bounded inside the engine.
- `_claim_execution()` uses one conditional `UPDATE ... WHERE`, so duplicate deliveries cannot both own a row.
- `_finish()` refuses terminal writes from a superseded worker token.
- `ActionExecution` rows preserve stable idempotency keys, action state, and ownership.
- `requeue_stale_executions` handles stale `running`, failed dispatch, and lost queued tasks; it clears worker tokens so a superseded worker cannot resume.
- `outcome_unknown`, `needs_review`, and ambiguous external results are never automatically replayed.

Outstanding:

- No live PostgreSQL/Celery crash injection was performed.
- Broker publish uncertainty was verified statically and deterministically, not against a real Redis outage.

**Conclusion:** recovery design is coherent and conservative; live crash-window verification remains outstanding.

---

## 6. Kill switch boundaries — **Verified**

Facts, stated precisely:

- `assert_execution_enabled()` requires both `OPS_EXECUTION_ENABLED=True` and a human-enabled `KillSwitch`.
- The gate is enforced in `dispatch_approved_proposal()` and `reconcile_execution_dispatch()` before dispatch/reconciliation.
- Approval deliberately does **not** require the execution flag; approval records a decision only.
- The switch does **not** cancel already-running browser or workflow operations.
- There is no worker-side `OPS_EXECUTION_ENABLED` check; workers consume the existing automation queue. The switch gates Phase 5 dispatch, not Celery workers directly.
- Any error reading the switch fails closed.

**Conclusion:** the boundary is fail-safe and must not be overclaimed. Keep the flag false in deployed environments until signoff.

---

## 7. Idempotency — **Partially verified**

Verified mechanisms:

- `ExecutionIntent.proposal` is one-to-one; one proposal has at most one intent.
- `ExecutionIntent.execution_key` is unique and derived from proposal id plus approved plan hash.
- `ExecutionDispatch.intent` is one-to-one.
- `ApprovalRecord` has a unique `(proposal, approver_user_id_snapshot)` constraint.
- `ActionExecution` has stable idempotency keys and unique action identity.
- `enqueue_workflow_execution()` returns the winner on a concurrent unique-key conflict without double-counting usage.
- Uncertain dispatch is recorded as `UNCERTAIN`; the bridge never auto-replays it.

Outstanding:

- PostgreSQL unique-race and row-lock behavior is covered by the new gated suite but was skipped locally.
- `ExecutionIntent` immutability is model-level only; a raw `QuerySet.update()` could bypass it. No current code path does so.

**Conclusion:** idempotency is structurally sound; PostgreSQL proof is blocked.

---

## 8. Tenant isolation — **Partially verified**

Verified:

- `dispatch_approved_proposal()` requires an explicit `tenant_id` matching `proposal.tenant_id`.
- `_check_tenant()` rejects invalid or cross-tenant context before any intent is created.
- `_load_compiled_workflow()` requires the workflow to belong to the intent tenant and be internally managed and active.
- `verify_evidence()` requires every execution reference to belong to the same tenant and to be internal/canonical.
- `automation.operations.internal_execution_queryset()` keeps customer-context executions out of internal observation.
- Governance views filter by tenant where a tenant context is supplied.

Outstanding:

- Concurrent cross-tenant dispatch rejection is covered by the new PostgreSQL suite but was skipped locally.
- `proposal_detail_for()` performs a plain `get()`; it is a server-side governance helper with `has_rpa_access` and explicit tenant comparison, not a customer endpoint.

**Conclusion:** no tenant bypass was found; PostgreSQL concurrency evidence is blocked.

---

## 9. Authorization — **Partially verified**

Verified:

- Proposals require an authenticated, active human requester.
- Only humans with `can_approve()` may decide; AI service principals cannot approve.
- A requester cannot approve or reject their own proposal.
- Dispatch requires `can_operate()` and global-manager status, matching the engine's internal-context staff requirement.
- Approval policies apply a conservative floor and distinct-approver checks.
- Governance views require `has_rpa_access()`.

Outstanding:

- Concurrent authorization checks are covered by the PostgreSQL suite but were skipped locally.

**Conclusion:** authorization boundaries are explicit and fail closed; concurrency proof is blocked.

---

## 10. Audit integrity — **Partially verified**

Verified:

- `record_event()` redacts payloads before persistence and caps them at 16 KiB.
- `AuditEvent.save()` assigns a unique sequence under a chain-state lock and computes `payload_hash`, `previous_hash`, and `event_hash`.
- Update, delete, and bulk mutation paths are blocked at the queryset/model layer.
- `verify_chain()` recomputes the entire chain without mutating data.

Limitations:

- Immutability is application-level and hash-chain-based. There is no external anchor and no database-level append-only enforcement.
- A privileged actor with direct database access could still alter rows; that risk is outside this application boundary.
- Concurrent audit appends are covered by the new PostgreSQL suite but were skipped locally.

**Conclusion:** suitable for internal governance evidence, not tamper-proof against database administrators.

---

## 11. PostgreSQL concurrency verification — **Blocked**

New file: `ops_orchestrator/test_postgres_concurrency.py`.

It is gated by:

```python
@skipUnless(IS_POSTGRES, 'PostgreSQL test database is not configured')
```

All ten scenarios use real threads, a `threading.Barrier`, `queue.Queue` result capture, and `connections.close_all()` in each worker:

| # | Scenario | Local result |
| --- | --- | --- |
| 1 | Concurrent submit has one winner | skipped |
| 2 | Same approver records one decision | skipped |
| 3 | Distinct approvals reach threshold once | skipped |
| 4 | Withdraw versus approve has one terminal transition | skipped |
| 5 | Expiration does not overwrite approval from stale snapshot | skipped |
| 6 | Dispatch is single, tenant-scoped, authorized, and kill-switch gated | skipped |
| 7 | Concurrent enqueue with one key returns one execution | skipped |
| 8 | Concurrent claims and stale finish keep one owner | skipped |
| 9 | Action-state creation and begin are idempotent | skipped |
| 10 | Concurrent audit appends preserve sequence and hash chain | skipped |

Local command result:

```text
Found 10 test(s).
OK (skipped=10)
```

Existing `automation.test_postgres_integration` result:

```text
Found 7 test(s).
OK (skipped=7)
```

**Conclusion:** no PostgreSQL concurrency claim is made. Run `docs/OPS_PHASE5_1_POSTGRES_STAGING_RUNBOOK.md` and require `OK` with `skipped=0` for both suites.

---

## 12. Configuration and production topology — **Partially verified**

Verified statically:

- `websity_project/settings.py` rejects SQLite when `DJANGO_ENV` is production/prod/staging.
- Production requires `SECRET_KEY`, explicit `ALLOWED_HOSTS`, HTTPS `SITE_URL`, `AUTOMATION_CREDENTIAL_ENCRYPTION_KEY`, `USE_CELERY=True`, `AUTOMATION_EXECUTION_MODE='celery'`, and `CELERY_BROKER_URL`.
- `docker-compose.automation.prod.yml` uses PostgreSQL 16 and Redis on a private network.
- A standard Celery worker and a dedicated `browser-worker` use separate queues; browser concurrency is 1.
- One `beat` runs `automation.recover_stale_executions` every 300 seconds.
- Control services do not receive unnecessary payment/email secrets.

Outstanding:

- No live compose startup, queue isolation test, Playwright execution, or Beat observation was performed in this phase.

**Conclusion:** configuration is consistent with the documented architecture; live deployment validation remains outstanding.

---

## 13. Verification evidence

All commands used `.venv\Scripts\python.exe` from the repository root.

| Command | Result |
| --- | --- |
| `manage.py check` | `System check identified no issues (0 silenced).` |
| `manage.py makemigrations --check --dry-run` | `No changes detected` |
| `manage.py test ops_orchestrator.tests -v 1` | `Found 13 test(s)`; `OK` in `20.593s` |
| `manage.py test ops_orchestrator.test_postgres_concurrency -v 2` | `Found 10 test(s)`; `OK (skipped=10)` in `0.000s` |
| `manage.py test ops_common ops_tools ops_governance ops_intelligence ops_orchestrator ops_monitor -v 1` | `Found 120 test(s)`; `OK (skipped=10)` in `153.436s` |
| `manage.py test ops_orchestrator.test_execution_bridge -v 1` | `Found 23 test(s)`; `OK` in `93.050s` |
| `manage.py test automation.test_access automation.test_intake automation.test_customer_errors automation.test_phase2 automation.test_execution -v 1` | `Found 59 test(s)`; `OK` in `78.639s` |
| `manage.py test automation.test_security automation.test_container_security automation.test_action_safety -v 1` | `Found 61 test(s)`; `OK` in `37.061s` |
| `manage.py test automation.test_postgres_integration -v 2` | `Found 7 test(s)`; `OK (skipped=7)` in `0.000s` |

Non-failing output observed:

- `onwebapp.W001` email configuration warning during test runs.
- WeasyPrint native-library warnings on Windows.

Standalone `manage.py check` was clean.

---

## 14. Enablement decision and sign-off gates — **Blocked**

Phase 5 controlled execution must remain disabled in real deployments until all gates pass:

1. Run the staging runbook against a disposable PostgreSQL 16 database.
2. `ops_orchestrator.test_postgres_concurrency`: `Found 10 test(s)`, `OK`, `skipped=0`.
3. `automation.test_postgres_integration`: `Found 7 test(s)`, `OK`, `skipped=0`.
4. `makemigrations --check --dry-run`: `No changes detected`.
5. Confirm production compose topology, queue isolation, single Beat, and worker separation by direct inspection.
6. Accept the recorded limitations: uncertain dispatch is never auto-replayed; the kill switch does not cancel running work; audit integrity is application-level only.
7. Obtain explicit human authorization before setting `OPS_EXECUTION_ENABLED=True` and enabling the `KillSwitch`.

No Git index operation was performed during this audit. Protected template/CSS files were not modified by this work. Pre-existing staged changes in `websity_project/settings.py` were preserved.
