# Phase 5 — Human-Governed Approval and Controlled Execution

**Status:** implemented; deterministic tests passing. PostgreSQL concurrency verification remains incomplete in this workspace.
**Date:** 2026-12-16
**Scope:** internal OnWebApp operations only. This phase extends the Phase 2 proposal lifecycle and the Phase 4 analyst output; it adds no customer-facing AI, operator UI, agent loop, execution engine, action handler, or workflow builder.

> The pre-code design and preflight record is in
> `docs/OPS_PHASE5_IMPLEMENTATION_PLAN.md`. The Phase 1 constraints are in
> `AUTONOMOUS_OPERATIONS_ARCHITECTURE_AUDIT.md`.

---

## 1. Governing contract

Phase 5 preserves the earlier rule that **approval never executes anything**. A separate, authenticated human request is required to dispatch one server-selected action.

The server — never the model, prompt, tool output, request body, or approver-supplied free text — determines:

- which proposal types are executable;
- the only allowlisted action;
- the tenant and execution context;
- the required human permissions and approval policy;
- every action parameter;
- whether the approved plan is still current.

AI principals are not Django users, cannot authenticate as humans, and have no approve, write, or execute scope. They can only produce advisory drafts under the existing read-only Phase 2–4 envelope.

Explicitly absent:

- no agent loop, planner loop, retry loop, or fallback chain;
- no browser, shell, filesystem, arbitrary HTTP, email, customer-facing, or external business action;
- no automatic business retry after an uncertain dispatch;
- no new `automation` action type or change to engine semantics;
- no protected UI/template/CSS changes and no customer endpoint;
- no use of real customer data or a live development database in verification.

---

## 2. Lifecycle

```text
draft ──submit──> submitted ──approve──> approved
                    │                     │
                  reject                  │ separate human dispatch request
                    ▼                     ▼
                 rejected              executing
                                         ├── canonical execution succeeded ──> completed
                                         └── canonical execution failed ─────> failed

draft|submitted ──withdraw──> withdrawn
submitted ──expire──────────> expired
```

`record_decision()` seals approval metadata and the approved plan hash, but does not enqueue, create a workflow, or execute anything. `dispatch_approved_proposal()` in `ops_orchestrator/bridge.py` is the only Phase 5 path that calls `automation.execution.engine.enqueue_workflow_execution()`.

Dispatch state is kept separate from proposal state:

```text
planned ──> dispatching ──> dispatched ──> succeeded
                              │
                              ├──> failed
                              └──> uncertain
```

`uncertain` is never reported as success and is never automatically replayed.

---

## 3. Allowlist and server-built parameters

Only one proposal type and one action are executable.

| Check | Enforcement |
| --- | --- |
| Proposal intent | `execution_failure_analysis` on both `proposal.intent` and `plan.analysis_type`. |
| Reversibility | `reversible=True`. |
| Risk | `low` or `medium`; high/critical remain advisory only. |
| Currentness | Not expired and plan hash unchanged since approval. |
| Requested action | `save_result` if supplied; may be absent, never another action. |
| Requested parameters | Must be absent or empty; the server builds them. |
| Evidence | Non-empty, bounded set of verified internal execution references. |

The server compiles exactly one `save_result` step into an internally managed, active `AutomationWorkflow` with one approved `WorkflowVersion`:

```json
{
  "steps": [{
    "type": "save_result",
    "name": "phase5_controlled_result",
    "config": {
      "data": {
        "phase5_proposal": "<server proposal id>",
        "analysis_category": "<closed FailureCategory value>",
        "evidence_count": "<verified reference count, max 240>",
        "summary": "<redacted, <=300 characters>"
      },
      "refs": {}
    }
  }]
}
```

`EXECUTION_PARAMETERS_SCHEMA` uses `additionalProperties: False`, strict types, and explicit bounds. The summary passes through the existing redaction helper before it is stored in the intent or action config. `save_result` writes only bounded result metadata; it performs no external side effect.

---

## 4. Plan sealing, approval revalidation, and tenant evidence

The canonical plan hash is SHA-256 over compact JSON containing:

- the proposal `plan`;
- `ProposalStep` rows ordered by `order`;
- `EvidenceReference` rows ordered by `id`.

Timestamps, primary keys, and mutable dispatch state are not part of the hash. Creation and submission compute `plan_hash`; a successful approval seals both `plan_hash` and `approved_plan_hash`, and each `ApprovalRecord` stores `plan_version`, `plan_hash`, `evidence_refs`, and `policy_decision`.

At dispatch, `verify_plan_current()` recomputes the hash and rechecks:

- required approval threshold from policy, never below the built-in floor;
- distinct approvers;
- no rejection record;
- each approval’s plan version/hash and recorded policy decision;
- each approver still has `can_approve()` and any required group;
- the requester is not an approver.

`verify_evidence()` checks every reference against stored `EvidenceReference` rows, enforces supported `execution:<id>` and `execution:<id>:<field>` forms, caps the set at 240, and confirms every referenced execution is an internal-context `automation.AutomationExecution` belonging to the proposal tenant. A cross-tenant proposal or evidence reference fails closed.

---

## 5. Human gates and fail-safe controls

Dispatch requires all of the following:

1. an authenticated, active Django human;
2. `automation.access.can_operate()` **and** `workload.permissions.is_global_manager()`;
3. an explicit `tenant_id` matching the proposal tenant;
4. proposal status `approved` with a current, verified plan;
5. `OPS_EXECUTION_ENABLED=True`;
6. the human-controlled singleton `KillSwitch` enabled.

`kill_switch.is_execution_enabled()` and `assert_execution_enabled()` fail closed if the setting is off or the switch row cannot be read. Only a human RPA manager can change the switch, and that change is audited. The same switch can halt Phase 4 intelligence and Phase 5 dispatch.

Approval does **not** require the execution flag. A proposal may be approved while execution is disabled; dispatch remains blocked until a human enables both gates.

---

## 6. Idempotency, transactions, and canonical engine use

Each proposal can have at most one `ExecutionIntent` (one-to-one). The intent is immutable at the model layer: `save()` on an existing row and `delete()` both raise `ExecutionIntentImmutable`. All changing state lives in `ExecutionDispatch`.

The stable engine key is:

```text
ops-proposal-{proposal_pk}-{approved_plan_hash[:24]}
```

It is unique at the database level. The tenant is enforced separately by proposal/intent checks; it is not trusted from a request.

Dispatch sequence:

1. Lock the proposal row with `select_for_update()` and reject any non-approved or already-intended proposal.
2. Revalidate plan currentness, approvals, evidence, tenant, permissions, and kill switch.
3. In one atomic transaction, create the internal workflow, approved version, immutable intent, dispatch row, and audit events, and move the proposal to `executing`.
4. Outside that transaction, call the canonical `enqueue_workflow_execution()` with the stable key, internal context, explicit tenant client, approved version, and the requesting human as operator.
5. Link the resulting canonical `AutomationExecution`, append a dispatch event, then observe/finalize the outcome in another atomic section.

The engine retains responsibility for workflow status, trigger validation, approved-version selection, scope/operator checks, payload normalization, unique execution keys, and insert-race handling. Phase 5 does not duplicate that logic.

Duplicate dispatch calls do not create a second intent or enqueue again. A `KeyboardInterrupt`-shaped crash before the enqueue leaves the intent in `dispatching`; a repeat call reuses the same intent and key rather than enqueuing a second time.

---

## 7. Outcomes and explicit recovery

`refresh_execution_outcome()` and `reconcile_execution_dispatch()` read `automation.AutomationExecution` as the only execution truth.

| Engine result | Proposal | Dispatch | Outcome record |
| --- | --- | --- | --- |
| `succeeded` | `completed` | `succeeded` | `succeeded` |
| `failed`, `timed_out`, `cancelled` | `failed` | `failed` | `failed` |
| `queued`, `running`, or other non-terminal | `executing` | `dispatched` | none yet |
| Publish exception, execution row exists | `executing` | `uncertain` | none |
| Publish exception, no execution row | `failed` | `failed` | none |
| Kill switch off after intent creation | `failed` | `failed` | none |

For an `uncertain` dispatch, reconciliation may link an existing **terminal** execution by stable key, but it never replays the business dispatch. A still-running or missing execution remains uncertain and is handled out of band through the existing automation recovery path. A non-uncertain stuck dispatch may be explicitly re-enqueued with the same key after plan and evidence are revalidated; this increments `attempt_count` and audits the recovery. No automatic retry loop exists.

Successful and failed terminal executions are mirrored through `ops_monitor.services.observe_execution()` and `record_outcome()` into `ExecutionObservation` and `OutcomeRecord`.

---

## 8. Governance views and audit

Governance “viewing” is implemented as server-side service functions, not UI or customer endpoints:

- `pending_proposals_for()`
- `proposal_detail_for()`
- `execution_results_for()`
- `audit_history_for()`

Each requires an authenticated human with RPA access and applies tenant filtering when a tenant id is supplied. Raw plan content and provider prompts are not returned.

Every Phase 5 state change uses the existing append-only `ops_governance.audit.record_event()` service. Relevant event types include:

- `execution.intent_created`
- `execution.dispatch_started`
- `execution.dispatch_linked`
- `execution.outcome_recorded`
- `execution.dispatch_uncertain`
- `execution.dispatch_failed`
- `execution.dispatch_recovery`

`AuditEvent` rows are hash-chained, redacted before persistence, size-capped, and reject updates and deletes. `verify_chain()` passes in the Phase 5 test suite.

---

## 9. Configuration, migration, and deployment

New setting:

```python
OPS_EXECUTION_ENABLED = os.environ.get(
    'OPS_EXECUTION_ENABLED', 'False'
).lower() in {'1', 'true', 'yes', 'on'}
```

Default is `False`. Production already requires Celery and `AUTOMATION_EXECUTION_MODE='celery'`; `save_result` is classified by the existing engine as a browser-family action and requires Celery-mode dispatch. Inline execution remains a local-development/testing fallback only.

Deployment steps for an authorized operator:

1. Apply `ops_orchestrator/migrations/0002_phase5_execution_bridge.py` with `manage.py migrate`.
2. Keep `OPS_EXECUTION_ENABLED` false until human review of the deployment is complete.
3. Enable the existing human-controlled `KillSwitch` only when ready.
4. Keep the existing approved-version requirement for internally managed workflows.
5. Do not expose these service functions to customers or add UI endpoints without a separate security review.

No `automation` migration was added. The live development database was not migrated during this phase; verification used disposable Django test databases only.

---

## 10. Verification

All commands were run from the repository root with `.venv\Scripts\python.exe`.

| Command | Result |
| --- | --- |
| `manage.py check` | `System check identified no issues (0 silenced).` |
| `manage.py makemigrations --check --dry-run` | `No changes detected` |
| `manage.py test ops_orchestrator.test_execution_bridge -v 1` | `Found 23 test(s)`; `OK` in `46.958s` |
| `manage.py test ops_common ops_tools ops_governance ops_intelligence ops_orchestrator ops_monitor -v 1` | `Found 109 test(s)`; `OK` in `76.499s` |
| `manage.py test automation.test_access automation.test_intake automation.test_customer_errors automation.test_phase2 automation.test_execution -v 1` | `Found 59 test(s)`; `OK` in `43.205s` |
| `manage.py test automation.test_security automation.test_container_security automation.test_action_safety -v 1` | `Found 61 test(s)`; `OK` in `20.570s` |
| `manage.py test automation.test_postgres_integration -v 2` | `Found 7 test(s)`; `OK (skipped=7)` in `0.000s` |

Test runs emit non-failing `onwebapp.W001` email-configuration warnings and WeasyPrint native-library warnings. Standalone `manage.py check` was clean.

### Phase 5 security cases

All 23 cases in `ops_orchestrator/test_execution_bridge.py` use synthetic, disposable records and the offline `MockProvider`:

| # | Case |
| --- | --- |
| 01 | Authorized human approval is recorded without dispatch. |
| 02 | Unauthorized user approval is rejected. |
| 03 | AI principal cannot approve or execute and has no write/execute scope. |
| 04 | Separation of duties blocks requester self-approval. |
| 05 | Rejection requires a reason and blocks execution. |
| 06 | Withdrawn proposal cannot execute. |
| 07 | Expired proposal cannot execute. |
| 08 | Stale plan version cannot execute. |
| 09 | Invalid/cross-tenant evidence references are rejected server-side. |
| 10 | Cross-tenant viewing and dispatch are rejected. |
| 11 | Invalid action type is rejected. |
| 12 | Invalid execution parameters are rejected by the strict schema. |
| 13 | Kill switch and deployment flag block new dispatch. |
| 14 | Duplicate approval requests are safe. |
| 15 | Duplicate dispatch requests are safe. |
| 16 | Concurrent-shaped dispatch cannot execute twice. |
| 17 | Crash between approval and dispatch does not duplicate. |
| 18 | Uncertain dispatch outcome is never success and is not replayed. |
| 19 | Engine integration uses the approved version and stable key. |
| 20 | Successful execution records a canonical outcome. |
| 21 | Execution failure is not silently success. |
| 22 | Audit events are append-only and hash-chained. |
| 23 | No unauthorized side effects and no secret in audit or parameters. |

Because `save_result` requires Celery-mode dispatch in the existing engine, tests set `AUTOMATION_EXECUTION_MODE='celery'` and patch only the Celery publish call to run `run_execution()` inline. The canonical enqueue path, approved version, payload, key, and execution ledger remain unmodified. No broker, real LLM, real customer record, or live database is used.

### PostgreSQL status

- `DATABASE_URL` is not set.
- `settings.DATABASES['default']['ENGINE']` is `django.db.backends.sqlite3`.
- `automation.test_postgres_integration` skipped all 7 tests with `PostgreSQL test database is not configured`.

Therefore Phase 5 PostgreSQL concurrency verification is **not complete**. SQLite tests cover duplicate calls, concurrent-shaped sequencing, and database constraints, but they do not prove PostgreSQL row-lock or unique-race behavior. Run the integration suite against a disposable PostgreSQL staging database before production enablement.

---

## 11. Files changed

New Phase 5 files:

- `docs/OPS_PHASE5_APPROVAL_AND_EXECUTION.md`
- `ops_orchestrator/execution_policy.py`
- `ops_orchestrator/bridge.py`
- `ops_orchestrator/test_execution_bridge.py`
- `ops_orchestrator/migrations/0002_phase5_execution_bridge.py`

Modified Phase 5 files:

- `ops_common/enums.py` — proposal and dispatch statuses.
- `ops_common/exceptions.py` — execution policy, intent immutability, dispatch, and uncertainty exceptions.
- `ops_governance/kill_switch.py` — `is_execution_enabled()` / `assert_execution_enabled()` and status field.
- `ops_orchestrator/models.py` — plan hash/version, approval snapshot fields, `ExecutionIntent`, `ExecutionDispatch`.
- `ops_orchestrator/services.py` — plan hashing and side-effect-free approval sealing.
- `websity_project/settings.py` — added `OPS_EXECUTION_ENABLED` only; pre-existing changes preserved.
- `docs/OPS_PHASE2_GOVERNED_INTELLIGENCE.md`, `docs/OPS_PHASE3_OLLAMA_LOCAL_INTEGRATION.md`, `docs/OPS_PHASE4_OPERATIONS_ANALYST.md` — minimal Phase 5 links only.

No protected UI file was modified:

- `templates/base.html`
- `templates/home/index.html`
- `templates/_nav_auth_menus.html`
- `templates/automation/workflow-vs-workload-automation.html`
- `static/css/styles.css`

---

## 12. Remaining limitations

- PostgreSQL concurrency is unverified in this workspace.
- There is no operator UI or customer endpoint; dispatch is a server-side service call.
- Only `save_result` is executable. No external business action was added.
- Audit anchoring/retention remains the existing Phase 2 hash-chain design; no external anchor was added.
- The live development database has not been migrated; only disposable test databases were used.
- Ollama remains development-only at `http://localhost:11434` with `llama3.2:latest`; no external fallback exists.
- Phase 4 limitations on model quality, production vendor/data-residency choices, and bounded evidence still apply.
- WeasyPrint and email warnings in this environment are non-failing and unrelated to Phase 5.

No Git index operation was performed: nothing was staged, unstaged by force, discarded, reset, stashed, committed, or pushed. `git add .` was not used.
