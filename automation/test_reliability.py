"""Phase 5 reliability and lifecycle regression tests.

These tests exercise database-agnostic conditional claims, ownership tokens,
heartbeat-based recovery, bounded retries, dispatch-failure recovery, and
outbound credential handling. They deliberately avoid real brokers, Chromium,
and network calls.
"""

from __future__ import annotations

import tempfile
from datetime import timedelta
from io import StringIO
from unittest.mock import patch

from cryptography.fernet import Fernet
from django.conf import settings
from django.core.management import call_command
from django.test import TestCase, override_settings
from django.utils import timezone

from .execution.engine import (
    _claim_execution,
    _finish,
    _finish_retry_exhausted,
    _owned_update,
    enqueue_workflow_execution,
    run_execution,
)
from .execution.errors import ExecutionRejected
from .management.commands.requeue_stale_executions import run_recovery
from .models import ActionExecution, AutomationExecution, ExecutionLog
from .operations import compute_dashboard_metrics, internal_execution_queryset
from .security.ssrf import safe_http_request
from .services import SIDE_EFFECT_CONFIRMATION, retry_blockers, retry_internal_execution
from .tasks import recover_stale_executions_task
from .testing import (
    make_customer,
    make_plan,
    make_subscription,
    make_user,
    make_workflow,
)

TEST_FERNET_KEY = Fernet.generate_key().decode()


def _make_staff(username: str):
    user = make_user(username)
    user.is_staff = True
    user.is_superuser = True
    user.save(update_fields=['is_staff', 'is_superuser'])
    return user


def _address(ip: str, port: int = 443):
    return (2, 1, 6, '', (ip, port), 0, 0)


class FakeResponse:
    def __init__(self, status_code: int, headers: dict | None = None, body: bytes = b'{}'):
        self.status_code = status_code
        self.headers = headers or {}
        self.content = body

    def iter_content(self, chunk_size=8192):
        return iter([self.content])

    def close(self):
        pass


@override_settings(
    AUTOMATION_EXECUTION_MODE='inline',
    AUTOMATION_CREDENTIAL_ENCRYPTION_KEY=TEST_FERNET_KEY,
    AUTOMATION_RETRY_BACKOFF_SECONDS=0,
    AUTOMATION_ALLOW_PRIVATE_OUTBOUND=False,
)
class ReliabilityFixtures(TestCase):
    def setUp(self):
        self.owner = make_user('reliability-owner')
        self.staff = _make_staff('reliability-staff')
        self.customer = make_customer(self.owner, name='Reliability Corp')
        self.plan = make_plan('reliability-plan', limit=50)
        self.subscription = make_subscription(self.customer, self.plan)
        self.workflow = make_workflow(self.customer, user=self.staff)

    def _internal_workflow(self):
        self.workflow.managed_internally = True
        self.workflow.save(update_fields=['managed_internally'])
        return self.workflow

    def _execution(self, *, internal=False, key='reliability-exec'):
        return enqueue_workflow_execution(
            self._internal_workflow() if internal else self.workflow,
            context=(
                AutomationExecution.CONTEXT_INTERNAL
                if internal else AutomationExecution.CONTEXT_CUSTOMER
            ),
            client=self.customer,
            requested_by=self.staff if internal else self.owner,
            execution_key=key,
            dispatch=False,
        )[0]


class AtomicClaimTests(ReliabilityFixtures):
    def test_only_one_worker_can_claim_a_queued_execution(self):
        execution = self._execution()
        first_token, blocker = _claim_execution(execution.pk, max_attempts=3)
        self.assertIsNone(blocker)
        self.assertTrue(first_token)

        second_token, blocker = _claim_execution(execution.pk, max_attempts=3)
        self.assertIsNone(second_token)
        self.assertEqual(blocker, 'running')

        execution.refresh_from_db()
        self.assertEqual(execution.status, 'running')
        self.assertEqual(execution.worker_token, first_token)
        self.assertEqual(execution.attempt_count, 1)

    def test_superseded_worker_cannot_checkpoint_or_finish(self):
        execution = self._execution()
        first_token, _ = _claim_execution(execution.pk, 3)

        # Simulate a heartbeat timeout and a second worker taking over.
        AutomationExecution.objects.filter(pk=execution.pk).update(
            last_heartbeat_at=timezone.now() - timedelta(seconds=3600),
        )
        second_token, blocker = _claim_execution(execution.pk, 3)
        self.assertIsNone(blocker)
        self.assertNotEqual(second_token, first_token)

        self.assertFalse(_owned_update(execution.pk, first_token, current_step=1))
        _finish(
            execution.pk, 'succeeded', worker_token=first_token,
            result={'by': 'stale-worker'},
        )
        execution.refresh_from_db()
        self.assertEqual(execution.status, 'running')
        self.assertEqual(execution.worker_token, second_token)
        self.assertEqual(execution.result, {})

        self.assertTrue(_owned_update(execution.pk, second_token, current_step=2))
        execution.refresh_from_db()
        self.assertEqual(execution.current_step, 2)

    def test_live_running_execution_is_not_executed_twice(self):
        execution = self._execution()
        execution.status = 'running'
        execution.worker_token = 'live-worker'
        execution.started_at = timezone.now()
        execution.last_heartbeat_at = timezone.now()
        execution.save(update_fields=['status', 'worker_token', 'started_at', 'last_heartbeat_at'])

        with patch('automation.execution.actions._send_email') as send_email:
            outcome = run_execution(execution.pk)
        self.assertTrue(outcome['duplicate'])
        self.assertEqual(outcome['status'], 'running')
        send_email.assert_not_called()

    def test_stale_running_execution_can_be_taken_over(self):
        execution = self._execution()
        old = timezone.now() - timedelta(seconds=3600)
        execution.status = 'running'
        execution.worker_token = 'dead-worker'
        execution.started_at = old
        execution.last_heartbeat_at = old
        execution.save(update_fields=['status', 'worker_token', 'started_at', 'last_heartbeat_at'])

        with patch('automation.execution.actions._send_email') as send_email:
            outcome = run_execution(execution.pk)
        self.assertEqual(outcome['status'], 'succeeded')
        send_email.assert_called_once()
        execution.refresh_from_db()
        self.assertEqual(execution.attempt_count, 1)
        self.assertTrue(
            ExecutionLog.objects.filter(
                execution=execution,
                payload__event='stale_takeover',
            ).exists()
        )

    @patch('automation.execution.engine.time.monotonic', side_effect=[0.0, 0.0, 100.0])
    def test_step_side_effect_is_checkpointed_but_timeout_still_wins(self, _monotonic):
        execution = self._execution()

        with patch('automation.execution.actions._send_email') as send_email:
            outcome = run_execution(execution.pk)
        send_email.assert_called_once()
        self.assertEqual(outcome['status'], 'timed_out')

        execution.refresh_from_db()
        self.assertEqual(execution.status, 'timed_out')
        self.assertIn(0, execution.result['completed_steps'])
        self.assertEqual(len(execution.failure_history), 1)
        self.assertEqual(execution.failure_history[0]['event'], 'terminal_failure')

        action = ActionExecution.objects.get(execution=execution, action_index=0)
        self.assertEqual(action.state, 'succeeded')
        self.assertEqual(action.failure_code, '')

    def test_preflight_failure_cannot_overwrite_a_concurrent_claim(self):
        execution = self._execution()
        original_token = execution.worker_token
        # A claim happens after preflight read this row but before its failure write.
        _claim_execution(execution.pk, 3)
        _finish(
            execution.pk, 'failed', code='tenant_mismatch',
            message='stale preflight result', worker_token=original_token,
        )
        execution.refresh_from_db()
        self.assertEqual(execution.status, 'running')


class RetryExhaustionFinalizationTests(ReliabilityFixtures):
    def _exhausted(self, key: str, *, token: str, heartbeat=None):
        execution = self._execution(key=key)
        stamp = heartbeat or timezone.now() - timedelta(minutes=1)
        AutomationExecution.objects.filter(pk=execution.pk).update(
            status='running',
            worker_token=token,
            attempt_count=3,
            started_at=stamp,
            last_heartbeat_at=stamp,
        )
        execution.refresh_from_db()
        return execution

    def test_retry_exhausted_finalizes_with_current_owned_token(self):
        execution = self._exhausted('exhausted-owned', token='owner-worker')

        finalized = _finish_retry_exhausted(
            execution.pk,
            result={'completed_steps': []},
            owned_token='owner-worker',
            max_attempts=3,
        )

        self.assertTrue(finalized)
        execution.refresh_from_db()
        self.assertEqual(execution.status, 'failed')
        self.assertEqual(execution.failure_code, 'retry_exhausted')
        self.assertEqual(execution.worker_token, 'owner-worker')
        self.assertEqual(len(execution.failure_history), 1)
        self.assertEqual(execution.failure_history[-1]['event'], 'terminal_failure')
        self.assertEqual(execution.failure_history[-1]['code'], 'retry_exhausted')
        self.assertEqual(execution.attempt_count, 3)

    def test_abandoned_exhausted_lease_is_revoked_and_finalized(self):
        old = timezone.now() - timedelta(seconds=3600)
        execution = self._exhausted('exhausted-abandoned', token='dead-worker', heartbeat=old)

        finalized = _finish_retry_exhausted(
            execution.pk,
            result={'completed_steps': []},
            owned_token=None,
            max_attempts=3,
        )

        self.assertTrue(finalized)
        execution.refresh_from_db()
        self.assertEqual(execution.status, 'failed')
        self.assertEqual(execution.failure_code, 'retry_exhausted')
        self.assertEqual(execution.worker_token, '')

    @patch('automation.management.commands.requeue_stale_executions.dispatch_execution')
    def test_finalized_exhausted_execution_is_not_requeued(self, dispatch):
        execution = self._exhausted('exhausted-finalized', token='owner-worker')
        _finish_retry_exhausted(
            execution.pk,
            result={'completed_steps': []},
            owned_token='owner-worker',
            max_attempts=3,
        )

        call_command('requeue_stale_executions', stdout=StringIO())

        dispatch.assert_not_called()
        execution.refresh_from_db()
        self.assertEqual(execution.status, 'failed')

    def test_stale_worker_cannot_finalize_after_another_worker_claimed(self):
        execution = self._exhausted(
            'exhausted-new-owner', token='new-worker', heartbeat=timezone.now(),
        )

        finalized = _finish_retry_exhausted(
            execution.pk,
            result={'completed_steps': []},
            owned_token='old-worker',
            max_attempts=3,
        )

        self.assertFalse(finalized)
        execution.refresh_from_db()
        self.assertEqual(execution.status, 'running')
        self.assertEqual(execution.worker_token, 'new-worker')
        self.assertEqual(execution.failure_history, [])


@override_settings(AUTOMATION_EXECUTION_MODE='celery')
class DispatchRecoveryTests(ReliabilityFixtures):
    @patch('automation.execution.engine.dispatch_execution', side_effect=RuntimeError('broker down'))
    def test_dispatch_failure_marks_committed_queued_row(self, _dispatch):
        with self.assertRaises(ExecutionRejected) as caught:
            enqueue_workflow_execution(
                self.workflow,
                execution_key='dispatch-failure-exec',
            )
        self.assertEqual(caught.exception.code, 'queue_unavailable')
        execution = AutomationExecution.objects.get(execution_key='dispatch-failure-exec')
        self.assertEqual(execution.status, 'queued')
        self.assertTrue(execution.dispatch_failed)

    @patch('automation.management.commands.requeue_stale_executions.dispatch_execution')
    def test_recovery_handles_stale_undelivered_and_due_retry_rows(self, dispatch):
        stale = self._execution(key='stale-exec')
        old = timezone.now() - timedelta(seconds=3600)
        AutomationExecution.objects.filter(pk=stale.pk).update(
            status='running', worker_token='old-worker',
            started_at=old, last_heartbeat_at=old,
        )

        undelivered = self._execution(key='undelivered-exec')
        AutomationExecution.objects.filter(pk=undelivered.pk).update(dispatch_failed=True)

        due = self._execution(key='due-retry-exec')
        AutomationExecution.objects.filter(pk=due.pk).update(
            status='queued', next_retry_at=timezone.now() - timedelta(seconds=10),
        )

        out = StringIO()
        call_command('requeue_stale_executions', stdout=out)

        self.assertEqual(dispatch.call_count, 3)
        self.assertEqual(
            sorted(args.args[0] for args in dispatch.call_args_list),
            sorted([stale.pk, undelivered.pk, due.pk]),
        )
        for execution in (stale, undelivered, due):
            execution.refresh_from_db()
            self.assertEqual(execution.status, 'queued')
            self.assertEqual(execution.worker_token, '')
            self.assertFalse(execution.dispatch_failed)
            self.assertIsNone(execution.next_retry_at)
            self.assertTrue(execution.failure_history)
            self.assertEqual(execution.failure_history[-1]['event'], 'recovery_requeue')
        self.assertIn('Requeued 3', out.getvalue())

    @patch('automation.management.commands.requeue_stale_executions.dispatch_execution')
    def test_recovery_dry_run_is_non_mutating(self, dispatch):
        execution = self._execution(key='dry-run-exec')
        AutomationExecution.objects.filter(pk=execution.pk).update(dispatch_failed=True)
        out = StringIO()
        call_command('requeue_stale_executions', '--dry-run', stdout=out)
        execution.refresh_from_db()
        self.assertTrue(execution.dispatch_failed)
        dispatch.assert_not_called()

    @patch('automation.management.commands.requeue_stale_executions.dispatch_execution', side_effect=RuntimeError)
    def test_failed_recovery_redispatches_the_row_next_run(self, dispatch):
        execution = self._execution(key='redispatch-exec')
        AutomationExecution.objects.filter(pk=execution.pk).update(dispatch_failed=True)
        call_command('requeue_stale_executions', stdout=StringIO())
        execution.refresh_from_db()
        self.assertTrue(execution.dispatch_failed)
        dispatch.assert_called_once_with(execution.pk)


class ScheduledRecoveryTests(ReliabilityFixtures):
    """Celery Beat wiring and idempotency for automatic stale recovery."""

    def test_beat_schedule_runs_recovery_every_five_minutes(self):
        entry = settings.CELERY_BEAT_SCHEDULE[
            'recover-stale-automation-executions-every-5-minutes'
        ]
        self.assertEqual(entry['task'], recover_stale_executions_task.name)
        self.assertEqual(entry['task'], 'automation.recover_stale_executions')
        self.assertEqual(entry['schedule'], 300.0)

    @patch('automation.tasks.run_recovery')
    def test_scheduled_task_invokes_recovery_with_limit(self, recovery_mock):
        recovery_mock.return_value = {'candidates': 0, 'requeued': []}

        summary = recover_stale_executions_task.run(limit=25)

        self.assertEqual(summary, {'candidates': 0, 'requeued': []})
        self.assertEqual(recovery_mock.call_args.kwargs['limit'], 25)
        self.assertIn('stdout', recovery_mock.call_args.kwargs)

    @patch('automation.tasks.run_recovery', side_effect=RuntimeError('database unavailable'))
    def test_scheduled_task_logs_and_propagates_failure(self, _recovery_mock):
        with self.assertLogs('automation', level='ERROR') as captured:
            with self.assertRaises(RuntimeError):
                recover_stale_executions_task.run()

        self.assertTrue(
            any('recovery failed' in line.lower() for line in captured.output)
        )

    @patch('automation.management.commands.requeue_stale_executions.dispatch_execution')
    def test_scheduled_task_recovers_stale_running_execution(self, dispatch):
        execution = self._execution(key='scheduled-stale-exec')
        old = timezone.now() - timedelta(seconds=3600)
        AutomationExecution.objects.filter(pk=execution.pk).update(
            status='running',
            worker_token='dead-worker',
            attempt_count=1,
            started_at=old,
            last_heartbeat_at=old,
        )

        summary = recover_stale_executions_task.run()

        dispatch.assert_called_once_with(execution.pk)
        execution.refresh_from_db()
        self.assertEqual(execution.status, 'queued')
        self.assertEqual(execution.worker_token, '')
        self.assertEqual(summary['requeued'], [execution.pk])

    @patch('automation.management.commands.requeue_stale_executions.dispatch_execution')
    def test_duplicate_recovery_invocation_dispatches_undelivered_row_once(self, dispatch):
        execution = self._execution(key='duplicate-recovery-exec')
        AutomationExecution.objects.filter(pk=execution.pk).update(dispatch_failed=True)

        first = run_recovery(limit=100, stdout=StringIO())
        second = run_recovery(limit=100, stdout=StringIO())

        dispatch.assert_called_once_with(execution.pk)
        self.assertEqual(first['requeued'], [execution.pk])
        self.assertEqual(second['candidates'], 0)
        execution.refresh_from_db()
        self.assertEqual(execution.status, 'queued')
        self.assertFalse(execution.dispatch_failed)

    @patch('automation.management.commands.requeue_stale_executions.dispatch_execution')
    def test_scheduled_recovery_never_replays_unresolved_action(self, dispatch):
        execution = self._execution(key='scheduled-review-exec')
        old = timezone.now() - timedelta(seconds=3600)
        AutomationExecution.objects.filter(pk=execution.pk).update(
            status='running',
            worker_token='dead-worker',
            attempt_count=1,
            started_at=old,
            last_heartbeat_at=old,
        )
        action = ActionExecution.objects.create(
            execution=execution,
            workflow_version=execution.workflow_version,
            action_index=0,
            action_key='v1:0:email',
            action_type='email',
            idempotency_key='act-scheduled-review',
            state='running',
            worker_token='dead-worker',
            result_metadata={'failure_phase': 'post_send'},
        )

        summary = recover_stale_executions_task.run()

        dispatch.assert_not_called()
        execution.refresh_from_db()
        action.refresh_from_db()
        self.assertEqual(execution.status, 'failed')
        self.assertEqual(execution.failure_code, 'action_outcome_unknown')
        self.assertEqual(execution.worker_token, '')
        self.assertEqual(action.state, 'needs_review')
        self.assertEqual(summary['reviewed'], [execution.pk])


class OperatorRetrySafetyTests(ReliabilityFixtures):
    def _failed_internal_execution(self, key='retry-exec', *, count=0):
        execution = self._execution(internal=True, key=key)
        AutomationExecution.objects.filter(pk=execution.pk).update(
            status='failed',
            failure_code='http_transport_error',
            error_message='Transport failed for token abc123',
            operator_retry_count=count,
            attempt_count=3,
            current_step=2,
        )
        execution.refresh_from_db()
        return execution

    @patch('automation.services.dispatch_execution')
    def test_retry_is_bounded_auditable_and_retains_last_failure(self, dispatch):
        execution = self._failed_internal_execution()
        self.assertIsNone(retry_blockers(execution))

        first, _ = retry_internal_execution(
            execution=execution,
            requested_by=self.staff,
            confirmation=SIDE_EFFECT_CONFIRMATION,
        )
        first.refresh_from_db()
        self.assertEqual(first.status, 'queued')
        self.assertEqual(first.operator_retry_count, 1)
        self.assertEqual(first.attempt_count, 0)
        self.assertEqual(first.failure_code, 'http_transport_error')
        self.assertEqual(first.error_message, 'Transport failed for token abc123')
        self.assertEqual(first.failure_history[-1]['event'], 'operator_retry')
        self.assertTrue(
            ExecutionLog.objects.filter(execution=first, payload__event='operator_retry').exists()
        )

        AutomationExecution.objects.filter(pk=first.pk).update(status='failed')
        first.refresh_from_db()
        second, _ = retry_internal_execution(
            execution=first,
            requested_by=self.staff,
            confirmation=SIDE_EFFECT_CONFIRMATION,
        )
        second.refresh_from_db()
        self.assertEqual(second.operator_retry_count, 2)

        AutomationExecution.objects.filter(pk=second.pk).update(status='failed')
        second.refresh_from_db()
        self.assertIn('limit reached', retry_blockers(second))
        with self.assertRaises(ExecutionRejected) as caught:
            retry_internal_execution(execution=second, requested_by=self.staff)
        self.assertEqual(caught.exception.code, 'retry_not_eligible')
        self.assertEqual(dispatch.call_count, 2)

    @patch('automation.services.dispatch_execution', side_effect=RuntimeError)
    @override_settings(AUTOMATION_MAX_OPERATOR_RETRIES=1)
    def test_retry_dispatch_failure_marks_row_for_recovery(self, _dispatch):
        execution = self._failed_internal_execution(key='retry-dispatch-fail')
        with self.assertRaises(ExecutionRejected):
            retry_internal_execution(
                execution=execution,
                requested_by=self.staff,
                confirmation=SIDE_EFFECT_CONFIRMATION,
            )
        execution.refresh_from_db()
        self.assertEqual(execution.status, 'queued')
        self.assertTrue(execution.dispatch_failed)

    def test_browser_and_non_transient_failures_are_never_retried(self):
        execution = self._failed_internal_execution(key='browser-retry')
        version = execution.workflow_version
        original_config = version.config
        version.config = {
            'steps': [{
                'type': 'navigate',
                'config': {'url': 'https://example.test/', 'destination_id': 1},
            }],
        }
        version.save(update_fields=['config'])
        execution.refresh_from_db()
        self.assertIn('Browser workflows cannot be retried', retry_blockers(execution))

        version.config = original_config
        version.save(update_fields=['config'])
        non_browser = self._failed_internal_execution(key='non-transient-retry')
        AutomationExecution.objects.filter(pk=non_browser.pk).update(
            failure_code='workflow_not_active',
        )
        non_browser.refresh_from_db()
        self.assertIn('not a transient transport failure', retry_blockers(non_browser))


class SecurityAndMonitoringTests(TestCase):
    @patch('automation.security.ssrf.validate_outbound_url', side_effect=lambda url, **kwargs: url)
    @patch('automation.security.ssrf.socket.getaddrinfo', side_effect=lambda *a, **k: [_address('93.184.216.34')])
    @patch('automation.security.ssrf.requests.request')
    def test_credentials_are_dropped_on_cross_host_redirect(self, request, _resolve, _validate):
        first = FakeResponse(
            302,
            {'Location': 'https://other.example.test/callback'},
        )
        second = FakeResponse(200, {'Content-Type': 'application/json'})
        request.side_effect = [first, second]

        safe_http_request(
            'POST',
            'https://first.example.test/hook',
            headers={
                'Authorization': 'Bearer super-secret',
                'X-Api-Key': 'key-secret',
                'Accept': 'application/json',
            },
            sensitive_headers={'x-api-key'},
        )

        self.assertEqual(request.call_count, 2)
        redirected_headers = request.call_args_list[1].kwargs['headers']
        self.assertNotIn('Authorization', redirected_headers)
        self.assertNotIn('X-Api-Key', redirected_headers)
        self.assertEqual(redirected_headers['Accept'], 'application/json')
        self.assertEqual(request.call_args_list[0].kwargs['headers']['Authorization'], 'Bearer super-secret')

    @override_settings(AUTOMATION_STALE_EXECUTION_SECONDS=60)
    def test_dashboard_metrics_surface_stuck_and_undelivered_rows(self):
        staff = _make_staff('metrics-staff')
        customer = make_customer(staff, name='Metrics Corp')
        workflow = make_workflow(customer, user=staff)
        workflow.managed_internally = True
        workflow.save(update_fields=['managed_internally'])
        execution = enqueue_workflow_execution(
            workflow,
            context=AutomationExecution.CONTEXT_INTERNAL,
            client=customer,
            requested_by=staff,
            execution_key='metrics-exec',
            dispatch=False,
        )[0]
        old = timezone.now() - timedelta(seconds=3600)
        AutomationExecution.objects.filter(pk=execution.pk).update(
            status='running', last_heartbeat_at=old,
        )

        metrics = compute_dashboard_metrics(internal_execution_queryset())
        self.assertEqual(metrics['stuck_executions'], 1)
        self.assertEqual(metrics['attention_executions'], 1)

    def test_healthcheck_is_non_mutating_and_reports_optional_checks(self):
        owner = make_user('health-owner')
        customer = make_customer(owner, name='Health Corp')
        plan = make_plan('health-plan', limit=1)
        make_subscription(customer, plan)
        make_workflow(customer, user=owner)

        with tempfile.TemporaryDirectory() as artifact_root:
            before = AutomationExecution.objects.count()
            with override_settings(
                AUTOMATION_ARTIFACT_ROOT=artifact_root,
                AUTOMATION_CREDENTIAL_ENCRYPTION_KEY=TEST_FERNET_KEY,
                AUTOMATION_EXECUTION_MODE='inline',
            ), patch(
                'automation.management.commands.automation_healthcheck.'
                '_writable_directory_for_browser_worker',
                return_value=True,
            ):
                out = StringIO()
                call_command('automation_healthcheck', '--json', stdout=out)
            self.assertEqual(AutomationExecution.objects.count(), before)
            report = out.getvalue()
            self.assertIn('"database"', report)
            self.assertIn('"artifact_storage"', report)
            self.assertIn('"browser_worker"', report)
