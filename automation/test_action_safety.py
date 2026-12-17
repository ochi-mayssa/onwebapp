"""Phase 5.1 tests for durable action identity and side-effect protection."""

from __future__ import annotations

from datetime import timedelta
from io import StringIO
from unittest.mock import patch

from cryptography.fernet import Fernet
from django.core.management import call_command
from django.test import TestCase, override_settings
from django.utils import timezone

from .execution.action_state import begin_action, complete_action, fail_action
from .execution.engine import enqueue_workflow_execution, run_execution
from .execution.errors import (
    AutomationExecutionError,
    ExecutionConfigurationError,
    ExecutionRejected,
    ExecutionTimeout,
)
from .models import ActionExecution, AutomationExecution, IntegrationConnection
from .operations import compute_dashboard_metrics, internal_execution_queryset, needs_review_queryset
from .security.ssrf import OutboundRequestError, SafeHTTPResponse
from .services import SIDE_EFFECT_CONFIRMATION, retry_internal_execution
from .testing import make_customer, make_plan, make_subscription, make_user, make_workflow

TEST_FERNET_KEY = Fernet.generate_key().decode()


class FakeResponse:
    def __init__(self, status_code, headers=None, body=b'{}'):
        self.status_code = status_code
        self.headers = headers or {}
        self.content = body

    def iter_content(self, chunk_size=8192):
        return iter([self.content])

    def close(self):
        pass


class RaisingActionHandler:
    """Minimal handler double that raises after ``begin_action`` has leased."""

    def __init__(self, exc, *, on_execute=None):
        self.exc = exc
        self.on_execute = on_execute
        self.calls = 0

    def execute(self, config, context):
        self.calls += 1
        if self.on_execute is not None:
            self.on_execute(context)
        raise self.exc


@override_settings(
    AUTOMATION_EXECUTION_MODE='inline',
    AUTOMATION_CREDENTIAL_ENCRYPTION_KEY=TEST_FERNET_KEY,
    AUTOMATION_RETRY_BACKOFF_SECONDS=0,
    AUTOMATION_ALLOW_PRIVATE_OUTBOUND=False,
)
class ActionSafetyFixtures(TestCase):
    def setUp(self):
        self.owner = make_user('action-owner')
        self.staff = make_user('action-staff')
        self.staff.is_staff = True
        self.staff.is_superuser = True
        self.staff.save(update_fields=['is_staff', 'is_superuser'])
        self.customer = make_customer(self.owner, name='Action Safety Corp')
        self.plan = make_plan('action-plan', limit=50)
        make_subscription(self.customer, self.plan)
        self.workflow = make_workflow(self.customer, user=self.staff)
        self.connection = IntegrationConnection.objects.create(
            customer=self.customer,
            name='Action API',
            provider='custom',
            status='active',
        )
        self.connection.set_credentials({'token': 'action-token'})
        self.connection.save()

    def _internal_workflow(self):
        self.workflow.managed_internally = True
        self.workflow.save(update_fields=['managed_internally'])
        return self.workflow

    def _set_http_config(self, *, method='POST', **extra):
        config = {
            'method': method,
            'url': 'https://api.example.test/hook',
            'connection_id': self.connection.pk,
        }
        config.update(extra)
        version = self.workflow.versions.filter(approved=True).order_by('-version_number').first()
        version.config = {'steps': [{'type': 'http_request', 'config': config}]}
        version.save(update_fields=['config'])

    def _execution(self, *, key, internal=False):
        return enqueue_workflow_execution(
            self._internal_workflow() if internal else self.workflow,
            context=(
                AutomationExecution.CONTEXT_INTERNAL if internal
                else AutomationExecution.CONTEXT_CUSTOMER
            ),
            client=self.customer,
            requested_by=self.staff if internal else self.owner,
            execution_key=key,
            dispatch=False,
        )[0]


class ActionIdentityTests(ActionSafetyFixtures):
    @patch('automation.execution.actions.safe_http_request')
    def test_identity_is_stable_across_duplicate_delivery(self, request_mock):
        request_mock.return_value = SafeHTTPResponse(200, 'https://api.example.test/hook', {'Content-Type': 'application/json'}, b'{}')
        self._set_http_config()
        execution = self._execution(key='identity-exec')

        run_execution(execution.pk)
        run_execution(execution.pk)  # duplicate Celery delivery

        request_mock.assert_called_once()
        action = ActionExecution.objects.get(execution=execution, action_index=0)
        self.assertEqual(action.attempt, 1)
        self.assertEqual(action.state, 'succeeded')
        self.assertTrue(action.idempotency_key.startswith('act-'))
        self.assertEqual(action.idempotency_key, request_mock.call_args.kwargs['headers']['idempotency-key'])

    @patch('automation.execution.actions.safe_http_request')
    @override_settings(AUTOMATION_MAX_EXECUTION_ATTEMPTS=2)
    def test_idempotency_key_is_reused_on_safe_pre_send_retry(self, request_mock):
        request_mock.side_effect = [
            OutboundRequestError('connect timeout', retryable=True, phase='pre_send'),
            SafeHTTPResponse(200, 'https://api.example.test/hook', {'Content-Type': 'application/json'}, b'{}'),
        ]
        self._set_http_config(retry_safety='provider_idempotency')
        execution = self._execution(key='stable-key-retry')

        result = run_execution(execution.pk)
        self.assertEqual(result['status'], 'succeeded')
        self.assertEqual(request_mock.call_count, 2)
        keys = [call.kwargs['headers']['idempotency-key'] for call in request_mock.call_args_list]
        self.assertEqual(keys[0], keys[1])
        action = ActionExecution.objects.get(execution=execution, action_index=0)
        self.assertEqual(action.attempt, 2)
        self.assertEqual(action.state, 'succeeded')
        self.assertTrue(action.result_metadata['provider_idempotency_support'])

    @patch('automation.execution.engine._claim_execution')
    @patch('automation.execution.actions.safe_http_request')
    @override_settings(AUTOMATION_MAX_EXECUTION_ATTEMPTS=3)
    def test_retry_exhausted_uses_last_owned_token(self, request_mock, claim_mock):
        request_mock.side_effect = OutboundRequestError(
            'connect timeout', retryable=True, phase='pre_send',
        )
        claim_calls = {'count': 0}

        def fake_claim(execution_id, max_attempts):
            claim_calls['count'] += 1
            if claim_calls['count'] == 1:
                AutomationExecution.objects.filter(pk=execution_id).update(
                    status='running', worker_token='owned-token',
                    attempt_count=1, started_at=timezone.now(),
                    last_heartbeat_at=timezone.now(),
                )
                return 'owned-token', None
            return None, 'retry_exhausted'

        claim_mock.side_effect = fake_claim
        self._set_http_config(retry_safety='safe')
        execution = self._execution(key='exhausted-token-exec')

        result = run_execution(execution.pk)
        self.assertEqual(result['failure_code'], 'retry_exhausted')
        self.assertEqual(request_mock.call_count, 1)

        execution.refresh_from_db()
        self.assertEqual(execution.status, 'failed')
        self.assertEqual(execution.worker_token, 'owned-token')
        self.assertEqual(execution.failure_history[-1]['code'], 'retry_exhausted')
        self.assertEqual(execution.failure_history[-1]['event'], 'terminal_failure')

        action = ActionExecution.objects.get(execution=execution, action_index=0)
        self.assertEqual(action.state, 'failed')
        self.assertEqual(action.failure_classification, 'pre_send')
        self.assertEqual(action.failure_code, 'http_transport_error')
        self.assertEqual(action.worker_token, '')

    @patch('automation.execution.actions.safe_http_request')
    def test_mutating_action_without_retry_policy_is_not_auto_retried(self, request_mock):
        request_mock.side_effect = OutboundRequestError(
            'connect timeout', retryable=True, phase='pre_send',
        )
        self._set_http_config()
        execution = self._execution(key='no-retry-policy')

        result = run_execution(execution.pk)
        self.assertEqual(result['status'], 'failed')
        self.assertEqual(request_mock.call_count, 1)
        action = ActionExecution.objects.get(execution=execution, action_index=0)
        self.assertEqual(action.state, 'failed')
        self.assertEqual(action.failure_classification, 'pre_send')
        self.assertEqual(action.attempt, 1)

    @patch('automation.execution.actions.safe_http_request')
    @override_settings(AUTOMATION_MAX_EXECUTION_ATTEMPTS=2)
    def test_get_behavior_is_preserved(self, request_mock):
        request_mock.side_effect = [
            SafeHTTPResponse(500, 'https://api.example.test/hook', {}, b'{}'),
            SafeHTTPResponse(200, 'https://api.example.test/hook', {'Content-Type': 'application/json'}, b'{}'),
        ]
        self._set_http_config(method='GET')
        execution = self._execution(key='get-retry')

        result = run_execution(execution.pk)
        self.assertEqual(result['status'], 'succeeded')
        self.assertEqual(request_mock.call_count, 2)
        action = ActionExecution.objects.get(execution=execution, action_index=0)
        self.assertEqual(action.result_metadata['retry_safety'], 'safe')

    @patch('automation.security.ssrf.validate_outbound_url', side_effect=lambda url, **kwargs: url)
    @patch('automation.security.ssrf.socket.getaddrinfo')
    @patch('automation.security.ssrf.requests.request')
    def test_cross_origin_redirect_drops_idempotency_key(self, request_mock, resolve_mock, _validate):
        resolve_mock.return_value = [(2, 1, 6, '', ('93.184.216.34', 443), 0, 0)]
        request_mock.side_effect = [
            FakeResponse(302, {'Location': 'https://other.example.test/callback'}),
            FakeResponse(200, {'Content-Type': 'application/json'}),
        ]
        self._set_http_config()
        execution = self._execution(key='redirect-key')

        run_execution(execution.pk)
        self.assertEqual(request_mock.call_count, 2)
        first_headers = request_mock.call_args_list[0].kwargs['headers']
        second_headers = request_mock.call_args_list[1].kwargs['headers']
        self.assertIn('idempotency-key', first_headers)
        self.assertNotIn('idempotency-key', second_headers)
        self.assertNotIn('authorization', second_headers)


class CrashPointTests(ActionSafetyFixtures):
    @patch('automation.management.commands.requeue_stale_executions.dispatch_execution')
    def test_crash_before_external_request_is_safe_to_requeue(self, dispatch):
        execution = self._execution(key='before-send')
        old = timezone.now() - timedelta(seconds=3600)
        AutomationExecution.objects.filter(pk=execution.pk).update(
            status='running', worker_token='dead-worker',
            started_at=old, last_heartbeat_at=old,
        )
        ActionExecution.objects.create(
            execution=execution,
            workflow_version=execution.workflow_version,
            action_index=0,
            action_key='v1:0:http_request',
            action_type='http_request',
            idempotency_key='act-before-send',
            state='pending',
        )

        call_command('requeue_stale_executions', stdout=StringIO())
        dispatch.assert_called_once_with(execution.pk)
        execution.refresh_from_db()
        action = ActionExecution.objects.get(execution=execution, action_index=0)
        self.assertEqual(execution.status, 'queued')
        self.assertEqual(action.state, 'pending')

    @patch('automation.management.commands.requeue_stale_executions.dispatch_execution')
    def test_crash_after_request_transmission_is_review_only(self, dispatch):
        execution = self._execution(key='after-send')
        old = timezone.now() - timedelta(seconds=3600)
        AutomationExecution.objects.filter(pk=execution.pk).update(
            status='running', worker_token='dead-worker',
            started_at=old, last_heartbeat_at=old,
        )
        action = ActionExecution.objects.create(
            execution=execution,
            workflow_version=execution.workflow_version,
            action_index=0,
            action_key='v1:0:http_request',
            action_type='http_request',
            idempotency_key='act-after-send',
            state='running',
            worker_token='dead-worker',
            result_metadata={'http_method': 'POST', 'retry_safety': 'unspecified'},
        )

        call_command('requeue_stale_executions', stdout=StringIO())
        dispatch.assert_not_called()
        execution.refresh_from_db()
        action.refresh_from_db()
        self.assertEqual(execution.status, 'failed')
        self.assertEqual(execution.failure_code, 'action_outcome_unknown')
        self.assertEqual(action.state, 'needs_review')

    @patch('automation.execution.actions._send_email')
    def test_success_then_checkpoint_failure_is_not_replayed(self, send_email):
        execution = self._execution(key='checkpoint-loss')

        def owned_update(execution_id, token, **values):
            return 'result' not in values

        with patch('automation.execution.engine._owned_update', side_effect=owned_update):
            first = run_execution(execution.pk)
        self.assertTrue(first['duplicate'])
        action = ActionExecution.objects.get(execution=execution, action_index=0)
        self.assertEqual(action.state, 'succeeded')

        # Simulate loss of the first worker and a later recovery delivery.
        old = timezone.now() - timedelta(seconds=3600)
        AutomationExecution.objects.filter(pk=execution.pk).update(
            last_heartbeat_at=old, worker_token='dead-worker',
        )
        second = run_execution(execution.pk)
        self.assertEqual(second['status'], 'succeeded')
        send_email.assert_called_once()

    @patch('automation.execution.actions._send_email')
    def test_uncertain_action_is_not_replayed_by_engine(self, send_email):
        execution = self._execution(key='unknown-engine')
        old = timezone.now() - timedelta(seconds=3600)
        AutomationExecution.objects.filter(pk=execution.pk).update(
            status='running', worker_token='dead-worker',
            started_at=old, last_heartbeat_at=old,
        )
        ActionExecution.objects.create(
            execution=execution,
            workflow_version=execution.workflow_version,
            action_index=0,
            action_key='v1:0:email',
            action_type='email',
            idempotency_key='act-unknown-engine',
            state='outcome_unknown',
            failure_classification='post_send_unknown',
        )

        result = run_execution(execution.pk)
        self.assertEqual(result['failure_code'], 'action_outcome_unknown')
        send_email.assert_not_called()
        action = ActionExecution.objects.get(execution=execution, action_index=0)
        self.assertEqual(action.state, 'needs_review')


class ActionLeaseRecoveryTests(ActionSafetyFixtures):
    def _action(
        self,
        execution,
        *,
        index=0,
        state='running',
        token='',
        metadata=None,
    ):
        return ActionExecution.objects.create(
            execution=execution,
            workflow_version=execution.workflow_version,
            action_index=index,
            action_key=f'v1:{index}:http_request',
            action_type='http_request',
            idempotency_key=f'act-lease-{execution.pk}-{index}',
            state=state,
            worker_token=token,
            attempt=1 if state == 'running' else 0,
            result_metadata=metadata if metadata is not None else {
                'retry_safety': 'provider_idempotency',
            },
        )

    def test_retryable_failure_releases_lease_and_blocks_stale_updates(self):
        execution = self._execution(key='lease-release-exec')
        action = self._action(execution, token='old-worker')

        failed = fail_action(
            action, 'old-worker',
            code='transport_error', classification='pre_send',
        )
        self.assertEqual(failed.state, 'failed')
        self.assertEqual(failed.worker_token, '')

        acquired, blocker = begin_action(failed, 'new-worker')
        self.assertIsNone(blocker)
        self.assertEqual(acquired.state, 'running')
        self.assertEqual(acquired.worker_token, 'new-worker')
        self.assertEqual(acquired.attempt, 2)

        self.assertFalse(complete_action(acquired, 'old-worker', {'sent': True}))
        self.assertIsNone(fail_action(
            acquired, 'old-worker',
            code='stale-worker', classification='pre_send',
        ))
        acquired.refresh_from_db()
        self.assertEqual(acquired.state, 'running')
        self.assertEqual(acquired.worker_token, 'new-worker')

        self.assertTrue(complete_action(acquired, 'new-worker', {'sent': True}))

    @patch('automation.management.commands.requeue_stale_executions.dispatch_execution')
    def test_recovery_invalidates_legacy_failed_lease_and_allows_acquire(self, dispatch):
        execution = self._execution(key='legacy-lease-exec')
        old = timezone.now() - timedelta(seconds=3600)
        AutomationExecution.objects.filter(pk=execution.pk).update(
            status='running', worker_token='dead-worker',
            started_at=old, last_heartbeat_at=old,
        )
        action = self._action(execution, state='failed', token='dead-worker')

        call_command('requeue_stale_executions', stdout=StringIO())

        dispatch.assert_called_once_with(execution.pk)
        action.refresh_from_db()
        self.assertEqual(action.state, 'failed')
        self.assertEqual(action.worker_token, '')

        acquired, blocker = begin_action(action, 'new-worker')
        self.assertIsNone(blocker)
        self.assertEqual(acquired.worker_token, 'new-worker')

    def test_ambiguous_action_states_are_not_auto_releasable(self):
        execution = self._execution(key='ambiguous-lease-exec')
        for index, state in enumerate(('outcome_unknown', 'needs_review')):
            action = self._action(execution, index=index, state=state, token='old-worker')
            record, blocker = begin_action(action, 'new-worker')
            self.assertEqual(blocker, 'review')
            self.assertEqual(record.state, state)
            self.assertEqual(record.worker_token, 'old-worker')

    @patch('automation.services.dispatch_execution')
    def test_operator_confirmation_still_required_after_failed_lease_release(self, dispatch):
        execution = self._execution(key='operator-release-exec', internal=True)
        AutomationExecution.objects.filter(pk=execution.pk).update(
            status='failed', failure_code='http_transport_error', attempt_count=1,
        )
        action = self._action(execution, state='failed', token='')
        execution.refresh_from_db()

        with self.assertRaises(ExecutionRejected):
            retry_internal_execution(execution=execution, requested_by=self.staff)
        dispatch.assert_not_called()

        retried, _ = retry_internal_execution(
            execution=execution,
            requested_by=self.staff,
            confirmation=SIDE_EFFECT_CONFIRMATION,
        )
        action.refresh_from_db()
        self.assertEqual(retried.status, 'queued')
        self.assertEqual(action.state, 'pending')
        self.assertEqual(action.worker_token, '')
        dispatch.assert_called_once_with(execution.pk)


class ActionLeaseFinalizationTests(ActionSafetyFixtures):
    """Every post-begin_action exception path must release its own lease."""

    def _run_with_handler(self, key, exc, *, on_execute=None):
        execution = self._execution(key=key)
        handler = RaisingActionHandler(exc, on_execute=on_execute)
        with patch('automation.execution.engine.get_action', return_value=handler):
            result = run_execution(execution.pk)
        execution.refresh_from_db()
        action = ActionExecution.objects.get(execution=execution, action_index=0)
        return execution, action, result

    def test_timeout_finalizes_active_lease_as_unknown(self):
        execution, action, result = self._run_with_handler(
            'finalize-timeout',
            ExecutionTimeout('Execution exceeded its time limit.'),
        )

        self.assertEqual(result['status'], 'timed_out')
        self.assertEqual(execution.status, 'timed_out')
        self.assertEqual(action.state, 'outcome_unknown')
        self.assertEqual(action.failure_classification, 'post_send_unknown')
        self.assertEqual(action.failure_code, 'execution_timeout')
        self.assertEqual(action.result_metadata['failure_phase'], 'post_send_unknown')
        self.assertTrue(action.worker_token)

    def test_configuration_error_releases_lease(self):
        execution, action, result = self._run_with_handler(
            'finalize-config',
            ExecutionConfigurationError('Handler rejected its configuration.'),
        )

        self.assertEqual(result['status'], 'failed')
        self.assertEqual(result['failure_code'], 'invalid_configuration')
        self.assertEqual(execution.failure_code, 'invalid_configuration')
        self.assertEqual(action.state, 'failed')
        self.assertEqual(action.failure_classification, 'configuration')
        self.assertEqual(action.failure_code, 'invalid_configuration')
        self.assertEqual(action.result_metadata['failure_phase'], 'configuration')
        self.assertEqual(action.worker_token, '')

    def test_automation_error_finalizes_active_lease_as_unknown(self):
        execution, action, result = self._run_with_handler(
            'finalize-automation',
            AutomationExecutionError('handler failed', code='handler_error'),
        )

        self.assertEqual(result['status'], 'failed')
        self.assertEqual(result['failure_code'], 'handler_error')
        self.assertEqual(action.state, 'outcome_unknown')
        self.assertEqual(action.failure_classification, 'post_send_unknown')
        self.assertEqual(action.failure_code, 'handler_error')
        self.assertEqual(action.result_metadata['failure_phase'], 'post_send_unknown')
        self.assertTrue(action.worker_token)

    def test_unexpected_exception_finalizes_active_lease_as_unknown(self):
        execution, action, result = self._run_with_handler(
            'finalize-unexpected',
            RuntimeError('connection dropped after send'),
        )

        self.assertEqual(result['status'], 'failed')
        self.assertEqual(result['failure_code'], 'unexpected_error')
        self.assertEqual(execution.failure_code, 'unexpected_error')
        self.assertEqual(action.state, 'outcome_unknown')
        self.assertEqual(action.failure_classification, 'post_send_unknown')
        self.assertEqual(action.failure_code, 'unexpected_error')
        self.assertEqual(action.result_metadata['failure_phase'], 'post_send_unknown')
        self.assertTrue(action.worker_token)

    def test_ownership_change_before_finalization_is_not_overwritten(self):
        def takeover(context):
            ActionExecution.objects.filter(pk=context.action_state_id).update(
                state='running',
                worker_token='replacement-worker',
                attempt=2,
                failure_code='',
                failure_classification='',
            )

        execution, action, result = self._run_with_handler(
            'finalize-takeover',
            ExecutionTimeout('Execution exceeded its time limit.'),
            on_execute=takeover,
        )

        self.assertEqual(result['status'], 'timed_out')
        self.assertEqual(action.state, 'running')
        self.assertEqual(action.worker_token, 'replacement-worker')
        self.assertEqual(action.attempt, 2)
        self.assertEqual(action.failure_code, '')
        self.assertEqual(action.failure_classification, '')

    def test_action_already_finalized_by_another_worker_stays_succeeded(self):
        def finalize_elsewhere(context):
            ActionExecution.objects.filter(pk=context.action_state_id).update(
                state='succeeded',
                worker_token='replacement-worker',
                failure_code='',
                failure_classification='',
                result_metadata={'finalized_by': 'replacement-worker'},
            )

        execution, action, result = self._run_with_handler(
            'finalize-succeeded',
            RuntimeError('stale worker crashed after the side effect'),
            on_execute=finalize_elsewhere,
        )

        self.assertEqual(result['status'], 'failed')
        self.assertEqual(action.state, 'succeeded')
        self.assertEqual(action.worker_token, 'replacement-worker')
        self.assertEqual(action.failure_code, '')
        self.assertEqual(action.failure_classification, '')
        self.assertEqual(action.result_metadata, {'finalized_by': 'replacement-worker'})


class EmailSafetyTests(ActionSafetyFixtures):
    @patch('automation.execution.actions._send_email')
    def test_confirmed_acceptance_records_message_identifier(self, send_email):
        send_email.return_value = {
            'accepted_count': 1,
            'client_message_id': '<abc@onwebapp.invalid>',
        }
        execution = self._execution(key='email-accepted')

        result = run_execution(execution.pk)
        self.assertEqual(result['status'], 'succeeded')
        action = ActionExecution.objects.get(execution=execution, action_index=0)
        self.assertEqual(action.state, 'succeeded')
        self.assertEqual(action.result_metadata['delivery_acceptance'], 'accepted_by_provider')
        self.assertEqual(action.result_metadata['client_message_id'], '<abc@onwebapp.invalid>')
        self.assertNotIn('to', action.result_metadata)

    @patch('automation.execution.actions._send_email')
    def test_ambiguous_smtp_failure_is_not_retried(self, send_email):
        send_email.side_effect = RuntimeError('connection lost after DATA')
        execution = self._execution(key='email-unknown')

        result = run_execution(execution.pk)
        self.assertEqual(result['failure_code'], 'email_delivery_outcome_unknown')
        self.assertEqual(send_email.call_count, 1)
        execution.refresh_from_db()
        self.assertEqual(execution.attempt_count, 1)
        action = ActionExecution.objects.get(execution=execution, action_index=0)
        self.assertEqual(action.state, 'outcome_unknown')
        self.assertEqual(action.failure_classification, 'post_send_unknown')


class OperatorAndRecoveryTests(ActionSafetyFixtures):
    def _failed_internal(self, key='operator-exec'):
        execution = self._execution(key=key, internal=True)
        AutomationExecution.objects.filter(pk=execution.pk).update(
            status='failed',
            failure_code='http_transport_error',
            error_message='Transport failed before send',
            attempt_count=2,
        )
        ActionExecution.objects.create(
            execution=execution,
            workflow_version=execution.workflow_version,
            action_index=0,
            action_key='v1:0:http_request',
            action_type='http_request',
            idempotency_key='act-operator',
            state='failed',
            failure_classification='pre_send',
            result_metadata={'http_method': 'POST'},
        )
        execution.refresh_from_db()
        return execution

    @patch('automation.services.dispatch_execution')
    def test_operator_retry_requires_confirmation_and_staff_authorization(self, dispatch):
        execution = self._failed_internal()
        with self.assertRaises(ExecutionRejected) as caught:
            retry_internal_execution(execution=execution, requested_by=self.staff)
        self.assertEqual(caught.exception.code, 'retry_confirmation_required')
        action = ActionExecution.objects.get(execution=execution, action_index=0)
        self.assertEqual(action.state, 'failed')

        with self.assertRaises(ExecutionRejected) as caught:
            retry_internal_execution(
                execution=execution,
                requested_by=self.owner,
                confirmation=SIDE_EFFECT_CONFIRMATION,
            )
        self.assertEqual(caught.exception.code, 'staff_required')

        retried, _ = retry_internal_execution(
            execution=execution,
            requested_by=self.staff,
            confirmation=SIDE_EFFECT_CONFIRMATION,
        )
        self.assertEqual(retried.status, 'queued')
        self.assertEqual(retried.operator_retry_count, 1)
        dispatch.assert_called_once_with(execution.pk)
        action.refresh_from_db()
        self.assertEqual(action.state, 'pending')
        self.assertEqual(action.idempotency_key, 'act-operator')
        self.assertTrue(action.result_metadata['operator_retried'])
        self.assertEqual(action.result_metadata['previous_state'], 'failed')
        self.assertEqual(action.failure_code, '')

    @patch('automation.services.dispatch_execution')
    def test_confirmed_retry_resets_uncertain_actions_but_keeps_completed_actions(self, dispatch):
        execution = self._execution(key='operator-review', internal=True)
        AutomationExecution.objects.filter(pk=execution.pk).update(
            status='failed',
            failure_code='action_outcome_unknown',
            error_message='An action outcome is unknown.',
            attempt_count=2,
        )
        execution.refresh_from_db()
        done = ActionExecution.objects.create(
            execution=execution,
            workflow_version=execution.workflow_version,
            action_index=0,
            action_key='v1:0:email',
            action_type='email',
            idempotency_key='act-done-operator',
            state='succeeded',
            result_metadata={'delivery_acceptance': 'accepted_by_provider'},
        )
        uncertain = ActionExecution.objects.create(
            execution=execution,
            workflow_version=execution.workflow_version,
            action_index=1,
            action_key='v1:1:http_request',
            action_type='http_request',
            idempotency_key='act-uncertain-operator',
            state='needs_review',
            failure_code='http_outcome_unknown',
            failure_classification='post_send_unknown',
            worker_token='dead-worker',
            result_metadata={'http_method': 'POST'},
        )

        retried, _ = retry_internal_execution(
            execution=execution,
            requested_by=self.staff,
            confirmation=SIDE_EFFECT_CONFIRMATION,
        )
        self.assertEqual(retried.status, 'queued')
        done.refresh_from_db()
        uncertain.refresh_from_db()
        self.assertEqual(done.state, 'succeeded')
        self.assertEqual(done.idempotency_key, 'act-done-operator')
        self.assertEqual(uncertain.state, 'pending')
        self.assertEqual(uncertain.idempotency_key, 'act-uncertain-operator')
        self.assertEqual(uncertain.worker_token, '')
        self.assertEqual(uncertain.failure_code, '')
        self.assertEqual(uncertain.result_metadata['previous_state'], 'needs_review')
        dispatch.assert_called_once_with(execution.pk)

    @patch('automation.management.commands.requeue_stale_executions.dispatch_execution')
    def test_recovery_preserves_completed_actions_and_reviews_uncertain_ones(self, dispatch):
        execution = self._execution(key='mixed-recovery')
        old = timezone.now() - timedelta(seconds=3600)
        AutomationExecution.objects.filter(pk=execution.pk).update(
            status='running', worker_token='old-worker',
            started_at=old, last_heartbeat_at=old,
        )
        ActionExecution.objects.create(
            execution=execution,
            workflow_version=execution.workflow_version,
            action_index=0,
            action_key='v1:0:email',
            action_type='email',
            idempotency_key='act-done',
            state='succeeded',
            result_metadata={'delivery_acceptance': 'accepted_by_provider'},
        )
        uncertain = ActionExecution.objects.create(
            execution=execution,
            workflow_version=execution.workflow_version,
            action_index=1,
            action_key='v1:1:http_request',
            action_type='http_request',
            idempotency_key='act-uncertain',
            state='outcome_unknown',
            failure_code='http_outcome_unknown',
            failure_classification='post_send_unknown',
        )

        call_command('requeue_stale_executions', stdout=StringIO())
        dispatch.assert_not_called()
        execution.refresh_from_db()
        uncertain.refresh_from_db()
        self.assertEqual(execution.status, 'failed')
        self.assertEqual(uncertain.state, 'needs_review')
        done = ActionExecution.objects.get(execution=execution, action_index=0)
        self.assertEqual(done.state, 'succeeded')

    def test_needs_review_metrics_are_internal_only(self):
        internal = self._execution(key='internal-review', internal=True)
        customer_execution = self._execution(key='customer-review')
        for execution in (internal, customer_execution):
            ActionExecution.objects.create(
                execution=execution,
                workflow_version=execution.workflow_version,
                action_index=0,
                action_key=f'v1:0:email-{execution.pk}',
                action_type='email',
                idempotency_key=f'act-review-{execution.pk}',
                state='needs_review',
            )

        queryset = internal_execution_queryset()
        review_ids = list(needs_review_queryset(queryset).values_list('pk', flat=True))
        self.assertEqual(review_ids, [internal.pk])
        metrics = compute_dashboard_metrics(queryset)
        self.assertEqual(metrics['needs_review_executions'], 1)
        self.assertGreaterEqual(metrics['attention_executions'], 1)
