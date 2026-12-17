# Phase 5.1 — PostgreSQL Staging Runbook

**Status:** pending execution. PostgreSQL was not available in the authoring workspace, so all PostgreSQL-gated tests were skipped locally.
**Purpose:** verify Phase 5 / 5.1 concurrency on a disposable PostgreSQL database before enabling controlled execution.
**Safety:** never point `DATABASE_URL` at a live development, staging-with-data, or production database. No Git index operation is part of this runbook.

---

## 0. What this runbook proves

It runs two PostgreSQL-only suites against a disposable database:

| Suite | Tests | What it covers |
| --- | --- | --- |
| `ops_orchestrator.test_postgres_concurrency` | 10 | concurrent submit, duplicate approval, threshold approvals, withdraw-vs-approve, expire-vs-approve, dispatch idempotency/tenant/kill switch, engine enqueue, worker claim/terminal ownership, action idempotency, audit hash chain |
| `automation.test_postgres_integration` | 7 | migrations, unique action identity, concurrent claim, superseded worker, tenant query boundary, JSON/timestamp round trip, recovery |

These tests use `TransactionTestCase`, real independent Django connections, `threading.Barrier`, and `connections.close_all()` in every worker thread. SQLite skips both suites; SQLite results are not evidence of PostgreSQL row-lock or unique-race behavior.

---

## 1. Create a disposable PostgreSQL 16 database

PowerShell, from the repository root:

```powershell
docker run --name onwebapp-phase5-pg `
  -e POSTGRES_DB=phase5_test `
  -e POSTGRES_USER=phase5 `
  -e POSTGRES_PASSWORD=phase5 `
  -p 127.0.0.1:55432:5432 `
  -d postgres:16
```

Wait for readiness:

```powershell
docker exec onwebapp-phase5-pg pg_isready -U phase5 -d phase5_test
```

Expected:

```text
/var/run/postgresql:55432 - accepting connections
```

The `phase5` role is the database owner and has `CREATEDB`, so Django can create and drop `test_phase5_test`. Do not reuse this container for application data.

---

## 2. Export a disposable test connection

```powershell
$env:DATABASE_URL = 'postgresql://phase5:phase5@127.0.0.1:55432/phase5_test'
$env:DJANGO_ENV = ''
$env:DEBUG = 'True'
$env:USE_CELERY = 'False'
$env:OPS_EXECUTION_ENABLED = 'False'
$env:OPS_INTELLIGENCE_ENABLED = 'False'
```

Confirm the gate will run:

```powershell
.venv\Scripts\python.exe -c "import os, django; os.environ.setdefault('DJANGO_SETTINGS_MODULE','websity_project.settings'); django.setup(); from django.conf import settings; engine=settings.DATABASES['default']['ENGINE']; print(engine); print('IS_POSTGRES=' + str('postgresql' in engine))"
```

Expected:

```text
django.db.backends.postgresql
IS_POSTGRES=True
```

If `IS_POSTGRES=False`, stop. Do not treat skipped tests as passing.

> The concurrency tests override `OPS_EXECUTION_ENABLED=True` and the human kill switch inside their own fixtures. Leave the deployment flag off outside the test process.

---

## 3. Apply migrations only to the disposable database

```powershell
.venv\Scripts\python.exe manage.py showmigrations --plan
.venv\Scripts\python.exe manage.py migrate --plan
.venv\Scripts\python.exe manage.py migrate
.venv\Scripts\python.exe manage.py makemigrations --check --dry-run
```

Expected:

- `migrate` finishes without partial-apply errors.
- `makemigrations --check --dry-run` prints `No changes detected`.
- No migration is applied to any SQLite development database or production database.

---

## 4. Run static checks

```powershell
.venv\Scripts\python.exe manage.py check
```

Expected:

```text
System check identified no issues (0 silenced).
```

Non-failing warnings may appear in test runs:

- `onwebapp.W001` — email is not configured for production use.
- WeasyPrint native-library warnings on Windows.

Neither warning validates or invalidates Phase 5.1 concurrency. Record them but do not suppress them by changing unrelated settings.

---

## 5. Run the PostgreSQL-gated suites

```powershell
.venv\Scripts\python.exe manage.py test ops_orchestrator.test_postgres_concurrency -v 2
.venv\Scripts\python.exe manage.py test automation.test_postgres_integration -v 2
```

Pass criteria:

```text
Found 10 test(s).
Ran 10 tests in ...s
OK

Found 7 test(s).
Ran 7 tests in ...s
OK
```

`OK (skipped=10)` or `OK (skipped=7)` is a **failure of this verification step**, not a pass. It means `DATABASE_URL` was not seen as PostgreSQL.

If a concurrency test fails, capture the full traceback. Do not rerun against the live database, do not add retries, and do not weaken an assertion to make the race pass.

---

## 6. Run the deterministic regression suites

These are not substitutes for PostgreSQL, but they must remain green:

```powershell
.venv\Scripts\python.exe manage.py test ops_orchestrator.tests -v 1
.venv\Scripts\python.exe manage.py test ops_orchestrator.test_execution_bridge -v 1
.venv\Scripts\python.exe manage.py test ops_common ops_tools ops_governance ops_intelligence ops_orchestrator ops_monitor -v 1
.venv\Scripts\python.exe manage.py test automation.test_access automation.test_intake automation.test_customer_errors automation.test_phase2 automation.test_execution -v 1
.venv\Scripts\python.exe manage.py test automation.test_security automation.test_container_security automation.test_action_safety -v 1
```

Expected locally, with the PostgreSQL suites skipped:

| Command | Result |
| --- | --- |
| `ops_orchestrator.tests` | `Found 13 test(s)`; `OK` |
| `ops_orchestrator.test_execution_bridge` | `Found 23 test(s)`; `OK` |
| full `ops_*` | `Found 120 test(s)`; `OK (skipped=10)` |
| automation regression | `Found 59 test(s)`; `OK` |
| automation security | `Found 61 test(s)`; `OK` |

On a correctly configured PostgreSQL run, the full `ops_*` count is still 120 but the skip count must be `0`.

---

## 7. Optional production-like topology review

The concurrency suites do not exercise Celery, Redis, Playwright, or Beat. Before enablement, separately confirm the deployed topology in `docker-compose.automation.prod.yml`:

- `DJANGO_ENV=production`, `DEBUG=False`, PostgreSQL 16, private Redis.
- `USE_CELERY=True` and `AUTOMATION_EXECUTION_MODE=celery`.
- standard worker plus a dedicated `browser-worker` on `AUTOMATION_BROWSER_QUEUE`.
- exactly one `beat` running `automation.recover_stale_executions` every 300 seconds.
- `OPS_EXECUTION_ENABLED=False` until the human kill switch is deliberately enabled.

This is a configuration review, not a claim that live workers were exercised by this runbook.

---

## 8. Cleanup

```powershell
docker rm -f onwebapp-phase5-pg
Remove-Item Env:DATABASE_URL
Remove-Item Env:DJANGO_ENV -ErrorAction SilentlyContinue
Remove-Item Env:DEBUG -ErrorAction SilentlyContinue
Remove-Item Env:USE_CELERY -ErrorAction SilentlyContinue
Remove-Item Env:OPS_EXECUTION_ENABLED -ErrorAction SilentlyContinue
Remove-Item Env:OPS_INTELLIGENCE_ENABLED -ErrorAction SilentlyContinue
```

Verify no test database remains:

```powershell
docker ps -a --filter name=onwebapp-phase5-pg
```

Expected: no rows.

---

## 9. Safety precautions

- Use the disposable `phase5_test` database only.
- No production data, customer records, real LLM calls, external side effects, or browser actions are required.
- Do not run `git add`, commit, push, reset, stash, or discard while performing verification.
- Do not modify protected files: `templates/base.html`, `templates/home/index.html`, `templates/_nav_auth_menus.html`, `templates/automation/workflow-vs-workload-automation.html`, `static/css/styles.css`.
- Preserve pre-existing staged changes in `websity_project/settings.py`.
- Do not enable `OPS_EXECUTION_ENABLED` in a real deployment until every gate in `docs/OPS_PHASE5_1_RELIABILITY_AUDIT.md` is satisfied.
