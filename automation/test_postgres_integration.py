"""PostgreSQL-gated integration tests for automation execution durability.

These tests are *not* SQLite substitutes. They are skipped unless the Django
default database is PostgreSQL, which is how the automation stack is intended to
be validated in staging. Configure ``DATABASE_URL`` before the test run; do not
point it at a production database.
"""

from __future__ import annotations

import threading
from datetime import timedelta
from io import StringIO
from unittest import skipUnless
from unittest.mock import patch

from django.conf import settings
from django.core.management import call_command
from django.db import IntegrityError, connections, transaction
from django.test import TransactionTestCase
from django.utils import timezone

from automation.execution.action_state import idempotency_key_for
from automation.execution.engine import _claim_execution, _finish
from automation.models import ActionExecution, AutomationExecution
from automation.operations import internal_execution_queryset
from automation.testing import make_customer, make_plan, make_subscription, make_user, make_workflow

IS_POSTGRES = 'postgresql' in settings.DATABASES['default']['ENGINE']


@skipUnless(IS_POSTGRES, 'PostgreSQL test database is not configured')
class PostgresAutomationIntegrationTests(TransactionTestCase):
    def setUp(self):
        self.owner = make_user('pg-integration-owner')
        self.customer = make_customer(self.owner, name='PG Integration Corp')
        plan = make_plan('pg-integration-plan', limit=100)
        make_subscription(self.customer, plan)
        self.workflow = make_workflow(self.customer, user=self.owner)
        self.version = self.workflow.versions.get()

    def _execution(self, *, key='pg-integration-execution', context='internal', **kwargs):
        return AutomationExecution.objects.create(
            workflow=self.workflow,
            workflow_version=self.version,
            client=self.customer if context == 'internal' else None,
            execution_key=key,
            execution_context=context,
            status='queued',
            payload={'nested': {'safe': [1, 2, 3]}},
            result={'steps': []},
            **kwargs,
        )

    def test_all_migrations_apply_and_unique_action_identity_is_enforced(self):
        execution = self._execution()
        step = {'index': 0, 'type': 'http_request'}
        ActionExecution.objects.create(
            execution=execution,
            action_index=0,
            action_key='v1:0:http_request',
            action_type='http_request',
            idempotency_key=idempotency_key_for(execution, step),
        )
        with self.assertRaises(IntegrityError):
            with transaction.atomic():
                ActionExecution.objects.create(
                    execution=execution,
                    action_index=0,
                    action_key='v1:0:http_request',
                    action_type='http_request',
                    idempotency_key='act-duplicate-' + execution.execution_key,
                )

    def test_concurrent_claims_cannot_both_claim_one_execution(self):
        execution = self._execution(key='pg-concurrent-claim')
        barrier = threading.Barrier(2)
        results: list[tuple[str | None, str | None]] = []
        errors: list[Exception] = []

        def claim():
            try:
                barrier.wait(timeout=10)
                results.append(_claim_execution(execution.pk, max_attempts=3))
            except Exception as exc:  # noqa: BLE001 - surfaced below
                errors.append(exc)
            finally:
                connections.close_all()

        threads = [threading.Thread(target=claim) for _ in range(2)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(timeout=20)

        self.assertEqual(errors, [])
        tokens = [token for token, blocker in results if token]
        blockers = [blocker for token, blocker in results if blocker]
        self.assertEqual(len(tokens), 1, results)
        self.assertEqual(blockers, ['running'], results)
        execution.refresh_from_db()
        self.assertEqual(execution.status, 'running')
        self.assertEqual(execution.worker_token, tokens[0])
        self.assertEqual(execution.attempt_count, 1)

    def test_superseded_worker_cannot_finish_execution(self):
        execution = self._execution(key='pg-ownership-check', status='running')
        old_token = 'old-worker-token'
        new_token = 'new-worker-token'
        AutomationExecution.objects.filter(pk=execution.pk).update(
            worker_token=old_token,
            started_at=timezone.now(),
            last_heartbeat_at=timezone.now(),
        )
        AutomationExecution.objects.filter(pk=execution.pk).update(worker_token=new_token)

        _finish(execution.pk, 'failed', worker_token=old_token, code='stale')
        execution.refresh_from_db()
        self.assertEqual(execution.status, 'running')
        self.assertEqual(execution.worker_token, new_token)

        _finish(execution.pk, 'succeeded', worker_token=new_token, result={'steps': []})
        execution.refresh_from_db()
        self.assertEqual(execution.status, 'succeeded')

    def test_internal_queryset_keeps_customer_executions_out(self):
        internal = self._execution(key='pg-internal')
        self._execution(key='pg-customer', context='customer')
        ids = set(internal_execution_queryset().values_list('pk', flat=True))
        self.assertEqual(ids, {internal.pk})

    def test_json_and_timestamp_fields_round_trip(self):
        now = timezone.now()
        execution = self._execution(
            key='pg-json-roundtrip',
            payload={'nested': {'safe': [1, 2, 3], 'unicode': 'café'}},
            started_at=now,
            last_heartbeat_at=now + timedelta(seconds=1),
        )
        execution.refresh_from_db()
        self.assertEqual(execution.payload['nested']['safe'], [1, 2, 3])
        self.assertEqual(execution.payload['nested']['unicode'], 'café')
        self.assertEqual(execution.started_at, now)
        self.assertEqual(execution.last_heartbeat_at, now + timedelta(seconds=1))

    def test_recovery_dry_run_selects_stale_and_undelivered_rows(self):
        now = timezone.now()
        stale = self._execution(key='pg-stale', status='running', attempt_count=1)
        AutomationExecution.objects.filter(pk=stale.pk).update(
            worker_token='lost-worker',
            started_at=now - timedelta(hours=1),
            last_heartbeat_at=now - timedelta(hours=1),
        )
        undelivered = self._execution(key='pg-undelivered', dispatch_failed=True)

        out = StringIO()
        call_command('requeue_stale_executions', '--dry-run', stdout=out)
        message = out.getvalue()
        self.assertIn('2 execution(s) would be requeued.', message)
        self.assertIn(str(stale.pk), message)
        self.assertIn(str(undelivered.pk), message)
        stale.refresh_from_db()
        self.assertEqual(stale.status, 'running')

    def test_recovery_dispatches_without_mutating_succeeded_actions(self):
        execution = self._execution(key='pg-recovery-succeeded', status='queued', dispatch_failed=True)
        step = {'index': 0, 'type': 'http_request'}
        ActionExecution.objects.create(
            execution=execution,
            action_index=0,
            action_key='v1:0:http_request',
            action_type='http_request',
            idempotency_key=idempotency_key_for(execution, step),
            state='succeeded',
        )
        with patch('automation.management.commands.requeue_stale_executions.dispatch_execution') as dispatch:
            call_command('requeue_stale_executions', stdout=StringIO())
        dispatch.assert_called_once_with(execution.pk)
        action = ActionExecution.objects.get(execution=execution, action_index=0)
        self.assertEqual(action.state, 'succeeded')
