"""Non-mutating health check for Automation/Celery/browser infrastructure.

This command never starts a worker, launches Chromium, writes files, or changes
execution data. It reports configuration and connectivity using four explicit
states: ``healthy``, ``degraded``, ``unavailable`` and ``not verifiable``.

Exit code is 1 when a required check is unhealthy. ``--strict`` also fails on
degraded/unavailable/not-verifiable optional checks. No secret value, URL,
credential, token or customer data is included in the report.
"""

from __future__ import annotations

import importlib.util
import json
import os
import socket
import stat
from urllib.parse import urlsplit

from django.conf import settings
from django.core.management.base import BaseCommand
from django.db import connection
from django.db.migrations.executor import MigrationExecutor
from django.utils import timezone

from automation.execution.action_state import REVIEW_STATES
from automation.models import ActionExecution, AutomationExecution
from automation.operations import (
    dispatch_failed_queryset,
    internal_execution_queryset,
    stuck_execution_queryset,
)

HEALTHY = 'healthy'
DEGRADED = 'degraded'
UNAVAILABLE = 'unavailable'
NOT_VERIFIABLE = 'not verifiable'
UNHEALTHY = {DEGRADED, UNAVAILABLE}

REQUIRED_ENVIRONMENT = (
    'SECRET_KEY',
    'DEBUG',
    'ALLOWED_HOSTS',
    'DATABASE_URL',
    'USE_CELERY',
    'CELERY_BROKER_URL',
    'AUTOMATION_CREDENTIAL_ENCRYPTION_KEY',
)

AUTOMATION_TASK_NAME = 'automation.execute_workflow'

# The browser container runs as this fixed identity and owns the shared
# artifact root. Checks must validate its effective permissions, not root's.
BROWSER_WORKER_UID = 10001
BROWSER_WORKER_GID = 10001


def _writable_directory_for_browser_worker(path: str) -> bool:
    """Return True when UID/GID 10001 can traverse and write to ``path``.

    World-writable directories are deliberately not accepted: the deployment
    uses a single fixed owner/group for the private artifact volume.
    """
    try:
        info = os.stat(path)
    except OSError:
        return False
    if not stat.S_ISDIR(info.st_mode):
        return False
    mode = info.st_mode
    if info.st_uid == BROWSER_WORKER_UID:
        return bool(mode & stat.S_IWUSR) and bool(mode & stat.S_IXUSR)
    if info.st_gid == BROWSER_WORKER_GID:
        return bool(mode & stat.S_IWGRP) and bool(mode & stat.S_IXGRP)
    return False


class Command(BaseCommand):
    help = 'Report non-mutating automation worker, queue and storage readiness.'

    def add_arguments(self, parser):
        parser.add_argument(
            '--check-broker',
            action='store_true',
            help='Check the broker and, when reachable, probe Celery workers.',
        )
        parser.add_argument(
            '--json',
            action='store_true',
            help='Emit a single JSON object instead of human-readable lines.',
        )
        parser.add_argument(
            '--strict',
            action='store_true',
            help='Exit non-zero if optional checks are not healthy.',
        )

    def handle(self, *args, **options):
        report = self._build_report(options['check_broker'])
        if options['json']:
            self.stdout.write(json.dumps(report, indent=2, sort_keys=True))
        else:
            for name, detail in report['checks'].items():
                status = detail['status']
                if status == HEALTHY:
                    style = self.style.SUCCESS
                elif status == DEGRADED:
                    style = self.style.WARNING
                elif status == NOT_VERIFIABLE:
                    style = self.style.WARNING
                else:
                    style = self.style.ERROR
                self.stdout.write(f'{style(f"[{status}]")} {name}: {detail["detail"]}')

        required_failed = any(
            detail['status'] in UNHEALTHY
            for name, detail in report['checks'].items()
            if name in report['required_checks']
        )
        optional_failed = any(
            detail['status'] != HEALTHY
            for name, detail in report['checks'].items()
            if name not in report['required_checks']
        )
        if required_failed or (options['strict'] and optional_failed):
            raise SystemExit(1)

    # -- report assembly ----------------------------------------------------

    def _build_report(self, check_broker: bool) -> dict:
        checks: dict[str, dict[str, str]] = {}
        required = {'database', 'migrations', 'artifact_storage', 'credential_key'}

        checks['database'] = self._database_check()
        checks['migrations'] = self._migration_check()
        checks['configuration'] = self._configuration_check()
        checks['environment'] = self._environment_check()
        checks['security_configuration'] = self._security_check()

        executions = internal_execution_queryset()
        checks['stuck_executions'] = self._queried_count_check(
            lambda: stuck_execution_queryset(executions).count(), 'execution(s) need recovery'
        )
        checks['dispatch_failures'] = self._queried_count_check(
            lambda: dispatch_failed_queryset(executions).count(), 'undelivered execution(s)'
        )
        checks['needs_review_actions'] = self._needs_review_check(executions)

        checks['artifact_storage'] = self._artifact_check()
        checks['credential_key'] = self._credential_key_check()
        checks['browser_worker'] = self._process_browser_worker_check()

        if check_broker:
            broker = self._broker_check()
            checks['broker'] = broker
            checks['redis'] = self._redis_check()
            inspection = self._inspect_celery() if broker['status'] == HEALTHY else {
                'verifiable': False,
                'reason': 'broker is not healthy',
            }
            checks['workers'] = self._worker_check(inspection)
            checks['browser_worker_readiness'] = self._browser_readiness_check(inspection)
        else:
            skipped = {'status': NOT_VERIFIABLE, 'detail': 'not checked (pass --check-broker)'}
            checks['broker'] = dict(skipped)
            checks['redis'] = dict(skipped)
            checks['workers'] = dict(skipped)
            checks['browser_worker_readiness'] = dict(skipped)

        required_status = (
            UNAVAILABLE if any(checks[name]['status'] == UNAVAILABLE for name in required)
            else DEGRADED if any(checks[name]['status'] == DEGRADED for name in required)
            else HEALTHY
        )
        optional_status = (
            HEALTHY if all(detail['status'] == HEALTHY for name, detail in checks.items()
                           if name not in required)
            else DEGRADED
        )
        overall = required_status if required_status != HEALTHY else optional_status

        return {
            'checked_at': timezone.now().isoformat(),
            'status': overall,
            'checks': checks,
            'required_checks': sorted(required),
            'celery_broker_url_configured': bool(getattr(settings, 'CELERY_BROKER_URL', '')),
            'browser_queue': str(getattr(settings, 'AUTOMATION_BROWSER_QUEUE', 'browser')),
        }

    # -- individual checks --------------------------------------------------

    @staticmethod
    def _result(status: str, detail: str) -> dict[str, str]:
        return {'status': status, 'detail': detail}

    def _database_check(self) -> dict[str, str]:
        try:
            count = AutomationExecution.objects.count()
        except Exception as exc:  # noqa: BLE001 - diagnostic command
            return Command._result(UNAVAILABLE, f'database query failed ({type(exc).__name__})')
        return Command._result(HEALTHY, f'{count} execution row(s) readable')

    def _migration_check(self) -> dict[str, str]:
        try:
            executor = MigrationExecutor(connection)
            plan = executor.migration_plan(executor.loader.graph.leaf_nodes())
            pending_all = [
                f'{migration.app_label}.{migration.name}' for migration, _ in plan
            ]
            pending_automation = [
                name for name in pending_all if name.startswith('automation.')
            ]
        except Exception as exc:  # noqa: BLE001 - diagnostic command
            return Command._result(UNAVAILABLE, f'migration state unavailable ({type(exc).__name__})')
        if pending_automation:
            preview = ', '.join(pending_automation[:10])
            suffix = '' if len(pending_automation) <= 10 else f' (+{len(pending_automation) - 10} more)'
            return Command._result(DEGRADED, f'unapplied automation migrations: {preview}{suffix}')

        expected_columns = {
            AutomationExecution._meta.db_table: {
                'worker_token', 'last_heartbeat_at', 'dispatch_failed',
                'failure_history', 'operator_retry_count',
            },
            ActionExecution._meta.db_table: {
                'action_index', 'idempotency_key', 'state',
            },
        }
        try:
            with connection.cursor() as cursor:
                tables = set(connection.introspection.table_names(cursor))
                missing_tables = sorted(set(expected_columns) - tables)
                if missing_tables:
                    return Command._result(
                        DEGRADED,
                        'migration recorder is current but tables are missing: '
                        + ', '.join(missing_tables),
                    )
                missing_columns = []
                for table, columns in expected_columns.items():
                    existing = {
                        str(column.name)
                        for column in connection.introspection.get_table_description(cursor, table)
                    }
                    missing_columns.extend(
                        f'{table}.{column}' for column in sorted(columns - existing)
                    )
        except Exception as exc:  # noqa: BLE001 - diagnostic command
            return Command._result(UNAVAILABLE, f'schema inspection failed ({type(exc).__name__})')
        if missing_columns:
            preview = ', '.join(missing_columns[:5])
            suffix = '' if len(missing_columns) <= 5 else f' (+{len(missing_columns) - 5} more)'
            return Command._result(DEGRADED, f'migration recorder is current but schema is stale: {preview}{suffix}')
        if pending_all:
            return Command._result(
                HEALTHY,
                f'automation schema current; {len(pending_all)} unrelated migration(s) pending',
            )
        return Command._result(HEALTHY, 'all migrations applied and schema verified')

    def _configuration_check(self) -> dict[str, str]:
        mode = str(getattr(settings, 'AUTOMATION_EXECUTION_MODE', '')).lower()
        use_celery = bool(getattr(settings, 'USE_CELERY', False))
        if mode == 'celery' and use_celery:
            return Command._result(HEALTHY, 'celery execution enabled')
        if mode == 'inline':
            return Command._result(
                DEGRADED, 'inline execution is development-only and must not be used in production'
            )
        return Command._result(
            DEGRADED, f'AUTOMATION_EXECUTION_MODE={mode!r}, USE_CELERY={use_celery!r}'
        )

    @staticmethod
    def _environment_check() -> dict[str, str]:
        missing = [name for name in REQUIRED_ENVIRONMENT if not os.environ.get(name)]
        if missing:
            preview = ', '.join(missing)
            return Command._result(DEGRADED, f'not set in process environment: {preview}')
        return Command._result(HEALTHY, 'required environment variable names are set')

    @staticmethod
    def _security_check() -> dict[str, str]:
        warnings: list[str] = []
        if getattr(settings, 'DEBUG', False):
            warnings.append('DEBUG is enabled')
        hosts = [str(host).strip() for host in getattr(settings, 'ALLOWED_HOSTS', [])]
        if '*' in hosts:
            warnings.append('ALLOWED_HOSTS contains a wildcard')
        if not getattr(settings, 'SECURE_SSL_REDIRECT', False):
            warnings.append('SECURE_SSL_REDIRECT is disabled')
        if int(getattr(settings, 'SECURE_HSTS_SECONDS', 0) or 0) <= 0:
            warnings.append('HSTS is not configured')
        if getattr(settings, 'AUTOMATION_ALLOW_PRIVATE_OUTBOUND', False):
            warnings.append('private outbound destinations are enabled')
        if getattr(settings, 'AUTOMATION_ALLOW_INLINE_BROWSER', False):
            warnings.append('inline browser execution is enabled')
        if warnings:
            return Command._result(DEGRADED, '; '.join(warnings))
        return Command._result(HEALTHY, 'production security defaults are not relaxed')

    @staticmethod
    def _count_check(count: int, noun: str) -> dict[str, str]:
        if count:
            return Command._result(DEGRADED, f'{count} {noun}')
        return Command._result(HEALTHY, f'0 {noun}')

    @staticmethod
    def _queried_count_check(query, noun: str) -> dict[str, str]:
        try:
            count = query()
        except Exception as exc:  # noqa: BLE001 - diagnostic command
            return Command._result(UNAVAILABLE, f'count query failed ({type(exc).__name__})')
        return Command._count_check(count, noun)

    def _needs_review_check(self, executions) -> dict[str, str]:
        try:
            execution_count = executions.filter(
                action_states__state__in=REVIEW_STATES
            ).distinct().count()
            action_count = ActionExecution.objects.filter(
                execution__in=executions,
                state__in=REVIEW_STATES,
            ).count()
        except Exception as exc:  # noqa: BLE001 - diagnostic command
            return Command._result(UNAVAILABLE, f'needs-review query failed ({type(exc).__name__})')
        if action_count or execution_count:
            return Command._result(
                DEGRADED,
                f'{action_count} action(s) and {execution_count} execution(s) need review',
            )
        return Command._result(HEALTHY, '0 actions need review')

    @staticmethod
    def _artifact_check() -> dict[str, str]:
        root = str(getattr(settings, 'AUTOMATION_ARTIFACT_ROOT', '') or '')
        if root and _writable_directory_for_browser_worker(root):
            return Command._result(
                HEALTHY,
                'private artifact directory is writable by the browser worker (uid/gid 10001)',
            )
        return Command._result(
            UNAVAILABLE,
            'private artifact directory is missing or not writable by uid/gid 10001',
        )

    @staticmethod
    def _credential_key_check() -> dict[str, str]:
        key = str(getattr(settings, 'AUTOMATION_CREDENTIAL_ENCRYPTION_KEY', '') or '')
        if key:
            return Command._result(HEALTHY, 'credential encryption key configured')
        return Command._result(UNAVAILABLE, 'AUTOMATION_CREDENTIAL_ENCRYPTION_KEY is empty')

    @staticmethod
    def _process_browser_worker_check() -> dict[str, str]:
        if getattr(settings, 'AUTOMATION_BROWSER_WORKER', False):
            if importlib.util.find_spec('playwright') is not None:
                return Command._result(HEALTHY, 'browser process enabled; Playwright installed')
            return Command._result(UNAVAILABLE, 'browser process enabled; Playwright missing')
        return Command._result(
            HEALTHY, 'browser automation disabled in this process (expected for web/normal workers)'
        )

    # -- broker/worker probes ----------------------------------------------

    @staticmethod
    def _url_target(url: str, *, default_port: int) -> tuple[str, int] | None:
        parsed = urlsplit(str(url or ''))
        if parsed.scheme not in {'redis', 'rediss'} or not parsed.hostname:
            return None
        return parsed.hostname, parsed.port or default_port

    def _redis_check(self) -> dict[str, str]:
        target = self._url_target(
            getattr(settings, 'REDIS_URL', ''),
            default_port=6379,
        )
        if target is None:
            return Command._result(NOT_VERIFIABLE, 'REDIS_URL is not a Redis URL')
        return self._tcp_probe(target, 'Redis')

    def _broker_check(self) -> dict[str, str]:
        target = self._url_target(
            getattr(settings, 'CELERY_BROKER_URL', ''),
            default_port=6379,
        )
        if target is None:
            return Command._result(NOT_VERIFIABLE, 'CELERY_BROKER_URL is not a Redis URL')
        try:
            from websity_project.celery import app as celery_app

            conn = celery_app.connection_for_read()
            try:
                conn.ensure_connection(max_retries=0, timeout=2)
            finally:
                conn.close()
        except Exception as exc:  # noqa: BLE001 - diagnostic command
            return Command._result(UNAVAILABLE, f'Celery broker connection failed ({type(exc).__name__})')
        return Command._result(HEALTHY, 'Celery broker connection succeeded')

    @staticmethod
    def _tcp_probe(target: tuple[str, int], label: str) -> dict[str, str]:
        host, port = target
        try:
            with socket.create_connection((host, port), timeout=2):
                return Command._result(HEALTHY, f'{label} TCP connection succeeded')
        except OSError as exc:
            return Command._result(UNAVAILABLE, f'{label} TCP connection failed ({type(exc).__name__})')

    @staticmethod
    def _inspect_celery() -> dict:
        try:
            from websity_project.celery import app as celery_app

            ping_results = celery_app.control.ping(timeout=2) or []
            pings: list[str] = []
            for item in ping_results:
                if isinstance(item, dict):
                    pings.extend(str(name) for name in item)

            inspect = celery_app.control.inspect(timeout=2)
            active_queues = inspect.active_queues() or {}
            registered = inspect.registered() or {}
            queues: set[str] = set()
            for entries in active_queues.values():
                for entry in entries or []:
                    if isinstance(entry, dict) and entry.get('name'):
                        queues.add(str(entry['name']))
            tasks: set[str] = set()
            for entries in registered.values():
                for task_name in entries or []:
                    tasks.add(str(task_name))
            return {
                'verifiable': True,
                'pings': pings,
                'queues': queues,
                'tasks': tasks,
                'queue_metadata_available': bool(active_queues),
            }
        except Exception as exc:  # noqa: BLE001 - diagnostic command
            return {'verifiable': False, 'reason': type(exc).__name__}

    @staticmethod
    def _worker_check(inspection: dict) -> dict[str, str]:
        if not inspection.get('verifiable'):
            return Command._result(NOT_VERIFIABLE, 'worker inspection is not available')
        pings = inspection.get('pings') or []
        if not pings:
            return Command._result(UNAVAILABLE, 'no Celery worker responded to ping')
        if AUTOMATION_TASK_NAME not in (inspection.get('tasks') or set()):
            return Command._result(DEGRADED, f'{len(pings)} worker(s) responded; automation task not registered')
        return Command._result(HEALTHY, f'{len(pings)} worker(s) responded with the automation task registered')

    @staticmethod
    def _browser_readiness_check(inspection: dict) -> dict[str, str]:
        if not inspection.get('verifiable'):
            return Command._result(NOT_VERIFIABLE, 'browser worker inspection is not available')
        browser_pings = [
            name for name in (inspection.get('pings') or [])
            if str(name).startswith('browser@')
        ]
        if not browser_pings:
            return Command._result(UNAVAILABLE, 'no browser worker responded to ping')
        if not inspection.get('queue_metadata_available'):
            return Command._result(NOT_VERIFIABLE, 'browser worker responded but queue metadata is unavailable')
        queue = str(getattr(settings, 'AUTOMATION_BROWSER_QUEUE', 'browser'))
        if queue not in (inspection.get('queues') or set()):
            return Command._result(DEGRADED, 'browser worker did not report the configured browser queue')
        if AUTOMATION_TASK_NAME not in (inspection.get('tasks') or set()):
            return Command._result(DEGRADED, 'browser worker has not registered the automation task')
        return Command._result(HEALTHY, f'{len(browser_pings)} browser worker(s) ready on the configured queue')
