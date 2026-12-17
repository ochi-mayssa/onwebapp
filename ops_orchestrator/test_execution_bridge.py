"""Phase 5 deterministic tests for the human-controlled execution bridge.

Every model-facing call uses the offline ``MockProvider`` through the helper
below, and all database records are synthetic, disposable test data. No real
customer data, no real LLM and no live development database are used.
"""
from __future__ import annotations

import json
from datetime import timedelta
from unittest import mock

from django.contrib.auth import get_user_model
from django.test import TestCase, override_settings
from django.utils import timezone

from automation import tasks as automation_tasks
from automation.execution.engine import run_execution
from automation.execution.errors import ExecutionRejected
from automation.models import AutomationExecution, AutomationWorkflow
from crm.models import Customer
from ops_common.enums import ActorType, ApprovalDecision, ExecutionDispatchStatus, ProposalStatus
from ops_common.exceptions import (
    ApprovalError,
    AuditEventImmutable,
    ExecutionDispatchError,
    ExecutionPolicyError,
    KillSwitchBlocked,
    SchemaValidationError,
)
from ops_governance.audit import AuditEvent, verify_chain
from ops_governance.identity import create_principal
from ops_governance.kill_switch import set_kill_switch
from ops_intelligence.providers.base import ProviderRequest
from ops_intelligence.providers.mock import MockProvider
from ops_monitor.models import ExecutionObservation, OutcomeRecord
from ops_orchestrator import bridge as bridge_module
from ops_orchestrator import services as proposal_services
from ops_orchestrator.bridge import (
    dispatch_approved_proposal,
    pending_proposals_for,
    proposal_detail_for,
    reconcile_execution_dispatch,
)
from ops_orchestrator.execution_policy import (
    ALLOWED_ACTION,
    execution_key_for,
    plan_hash_for,
    validate_execution_parameters,
)
from ops_orchestrator.models import ApprovalRecord, ExecutionIntent
from ops_orchestrator.services import create_proposal, record_decision, submit_proposal, withdraw_proposal

User = get_user_model()


def mock_phase4_output(execution_ref: str) -> dict:
    """Build scripted Phase 4 output with the offline MockProvider only."""
    prompt = (
        f'{execution_ref}:status failed; '
        f'{execution_ref}:failure_code network_connectivity; '
        f'{execution_ref}:attempt_count 1'
    )
    request = ProviderRequest(
        system_prompt='A redacted, read-only Phase 4 analysis prompt.',
        user_prompt=prompt,
        output_schema={'properties': {'findings': {}, 'failure_category': {}}},
        max_output_tokens=512,
    )
    result = MockProvider().generate(request)
    output = dict(result.structured_output)
    if output.get('affected_execution_refs') != [execution_ref]:
        raise AssertionError('MockProvider did not return the expected synthetic execution reference')
    return output


@override_settings(
    OPS_EXECUTION_ENABLED=True,
    OPS_INTELLIGENCE_ENABLED=True,
    AUTOMATION_EXECUTION_MODE='celery',
    AUTOMATION_INTERNAL_REQUIRE_SUBSCRIPTION=False,
    USE_CELERY=False,
)
class Phase5ExecutionBridgeTests(TestCase):
    maxDiff = None

    def setUp(self):
        self.manager = User.objects.create_superuser('phase5-manager', 'manager@example.test', 'secret123')
        self.approver = User.objects.create_superuser('phase5-approver', 'approver@example.test', 'secret123')
        self.second_approver = User.objects.create_superuser('phase5-approver2', 'approver2@example.test', 'secret123')
        self.requester = User.objects.create_user('phase5-requester', 'requester@example.test', 'secret123')
        self.requester_approver = User.objects.create_superuser(
            'phase5-self-approver', 'self@example.test', 'secret123'
        )
        self.unauthorized = User.objects.create_user('phase5-outsider', 'outsider@example.test', 'secret123')

        set_kill_switch(enabled=True, reason='Phase 5 deterministic tests', actor_user=self.manager)

        # The engine classifies save_result as a browser-family action and
        # requires Celery-mode dispatch. Keep the canonical enqueue path but
        # run the published task inline so tests stay deterministic and offline.
        def run_published_task_inline(*args, **kwargs):
            execution_id = args[0] if args else kwargs.get('args', [None])[0]
            return run_execution(execution_id)

        delay_patcher = mock.patch.object(
            automation_tasks.execute_workflow_task, 'delay', side_effect=run_published_task_inline
        )
        apply_async_patcher = mock.patch.object(
            automation_tasks.execute_workflow_task, 'apply_async', side_effect=run_published_task_inline
        )
        delay_patcher.start()
        apply_async_patcher.start()
        self.addCleanup(delay_patcher.stop)
        self.addCleanup(apply_async_patcher.stop)

        self.principal, _ = create_principal(
            'phase5-analyst',
            is_active=True,
            scopes=['automation.read', 'ops.propose'],
            created_by=self.manager,
        )

        self.tenant = Customer.objects.create(name='Phase 5 Tenant', email='tenant@example.test')
        self.other_tenant = Customer.objects.create(name='Phase 5 Other Tenant', email='other@example.test')
        self.execution = self.make_canonical_execution(self.tenant, 'phase5-evidence-a', 'network_connectivity')
        self.other_execution = self.make_canonical_execution(
            self.other_tenant, 'phase5-evidence-b', 'network_connectivity'
        )
        self.ref = f'execution:{self.execution.pk}'
        self.other_ref = f'execution:{self.other_execution.pk}'
        self.output = mock_phase4_output(self.ref)

    # ------------------------------------------------------------------
    # Fixtures
    # ------------------------------------------------------------------
    def make_canonical_execution(self, tenant, key, failure_code):
        workflow = AutomationWorkflow.objects.create(
            customer=tenant,
            title=f'Synthetic internal workflow {key}',
            managed_internally=True,
            status='active',
        )
        return AutomationExecution.objects.create(
            workflow=workflow,
            client=tenant,
            workflow_version=None,
            execution_context=AutomationExecution.CONTEXT_INTERNAL,
            execution_key=key,
            status='failed',
            failure_code=failure_code,
            attempt_count=1,
        )

    def make_proposal(
        self,
        *,
        tenant=None,
        requester=None,
        risk='low',
        plan_overrides=None,
        evidence_refs=None,
        expires_at=None,
    ):
        plan = {
            'analysis_type': 'execution_failure_analysis',
            'findings': self.output['findings'],
            'failure_category': self.output['failure_category'],
            'affected_execution_refs': list(self.output['affected_execution_refs']),
            'evidence_refs': list(self.output['evidence_refs']),
            'summary': self.output['summary'],
            'execution_authorized': False,
        }
        plan.update(plan_overrides or {})
        refs = evidence_refs
        if refs is None:
            refs = list(dict.fromkeys(list(plan['evidence_refs']) + list(plan['affected_execution_refs'])))
        evidence = [
            {'source': 'automation.execution', 'reference': str(ref)[:300]}
            for ref in refs
        ]
        steps = [{
            'order': 1,
            'action': 'human_review',
            'description': 'A human must review the referenced execution evidence.',
        }]
        return create_proposal(
            title='Execution failure analysis for human review',
            summary=str(plan['summary']),
            intent='execution_failure_analysis',
            risk_class=risk,
            reversible=True,
            confidence=0.1,
            tenant=tenant or self.tenant,
            requested_by_human=requester or self.requester,
            proposed_by_principal=self.principal,
            steps=steps,
            evidence=evidence,
            plan=plan,
            correlation_id='phase5-test',
            expires_at=expires_at,
        )

    def make_approved(self, **kwargs):
        proposal = self.make_proposal(**kwargs)
        submit_proposal(proposal, proposal.requested_by_human)
        record_decision(proposal, self.approver, ApprovalDecision.APPROVE)
        proposal.refresh_from_db()
        self.assertEqual(proposal.status, ProposalStatus.APPROVED)
        return proposal

    def audit_events(self, event_type=None, object_type=None):
        queryset = AuditEvent.objects.all()
        if event_type:
            queryset = queryset.filter(event_type=event_type)
        if object_type:
            queryset = queryset.filter(object_type=object_type)
        return list(queryset.order_by('sequence'))

    def assert_no_execution_side_effects(self):
        self.assertEqual(ExecutionIntent.objects.count(), 0)
        self.assertEqual(AutomationWorkflow.objects.filter(title__contains='controlled result').count(), 0)
        self.assertEqual(
            AutomationExecution.objects.exclude(pk=self.execution.pk)
            .exclude(pk=self.other_execution.pk)
            .count(),
            0,
        )

    def make_failed_execution(self, execution_key, workflow, client):
        return AutomationExecution.objects.create(
            workflow=workflow,
            client=client,
            execution_context=AutomationExecution.CONTEXT_INTERNAL,
            execution_key=execution_key,
            status='failed',
            failure_code='invalid_configuration',
            attempt_count=1,
        )

    # ------------------------------------------------------------------
    # 1-8: approval lifecycle
    # ------------------------------------------------------------------
    def test_01_authorized_human_approval_is_recorded_without_dispatch(self):
        proposal = self.make_proposal()
        submit_proposal(proposal, self.requester)

        record = record_decision(proposal, self.approver, ApprovalDecision.APPROVE)
        proposal.refresh_from_db()

        self.assertEqual(proposal.status, ProposalStatus.APPROVED)
        self.assertEqual(proposal.approved_by_id, self.approver.pk)
        self.assertEqual(proposal.approved_plan_hash, plan_hash_for(proposal))
        self.assertEqual(record.plan_version, proposal.plan_version)
        self.assertEqual(record.plan_hash, proposal.approved_plan_hash)
        self.assertEqual(record.policy_decision, 'approved')
        self.assertTrue(record.evidence_refs)
        self.assertEqual(record.approver_user_id_snapshot, self.approver.pk)
        self.assertEqual(self.audit_events('proposal.approved')[-1].decision, ApprovalDecision.APPROVE)
        self.assert_no_execution_side_effects()

    def test_02_unauthorized_user_approval_is_rejected(self):
        proposal = self.make_proposal()
        submit_proposal(proposal, self.requester)

        with self.assertRaises(ApprovalError):
            record_decision(proposal, self.unauthorized, ApprovalDecision.APPROVE)

        proposal.refresh_from_db()
        self.assertEqual(proposal.status, ProposalStatus.SUBMITTED)
        self.assertEqual(ApprovalRecord.objects.filter(proposal=proposal).count(), 0)
        self.assert_no_execution_side_effects()

    def test_03_ai_principal_cannot_approve_or_execute_and_has_no_write_scope(self):
        proposal = self.make_approved()

        self.assertFalse(self.principal.is_authenticated)
        self.assertEqual(self.principal.active_scope_codes(), {'automation.read', 'ops.propose'})
        self.assertFalse(any('write' in code or 'execute' in code for code in self.principal.active_scope_codes()))

        with self.assertRaises(ApprovalError):
            record_decision(proposal, self.principal, ApprovalDecision.APPROVE)
        with self.assertRaises(ApprovalError):
            dispatch_approved_proposal(proposal, actor=self.principal, tenant_id=self.tenant.pk)

        self.assert_no_execution_side_effects()

    def test_04_separation_of_duties_blocks_requester_self_approval(self):
        proposal = self.make_proposal(requester=self.requester_approver)
        submit_proposal(proposal, self.requester_approver)

        with self.assertRaises(ApprovalError):
            record_decision(proposal, self.requester_approver, ApprovalDecision.APPROVE)

        proposal.refresh_from_db()
        self.assertEqual(proposal.status, ProposalStatus.SUBMITTED)
        self.assertEqual(ApprovalRecord.objects.filter(proposal=proposal).count(), 0)

    def test_05_rejection_requires_reason_and_blocks_execution(self):
        proposal = self.make_proposal()
        submit_proposal(proposal, self.requester)

        with self.assertRaises(ApprovalError):
            record_decision(proposal, self.approver, ApprovalDecision.REJECT)

        record = record_decision(
            proposal, self.approver, ApprovalDecision.REJECT, reason='Evidence was insufficient.'
        )
        proposal.refresh_from_db()
        self.assertEqual(proposal.status, ProposalStatus.REJECTED)
        self.assertEqual(proposal.rejection_reason, 'Evidence was insufficient.')
        self.assertEqual(record.reason, 'Evidence was insufficient.')

        with self.assertRaises(ExecutionDispatchError):
            dispatch_approved_proposal(proposal, actor=self.manager, tenant_id=self.tenant.pk)
        self.assert_no_execution_side_effects()

    def test_06_withdrawn_proposal_cannot_execute(self):
        proposal = self.make_proposal()
        submit_proposal(proposal, self.requester)
        withdraw_proposal(proposal, self.requester)
        proposal.refresh_from_db()

        self.assertEqual(proposal.status, ProposalStatus.WITHDRAWN)
        with self.assertRaises(ApprovalError):
            record_decision(proposal, self.approver, ApprovalDecision.APPROVE)
        with self.assertRaises(ExecutionDispatchError):
            dispatch_approved_proposal(proposal, actor=self.manager, tenant_id=self.tenant.pk)
        self.assert_no_execution_side_effects()

    def test_07_expired_proposal_cannot_execute(self):
        proposal = self.make_approved(expires_at=timezone.now() + timedelta(days=1))
        type(proposal).objects.filter(pk=proposal.pk).update(
            expires_at=timezone.now() - timedelta(seconds=1)
        )
        proposal.refresh_from_db()

        with self.assertRaises(ExecutionPolicyError):
            dispatch_approved_proposal(proposal, actor=self.manager, tenant_id=self.tenant.pk)
        self.assert_no_execution_side_effects()

    def test_08_stale_plan_version_cannot_execute(self):
        proposal = self.make_approved()
        proposal.plan['summary'] = 'Materially changed after approval.'
        proposal.save(update_fields=['plan', 'updated_at'])

        with self.assertRaises(ExecutionPolicyError):
            dispatch_approved_proposal(proposal, actor=self.manager, tenant_id=self.tenant.pk)
        self.assert_no_execution_side_effects()

    # ------------------------------------------------------------------
    # 9-13: policy, tenant and gates
    # ------------------------------------------------------------------
    def test_09_invalid_evidence_references_are_rejected_server_side(self):
        proposal = self.make_approved(
            plan_overrides={
                'evidence_refs': [f'{self.other_ref}:status'],
                'affected_execution_refs': [self.other_ref],
            }
        )

        with self.assertRaises(ExecutionPolicyError):
            dispatch_approved_proposal(proposal, actor=self.manager, tenant_id=self.tenant.pk)
        self.assert_no_execution_side_effects()

    def test_10_cross_tenant_access_and_dispatch_are_rejected(self):
        proposal = self.make_approved()

        with self.assertRaises(ApprovalError):
            proposal_detail_for(self.manager, proposal.pk, tenant_id=self.other_tenant.pk)
        self.assertNotIn(
            proposal.pk,
            [item['id'] for item in pending_proposals_for(self.manager, self.other_tenant.pk)],
        )
        with self.assertRaises(ExecutionDispatchError):
            dispatch_approved_proposal(proposal, actor=self.manager, tenant_id=self.other_tenant.pk)
        self.assert_no_execution_side_effects()

    def test_11_invalid_action_type_is_rejected(self):
        proposal = self.make_approved(plan_overrides={'requested_action': 'http_request'})

        with self.assertRaises(ExecutionPolicyError):
            dispatch_approved_proposal(proposal, actor=self.manager, tenant_id=self.tenant.pk)
        self.assert_no_execution_side_effects()

    def test_12_invalid_execution_parameters_are_rejected(self):
        proposal = self.make_approved(plan_overrides={'requested_parameters': {'to': 'outside@example.test'}})

        with self.assertRaises(ExecutionPolicyError):
            dispatch_approved_proposal(proposal, actor=self.manager, tenant_id=self.tenant.pk)
        with self.assertRaises(SchemaValidationError):
            validate_execution_parameters({
                'data': {
                    'phase5_proposal': proposal.pk,
                    'analysis_category': 'unknown',
                    'evidence_count': 1,
                    'summary': 'safe',
                },
                'refs': {},
                'extra': 'not allowed',
            })
        self.assert_no_execution_side_effects()

    def test_13_kill_switch_and_deployment_flag_block_new_dispatch(self):
        proposal = self.make_approved()
        set_kill_switch(enabled=False, reason='operator halted dispatch', actor_user=self.manager)

        with self.assertRaises(KillSwitchBlocked):
            dispatch_approved_proposal(proposal, actor=self.manager, tenant_id=self.tenant.pk)

        set_kill_switch(enabled=True, reason='operator resumed dispatch', actor_user=self.manager)
        with override_settings(OPS_EXECUTION_ENABLED=False):
            with self.assertRaises(KillSwitchBlocked):
                dispatch_approved_proposal(proposal, actor=self.manager, tenant_id=self.tenant.pk)

        self.assert_no_execution_side_effects()

    # ------------------------------------------------------------------
    # 14-18: duplicate, concurrent-shaped and uncertain dispatch
    # ------------------------------------------------------------------
    def test_14_duplicate_approval_requests_are_safe(self):
        proposal = self.make_proposal(risk='high')
        submit_proposal(proposal, self.requester)
        record_decision(proposal, self.approver, ApprovalDecision.APPROVE)
        record_decision(proposal, self.second_approver, ApprovalDecision.APPROVE)

        with self.assertRaises(ApprovalError):
            record_decision(proposal, self.second_approver, ApprovalDecision.APPROVE)

        proposal.refresh_from_db()
        self.assertEqual(proposal.status, ProposalStatus.APPROVED)
        self.assertEqual(ApprovalRecord.objects.filter(proposal=proposal).count(), 2)
        self.assertEqual(len(self.audit_events('proposal.approved')), 1)

    def test_15_duplicate_dispatch_requests_are_safe(self):
        proposal = self.make_approved()
        real_enqueue = bridge_module.enqueue_workflow_execution

        with mock.patch.object(
            bridge_module, 'enqueue_workflow_execution', wraps=real_enqueue
        ) as enqueue_spy:
            first = dispatch_approved_proposal(proposal, actor=self.manager, tenant_id=self.tenant.pk)
            second = dispatch_approved_proposal(proposal, actor=self.manager, tenant_id=self.tenant.pk)

        enqueue_spy.assert_called_once()
        self.assertEqual(first['intent'].pk, second['intent'].pk)
        self.assertEqual(ExecutionIntent.objects.count(), 1)
        self.assertEqual(AutomationExecution.objects.filter(execution_key=first['intent'].execution_key).count(), 1)

    def test_16_concurrent_shaped_dispatch_cannot_execute_twice(self):
        proposal = self.make_approved()
        calls = []

        def first_dispatch(*args, **kwargs):
            calls.append(kwargs)
            execution = AutomationExecution.objects.create(
                workflow=args[0],
                client=kwargs['client'],
                execution_context=AutomationExecution.CONTEXT_INTERNAL,
                execution_key=kwargs['execution_key'],
                status='running',
            )
            return execution, True

        with mock.patch.object(
            bridge_module, 'enqueue_workflow_execution', side_effect=first_dispatch
        ) as enqueue_spy:
            first = dispatch_approved_proposal(proposal, actor=self.manager, tenant_id=self.tenant.pk)
            second = dispatch_approved_proposal(proposal, actor=self.manager, tenant_id=self.tenant.pk)

        enqueue_spy.assert_called_once()
        self.assertEqual(len(calls), 1)
        self.assertEqual(first['intent'].pk, second['intent'].pk)
        self.assertEqual(AutomationExecution.objects.filter(execution_key=first['intent'].execution_key).count(), 1)

    def test_17_crash_between_approval_and_dispatch_does_not_duplicate(self):
        proposal = self.make_approved()

        with mock.patch.object(
            bridge_module, 'enqueue_workflow_execution', side_effect=KeyboardInterrupt('simulated crash')
        ):
            with self.assertRaises(KeyboardInterrupt):
                dispatch_approved_proposal(proposal, actor=self.manager, tenant_id=self.tenant.pk)

        intent = ExecutionIntent.objects.get(proposal=proposal)
        intent.refresh_from_db()
        self.assertEqual(intent.dispatch.status, ExecutionDispatchStatus.DISPATCHING)
        proposal.refresh_from_db()
        self.assertEqual(proposal.status, ProposalStatus.EXECUTING)
        self.assertEqual(AutomationExecution.objects.filter(execution_key=intent.execution_key).count(), 0)

        with mock.patch.object(
            bridge_module, 'enqueue_workflow_execution', side_effect=AssertionError('must not re-enqueue')
        ) as enqueue_spy:
            repeat = dispatch_approved_proposal(proposal, actor=self.manager, tenant_id=self.tenant.pk)

        enqueue_spy.assert_not_called()
        self.assertEqual(repeat['intent'].pk, intent.pk)
        self.assertEqual(AutomationExecution.objects.filter(execution_key=intent.execution_key).count(), 0)

    def test_18_uncertain_dispatch_outcome_is_never_success(self):
        proposal = self.make_approved()

        def uncertain_dispatch(*args, **kwargs):
            AutomationExecution.objects.create(
                workflow=args[0],
                client=kwargs['client'],
                execution_context=AutomationExecution.CONTEXT_INTERNAL,
                execution_key=kwargs['execution_key'],
                status='queued',
                dispatch_failed=True,
            )
            raise ExecutionRejected('Execution queue is unavailable.', code='queue_unavailable')

        with mock.patch.object(
            bridge_module, 'enqueue_workflow_execution', side_effect=uncertain_dispatch
        ) as enqueue_spy:
            result = dispatch_approved_proposal(proposal, actor=self.manager, tenant_id=self.tenant.pk)

        self.assertEqual(result['status'], ExecutionDispatchStatus.UNCERTAIN)
        proposal.refresh_from_db()
        self.assertEqual(proposal.status, ProposalStatus.EXECUTING)
        self.assertTrue(self.audit_events('execution.dispatch_uncertain'))
        self.assertEqual(OutcomeRecord.objects.count(), 0)

        with mock.patch.object(
            bridge_module, 'enqueue_workflow_execution', side_effect=AssertionError('must not replay')
        ) as replay_spy:
            reconciled = reconcile_execution_dispatch(
                result['intent'], actor=self.manager, tenant_id=self.tenant.pk
            )

        replay_spy.assert_not_called()
        self.assertEqual(reconciled['status'], ExecutionDispatchStatus.UNCERTAIN)
        self.assertEqual(enqueue_spy.call_count, 1)

    # ------------------------------------------------------------------
    # 19-23: engine integration, outcomes, audit and side effects
    # ------------------------------------------------------------------
    def test_19_engine_integration_uses_approved_version_and_stable_key(self):
        proposal = self.make_approved()
        real_enqueue = bridge_module.enqueue_workflow_execution

        with mock.patch.object(
            bridge_module, 'enqueue_workflow_execution', wraps=real_enqueue
        ) as enqueue_spy:
            result = dispatch_approved_proposal(proposal, actor=self.manager, tenant_id=self.tenant.pk)

        enqueue_spy.assert_called_once()
        kwargs = enqueue_spy.call_args.kwargs
        self.assertEqual(kwargs['execution_key'], execution_key_for(proposal, proposal.approved_plan_hash))
        self.assertEqual(kwargs['context'], AutomationExecution.CONTEXT_INTERNAL)
        self.assertEqual(kwargs['client'].pk, self.tenant.pk)
        self.assertTrue(kwargs['workflow_version'].approved)
        self.assertEqual(
            kwargs['workflow_version'].config['steps'][0]['type'],
            ALLOWED_ACTION,
        )
        self.assertEqual(
            set(kwargs['payload']),
            {'phase5_proposal_id', 'execution_intent_id'},
        )
        execution = result['execution']
        self.assertEqual(execution.workflow_version_id, kwargs['workflow_version'].pk)
        self.assertTrue(execution.workflow.managed_internally)

    def test_20_successful_execution_records_canonical_outcome(self):
        proposal = self.make_approved()

        result = dispatch_approved_proposal(proposal, actor=self.manager, tenant_id=self.tenant.pk)
        execution = result['execution']
        execution.refresh_from_db()
        proposal.refresh_from_db()

        self.assertEqual(execution.status, 'succeeded')
        self.assertEqual(result['status'], ExecutionDispatchStatus.SUCCEEDED)
        self.assertEqual(proposal.status, ProposalStatus.COMPLETED)
        self.assertEqual(OutcomeRecord.objects.get(proposal=proposal).outcome, 'succeeded')
        self.assertTrue(ExecutionObservation.objects.filter(execution=execution).exists())
        self.assertTrue(self.audit_events('execution.outcome_recorded'))

    def test_21_execution_failure_is_not_silently_success(self):
        proposal = self.make_approved()

        def failed_dispatch(*args, **kwargs):
            execution = self.make_failed_execution(
                kwargs['execution_key'], args[0], kwargs['client']
            )
            return execution, True

        with mock.patch.object(
            bridge_module, 'enqueue_workflow_execution', side_effect=failed_dispatch
        ):
            result = dispatch_approved_proposal(proposal, actor=self.manager, tenant_id=self.tenant.pk)

        proposal.refresh_from_db()
        self.assertEqual(result['status'], ExecutionDispatchStatus.FAILED)
        self.assertEqual(proposal.status, ProposalStatus.FAILED)
        self.assertEqual(OutcomeRecord.objects.get(proposal=proposal).outcome, 'failed')
        self.assertEqual(
            [item.event_type for item in self.audit_events('execution.outcome_recorded')],
            ['execution.outcome_recorded'],
        )

    def test_22_audit_events_are_append_only_and_hash_chained(self):
        proposal = self.make_approved()
        dispatch_approved_proposal(proposal, actor=self.manager, tenant_id=self.tenant.pk)

        phase5_events = self.audit_events(object_type='ExecutionIntent')
        self.assertTrue({item.event_type for item in phase5_events} >= {
            'execution.intent_created',
            'execution.dispatch_started',
            'execution.dispatch_linked',
            'execution.outcome_recorded',
        })
        self.assertTrue(all(item.actor_type == ActorType.HUMAN for item in phase5_events))
        ok, reason = verify_chain()
        self.assertTrue(ok, reason)

        event = phase5_events[0]
        with self.assertRaises(AuditEventImmutable):
            event.payload = {'tampered': True}
            event.save()
        with self.assertRaises(AuditEventImmutable):
            AuditEvent.objects.filter(pk=event.pk).update(payload={'tampered': True})
        with self.assertRaises(AuditEventImmutable):
            event.delete()

    def test_23_no_unauthorized_side_effects_and_no_secret_in_audit_or_parameters(self):
        secret = 'sk_live_visible_secret'
        proposal = self.make_proposal(plan_overrides={'summary': f'api_key={secret} connection reset'})
        submit_proposal(proposal, self.requester)

        before = (
            ExecutionIntent.objects.count(),
            AutomationWorkflow.objects.filter(title__contains='controlled result').count(),
            AutomationExecution.objects.exclude(pk__in=[self.execution.pk, self.other_execution.pk]).count(),
        )

        with self.assertRaises(ApprovalError):
            record_decision(proposal, self.unauthorized, ApprovalDecision.APPROVE)
        with self.assertRaises(ExecutionDispatchError):
            dispatch_approved_proposal(proposal, actor=self.unauthorized, tenant_id=self.tenant.pk)

        after_unauthorized = (
            ExecutionIntent.objects.count(),
            AutomationWorkflow.objects.filter(title__contains='controlled result').count(),
            AutomationExecution.objects.exclude(pk__in=[self.execution.pk, self.other_execution.pk]).count(),
        )
        self.assertEqual(after_unauthorized, before)

        record_decision(proposal, self.approver, ApprovalDecision.APPROVE)
        result = dispatch_approved_proposal(proposal, actor=self.manager, tenant_id=self.tenant.pk)

        summary = result['intent'].parameters['data']['summary']
        self.assertIn('REDACTED', summary)
        self.assertNotIn(secret, summary)
        audit_json = json.dumps([item.payload for item in AuditEvent.objects.all()], default=str)
        self.assertNotIn(secret, audit_json)
        self.assertNotIn(secret, json.dumps(result['intent'].parameters, default=str))
