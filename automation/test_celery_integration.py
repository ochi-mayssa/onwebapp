"""Redis/Celery-gated integration tests for the automation workers.

These tests require a reachable Redis broker and live Celery workers. They use a
blocked localhost HTTP action so no external request, email, customer data or
browser session is involved. Tests are skipped when the broker or required worker
is absent; broker reachability alone never enables a worker assertion.
"""

from __future__ import annotations

import socket
import time
from datetime import timedelta
from io import StringIO
from unittest import skipUnless
from urllib.parse import urlsplit

from django.conf import settings
from django.core.management import call_command
from django.db import connections
from django.test import TransactionTestCase
from django.utils import timezone

from automation.models import ActionExecution, AutomationExecution
from automation.testing import make_customer, make_plan, make_subscription, make_user, make_workflow
from websity_project.celery import app

BLOCKED_CONFIG = {
    'steps': [{
        'type': 'http_request',
        'config': {
            'method': 'GET',
            'url': 'http://127.0.0.1/automation-celery-test',
        },
    }],
}


def _broker_target():
    parsed = urlsplit(settings.CELERY_BROKER_URL)
    if parsed.scheme not in {'redis', 'rediss'} or not parsed.hostname:
        return None
    return parsed.hostname, parsed.port or 6379


def _broker_reachable() -> bool:
    target = _broker_target()
    if target is None:
        return False
    try:
        with socket.create_connection(target, timeout=2):
            return True
    except OSError:
        return False


@skipUnless(_broker_reachable(), 'Redis broker is not available')
class CeleryAutomationIntegrationTests(TransactionTestCase):
    default_queue = 'celery'

    def setUp(self):
        self.owner = make_user('celery-integration-owner')
        self.customer = make_customer(self.owner, name='Celery Integration Corp')
        plan = make_plan('celery-integration-plan', limit=100)
        make_subscription(self.customer, plan)
        self.workflow = make_workflow(
            self.customer, user=self.owner, config=BLOCKED_CONFIG,
        )
        self.version = self.workflow.versions.get()
        self.ping = app.control.ping(timeout=3) or []
        self.worker_names = [
            str(name)
            for response in self.ping
            if isinstance(response, dict)
            for name in response
        ]

    def tearDown(self):
        connections.close_all()

    def _require_worker(self, prefix: str):
        names = [name for name in self.worker_names if name.startswith(prefix)]
        if not names:
            self.skipTest(f'no live Celery worker named {prefix}*')

    def _execution(self, *, key: str, **kwargs):
        return AutomationExecution.objects.create(
            workflow=self.workflow,
            workflow_version=self.version,
            client=self.customer,
            execution_key=key,
            execution_context='internal',
            status='queued',
            payload={},
            result={},
            **kwargs,
        )

    @staticmethod
    def _active_queues() -> dict[str, set[str]]:
        inspection = app.control.inspect(timeout=3)
        result: dict[str, set[str]] = {}
        for name, entries in (inspection.active_queues() or {}).items():
            result[str(name)] = {
                str(entry.get('name'))
                for entry in (entries or [])
                if isinstance(entry, dict) and entry.get('name')
            }
        return result

    @staticmethod
    def _wait_for_terminal(execution_id: int, *, timeout: float = 45.0):
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            execution = AutomationExecution.objects.filter(pk=execution_id).first()
            if execution and execution.status in {'succeeded', 'failed', 'timed_out', 'cancelled'}:
                return execution
            time.sleep(0.25)
        raise AssertionError(f'execution {execution_id} did not reach a terminal state')

    def test_broker_connection(self):
        connection = app.connection_for_read()
        try:
            connection.ensure_connection(max_retries=0, timeout=3)
        finally:
            connection.close()

    def test_default_worker_publishes_and_consumes_task(self):
        self._require_worker('worker@')
        execution = self._execution(key='celery-default-publish-consume')
        app.send_task(
            'automation.execute_workflow',
            args=(execution.pk,),
            queue=self.default_queue,
            task_id='integration-default-publish-consume',
        )
        result = self._wait_for_terminal(execution.pk)
        self.assertIn(result.status, {'failed', 'succeeded'})
        self.assertTrue(ActionExecution.objects.filter(execution=execution).exists())

    def test_standard_and_browser_queue_isolation(self):
        active = self._active_queues()
        self.assertTrue(active, 'no worker reported active queues')
        for name, queues in active.items():
            if name.startswith('browser@'):
                self.assertNotIn(self.default_queue, queues)
        default_workers = [
            name for name, queues in active.items() if self.default_queue in queues
        ]
        self.assertTrue(default_workers, 'no worker consumes the default queue')

    def test_browser_worker_consumes_browser_queue(self):
        self._require_worker('browser@')
        queue = str(getattr(settings, 'AUTOMATION_BROWSER_QUEUE', 'browser'))
        execution = self._execution(key='celery-browser-queue-consume')
        app.send_task(
            'automation.execute_workflow',
            args=(execution.pk,),
            queue=queue,
            task_id='integration-browser-queue-consume',
        )
        result = self._wait_for_terminal(execution.pk)
        self.assertIn(result.status, {'failed', 'succeeded'})

    def test_duplicate_delivery_does_not_duplicate_action_state(self):
        self._require_worker('worker@')
        execution = self._execution(key='celery-duplicate-delivery')
        for suffix in ('first', 'second'):
            app.send_task(
                'automation.execute_workflow',
                args=(execution.pk,),
                queue=self.default_queue,
                task_id=f'integration-duplicate-{suffix}',
            )
        result = self._wait_for_terminal(execution.pk)
        time.sleep(1)
        action_count = ActionExecution.objects.filter(execution=execution).count()
        self.assertEqual(action_count, 1, f'duplicate delivery created {action_count} actions')
        execution.refresh_from_db()
        self.assertEqual(execution.status, result.status)

    def test_dispatch_failure_recovery_publishes_to_live_worker(self):
        self._require_worker('worker@')
        execution = self._execution(
            key='celery-dispatch-failure-recovery', dispatch_failed=True,
        )
        call_command('requeue_stale_executions', stdout=StringIO())
        result = self._wait_for_terminal(execution.pk)
        execution.refresh_from_db()
        self.assertFalse(execution.dispatch_failed)
        self.assertIn(result.status, {'failed', 'succeeded'})

    def test_stale_recovery_revokes_old_worker_token(self):
        old = timezone.now() - timedelta(hours=1)
        execution = self._execution(
            key='celery-stale-recovery', status='running', attempt_count=1,
        )
        AutomationExecution.objects.filter(pk=execution.pk).update(
            worker_token='old-integration-worker',
            started_at=old,
            last_heartbeat_at=old,
        )
        call_command('requeue_stale_executions', stdout=StringIO())
        execution.refresh_from_db()
        self.assertEqual(execution.worker_token, '')
        self.assertNotEqual(execution.status, 'running')
