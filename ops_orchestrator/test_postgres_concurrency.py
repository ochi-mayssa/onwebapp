"""PostgreSQL-gated concurrency tests for Phase 5 / 5.1 reliability.

These tests are deliberately *not* SQLite substitutes. They skip unless the
Django default database is PostgreSQL, use a separate database connection per
worker thread, and release all workers from a barrier before any database work
starts. Point ``DATABASE_URL`` at a disposable staging database only; never at
a live development or production database.
"""
from __future__ import annotations

import queue
import threading
from datetime import timedelta
from unittest import skipUnless
from unittest import mock

from django.conf import settings
from django.contrib.auth import get_user_model
from django.db import connections
from django.test import TransactionTestCase, override_settings
from django.utils import timezone

from automation.execution.action_state import (
    action_key_for,
    begin_action,
    ensure_action_states,
    idempotency_key_for,
)
from automation.execution.engine import _claim_execution, _finish, enqueue_workflow_execution
from automation.models import ActionExecution, AutomationExecution, AutomationWorkflow, WorkflowVersion
from ops_common.enums import ApprovalDecision, ExecutionDispatchStatus, ProposalStatus
from ops_common.exceptions import ApprovalError, ExecutionDispatchError, KillSwitchBlocked
from ops_governance.audit import AuditEvent, record_event, verify_chain
from ops_governance.kill_switch import set_kill_switch
from ops_orchestrator.bridge import dispatch_approved_proposal
from ops_orchestrator.models import (
    ApprovalRecord,
    ExecutionDispatch,
    ExecutionIntent,
    OperationalProposal,
)
from ops_orchestrator.services import (
    create_proposal,
    expire_proposal,
    record_decision,
    submit_proposal,
    withdraw_proposal,
)

IS_POSTGRES = 'postgresql' in settings.DATABASES['default']['ENGINE']
User = get_user_model()


def run_concurrently(actions, *, timeout: int = 30):
    """Run callables on independent connections released by one barrier."""
    barrier = threading.Barrier(len(actions))
    outcomes: queue.Queue = queue.Queue()

    def worker(index: int, action) -> None:
        try:
            barrier.wait(timeout=10)
            outcomes.put(('ok', index, action()))
        except Exception as exc:  # noqa: BLE001 - surfaced to assertions below
            outcomes.put(('error', index, type(exc).__name__, str(exc)))
        finally:
            connections.close_all()

    threads = [
        threading.Thread(target=worker, args=(index, action), name=f'pg-phase5-{index}')
        for index, action in enumerate(actions)
    ]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=timeout)
    if any(thread.is_alive() for thread in threads):
        raise AssertionError('a PostgreSQL concurrency worker did not finish before the timeout')

    results = []
    while True:
        try:
            results.append(outcomes.get_nowait())
        except queue.Empty:
            break
    return sorted(results, key=lambda item: item[1])


@skipUnless(IS_POSTGRES, 'PostgreSQL test database is not configured')
@override_settings(
    OPS_EXECUTION_ENABLED=True,
    OPS_INTELLIGENCE_ENABLED=True,
    AUTOMATION_EXECUTION_MODE='celery',
    AUTOMATION_INTERNAL_REQUIRE_SUBSCRIPTION=False,
    USE_CELERY=False,
)
class Phase5PostgresConcurrencyTests(TransactionTestCase):
    """Ten PostgreSQL-only scenarios for the Phase 5/5.1 reliability audit."""

    def setUp(self):
        self.manager = User.objects.create_superuser(
            'pg-phase5-manager', 'pg-manager@example.test', 'secret123'
        )
        self.approver1 = User.objects.create_superuser(
            'pg-phase5-approver1', 'pg-approver1@example.test', 'secret123'
        )
        self.approver2 = User.objects.create_superuser(
            'pg-phase5-approver2', 'pg-approver2@example.test', 'secret123'
        )
        self.requester = User.objects.create_user(
            'pg-phase5-requester', 'pg-requester@example.test', 'secret123'
        )
        self.tenant = self._customer('PG Phase5 Tenant')
        self.other_tenant = self._customer('PG Phase5 Other Tenant')

        self.workflow = AutomationWorkflow.objects.create(
            customer=self.tenant,
            title='PG Phase5 evidence workflow',
            description='Synthetic workflow for PostgreSQL concurrency tests.',
            status='active',
            trigger='manual',
            managed_internally=True,
            config={},
            created_by=self.manager,
        )
        self.version = WorkflowVersion.objects.create(
            workflow=self.workflow,
            version_number=1,
            config={},
            created_by=self.manager,
            approved=True,
            approved_by=self.manager,
        )
        self.evidence = AutomationExecution.objects.create(
            workflow=self.workflow,
            workflow_version=self.version,
            client=self.tenant,
            requested_by=self.manager,
            operator=self.manager,
            execution_context=AutomationExecution.CONTEXT_INTERNAL,
            execution_key='pg-phase5-evidence',
            status='failed',
            failure_code='network_connectivity',
            attempt_count=1,
        )
        self.ref = f'execution:{self.evidence.pk}'

    def _customer(self, name: str):
        from crm.models import Customer

        return Customer.objects.create(name=name, email=f'{name.lower().replace(" ", "-")}@example.test')

    def _make_draft(self, *, risk_class: str = 'low', expires_at=None) -> OperationalProposal:
        plan = {
            'analysis_type': 'execution_failure_analysis',
            'failure_category': 'network_connectivity',
            'affected_execution_refs': [self.ref],
            'evidence_refs': [self.ref],
            'summary': 'Synthetic execution failure analysis for PostgreSQL verification.',
            'execution_authorized': False,
        }
        return create_proposal(
            title='PG concurrency proposal',
            summary=str(plan['summary']),
            intent='execution_failure_analysis',
            risk_class=risk_class,
            reversible=True,
            confidence=0.1,
            tenant=self.tenant,
            requested_by_human=self.requester,
            steps=[{
                'order': 1,
                'action': 'human_review',
                'description': 'Synthetic review step.',
            }],
            evidence=[{'source': 'automation.execution', 'reference': self.ref}],
            plan=plan,
            correlation_id='pg-phase5-concurrency',
            expires_at=expires_at,
        )

    def _make_submitted(self, **kwargs) -> OperationalProposal:
        proposal = self._make_draft(**kwargs)
        submit_proposal(proposal, self.requester)
        proposal.refresh_from_db()
        return proposal

    def _make_approved(self, *, risk_class: str = 'low') -> OperationalProposal:
        proposal = self._make_submitted(risk_class=risk_class)
        record_decision(
            OperationalProposal.objects.get(pk=proposal.pk),
            self.approver1,
            ApprovalDecision.APPROVE,
        )
        if risk_class in {'high', 'critical'}:
            record_decision(
                OperationalProposal.objects.get(pk=proposal.pk),
                self.approver2,
                ApprovalDecision.APPROVE,
            )
        proposal.refresh_from_db()
        self.assertEqual(proposal.status, ProposalStatus.APPROVED)
        return proposal

    def _fresh_proposal(self, pk: int) -> OperationalProposal:
        return OperationalProposal.objects.get(pk=pk)

    # ------------------------------------------------------------------
    # 1. Concurrent submission
    # ------------------------------------------------------------------
    def test_concurrent_submission_has_exactly_one_winner(self):
        proposal = self._make_draft()
        results = run_concurrently([
            lambda: submit_proposal(self._fresh_proposal(proposal.pk), self.requester),
            lambda: submit_proposal(self._fresh_proposal(proposal.pk), self.requester),
        ])
        successes = [item for item in results if item[0] == 'ok']
        errors = [item for item in results if item[0] == 'error']

        self.assertEqual(len(successes), 1, results)
        self.assertEqual([item[1] for item in errors], [1], results)
        self.assertTrue(all(item[2] == 'ApprovalError' for item in errors), results)
        proposal.refresh_from_db()
        self.assertEqual(proposal.status, ProposalStatus.SUBMITTED)
        self.assertEqual(
            AuditEvent.objects.filter(
                event_type='proposal.submitted',
                object_type='OperationalProposal',
                object_id=str(proposal.pk),
            ).count(),
            1,
        )

    # ------------------------------------------------------------------
    # 2. Duplicate human decision
    # ------------------------------------------------------------------
    def test_concurrent_same_approver_records_one_decision(self):
        proposal = self._make_submitted()
        decision = lambda: record_decision(  # noqa: E731 - local factory for threads
            self._fresh_proposal(proposal.pk), self.approver1, ApprovalDecision.APPROVE
        )
        results = run_concurrently([decision, decision])
        successes = [item for item in results if item[0] == 'ok']
        errors = [item for item in results if item[0] == 'error']

        self.assertEqual(len(successes), 1, results)
        self.assertEqual(len(errors), 1, results)
        self.assertIn(errors[0][2], {'ApprovalError', 'IntegrityError'}, results)
        self.assertEqual(
            ApprovalRecord.objects.filter(
                proposal=proposal, approver_user_id_snapshot=self.approver1.pk
            ).count(),
            1,
        )
        proposal.refresh_from_db()
        self.assertEqual(proposal.status, ProposalStatus.APPROVED)

    # ------------------------------------------------------------------
    # 3. Distinct approvals and threshold
    # ------------------------------------------------------------------
    def test_concurrent_distinct_approvals_reach_threshold_once(self):
        proposal = self._make_submitted(risk_class='high')
        results = run_concurrently([
            lambda: record_decision(
                self._fresh_proposal(proposal.pk), self.approver1, ApprovalDecision.APPROVE
            ),
            lambda: record_decision(
                self._fresh_proposal(proposal.pk), self.approver2, ApprovalDecision.APPROVE
            ),
        ])

        self.assertEqual([item[0] for item in results], ['ok', 'ok'], results)
        self.assertEqual(
            ApprovalRecord.objects.filter(proposal=proposal, decision=ApprovalDecision.APPROVE).count(),
            2,
        )
        proposal.refresh_from_db()
        self.assertEqual(proposal.status, ProposalStatus.APPROVED)
        self.assertEqual(
            AuditEvent.objects.filter(
                event_type='proposal.approved',
                object_type='OperationalProposal',
                object_id=str(proposal.pk),
            ).count(),
            1,
        )

    # ------------------------------------------------------------------
    # 4. Withdrawal versus approval
    # ------------------------------------------------------------------
    def test_concurrent_withdraw_and_approve_have_one_terminal_transition(self):
        proposal = self._make_submitted()
        results = run_concurrently([
            lambda: withdraw_proposal(self._fresh_proposal(proposal.pk), self.requester),
            lambda: record_decision(
                self._fresh_proposal(proposal.pk), self.approver1, ApprovalDecision.APPROVE
            ),
        ])
        successes = [item for item in results if item[0] == 'ok']
        errors = [item for item in results if item[0] == 'error']

        self.assertEqual(len(successes), 1, results)
        self.assertEqual(len(errors), 1, results)
        self.assertTrue(all(item[2] == 'ApprovalError' for item in errors), results)
        proposal.refresh_from_db()
        self.assertIn(proposal.status, {ProposalStatus.WITHDRAWN, ProposalStatus.APPROVED})
        terminal_events = AuditEvent.objects.filter(
            event_type__in={'proposal.withdrawn', 'proposal.approved'},
            object_type='OperationalProposal',
            object_id=str(proposal.pk),
        ).count()
        self.assertEqual(terminal_events, 1)

    # ------------------------------------------------------------------
    # 5. Expiration versus approval (stale snapshot regression)
    # ------------------------------------------------------------------
    def test_concurrent_expiration_does_not_overwrite_approval(self):
        proposal = self._make_submitted()
        future = timezone.now() + timedelta(minutes=5)
        OperationalProposal.objects.filter(pk=proposal.pk).update(expires_at=future)
        stale = self._fresh_proposal(proposal.pk)
        stale.expires_at = timezone.now() - timedelta(seconds=1)

        results = run_concurrently([
            lambda: record_decision(
                self._fresh_proposal(proposal.pk), self.approver1, ApprovalDecision.APPROVE
            ),
            lambda: expire_proposal(stale),
        ])

        self.assertEqual([item[0] for item in results], ['ok', 'ok'], results)
        proposal.refresh_from_db()
        self.assertEqual(proposal.status, ProposalStatus.APPROVED)
        self.assertEqual(
            AuditEvent.objects.filter(
                event_type='proposal.expired',
                object_type='OperationalProposal',
                object_id=str(proposal.pk),
            ).count(),
            0,
        )

    # ------------------------------------------------------------------
    # 6. Dispatch idempotency, tenant isolation, authorization, kill switch
    # ------------------------------------------------------------------
    def test_concurrent_dispatch_is_single_tenant_scoped_and_kill_switch_gated(self):
        proposal = self._make_approved()
        set_kill_switch(
            enabled=True,
            reason='PostgreSQL concurrency verification',
            actor_user=self.manager,
        )

        valid = lambda: dispatch_approved_proposal(  # noqa: E731 - local factory for threads
            self._fresh_proposal(proposal.pk),
            actor=self.manager,
            tenant_id=self.tenant.pk,
        )
        cross_tenant = lambda: dispatch_approved_proposal(  # noqa: E731
            self._fresh_proposal(proposal.pk),
            actor=self.manager,
            tenant_id=self.other_tenant.pk,
        )

        with mock.patch('automation.execution.engine.dispatch_execution', return_value=None):
            results = run_concurrently([valid, valid, cross_tenant])
            successes = [item for item in results if item[0] == 'ok']
            errors = [item for item in results if item[0] == 'error']

            self.assertEqual(len(successes), 2, results)
            self.assertEqual([item[2] for item in errors], ['ExecutionDispatchError'], results)
            self.assertEqual(ExecutionIntent.objects.count(), 1)
            self.assertEqual(ExecutionDispatch.objects.count(), 1)
            intent = ExecutionIntent.objects.get()
            dispatch = ExecutionDispatch.objects.get(intent=intent)
            execution = AutomationExecution.objects.get(execution_key=intent.execution_key)
            self.assertEqual(intent.proposal_id, proposal.pk)
            self.assertEqual(intent.tenant_id, self.tenant.pk)
            self.assertEqual(intent.action_type, 'save_result')
            # A duplicate caller may observe the still-open DISPATCHING row
            # while the winner publishes; neither may create a second intent.
            self.assertTrue(
                set(item[2]['status'] for item in successes)
                <= {ExecutionDispatchStatus.DISPATCHED, ExecutionDispatchStatus.DISPATCHING},
                results,
            )
            dispatch.refresh_from_db()
            self.assertEqual(dispatch.status, ExecutionDispatchStatus.DISPATCHED)
            proposal.refresh_from_db()
            self.assertEqual(proposal.status, ProposalStatus.EXECUTING)

            set_kill_switch(
                enabled=False,
                reason='PostgreSQL kill-switch verification',
                actor_user=self.manager,
            )
            blocked = run_concurrently([valid, valid])
            self.assertEqual([item[0] for item in blocked], ['error', 'error'], blocked)
            self.assertTrue(all(item[2] == 'KillSwitchBlocked' for item in blocked), blocked)
            self.assertEqual(ExecutionIntent.objects.count(), 1)
            self.assertEqual(ExecutionDispatch.objects.count(), 1)
            self.assertEqual(
                AutomationExecution.objects.filter(execution_key=intent.execution_key).count(),
                1,
            )

    # ------------------------------------------------------------------
    # 7. Engine enqueue idempotency
    # ------------------------------------------------------------------
    def test_concurrent_enqueue_same_key_returns_one_execution(self):
        enqueue = lambda: enqueue_workflow_execution(  # noqa: E731 - local factory for threads
            AutomationWorkflow.objects.get(pk=self.workflow.pk),
            workflow_version=WorkflowVersion.objects.get(pk=self.version.pk),
            trigger='manual',
            payload={'phase5': {'source': 'pg-concurrency'}},
            execution_key='pg-phase5-concurrent-enqueue',
            context=AutomationExecution.CONTEXT_INTERNAL,
            client=self.tenant,
            requested_by=self.manager,
            operator=self.manager,
            dispatch=False,
        )
        results = run_concurrently([enqueue, enqueue])

        self.assertEqual([item[0] for item in results], ['ok', 'ok'], results)
        created_flags = [bool(item[2][1]) for item in results]
        self.assertEqual(sum(created_flags), 1, results)
        self.assertEqual(
            AutomationExecution.objects.filter(
                execution_key='pg-phase5-concurrent-enqueue'
            ).count(),
            1,
        )

    # ------------------------------------------------------------------
    # 8. Worker claim and stale-owner terminal guard
    # ------------------------------------------------------------------
    def test_concurrent_claims_and_stale_finish_keep_one_owner(self):
        execution = AutomationExecution.objects.create(
            workflow=self.workflow,
            workflow_version=self.version,
            client=self.tenant,
            requested_by=self.manager,
            operator=self.manager,
            execution_context=AutomationExecution.CONTEXT_INTERNAL,
            execution_key='pg-phase5-concurrent-claim',
            status='queued',
        )
        claim = lambda: _claim_execution(execution.pk, max_attempts=3)  # noqa: E731
        results = run_concurrently([claim, claim])

        self.assertEqual([item[0] for item in results], ['ok', 'ok'], results)
        tokens = [item[2][0] for item in results if item[2][0]]
        blockers = [item[2][1] for item in results if item[2][1]]
        self.assertEqual(len(tokens), 1, results)
        self.assertEqual(blockers, ['running'], results)

        execution.refresh_from_db()
        old_token = tokens[0]
        new_token = 'pg-phase5-new-owner'
        AutomationExecution.objects.filter(pk=execution.pk).update(worker_token=new_token)

        _finish(execution.pk, 'failed', worker_token=old_token, code='stale-owner')
        execution.refresh_from_db()
        self.assertEqual(execution.status, 'running')
        self.assertEqual(execution.worker_token, new_token)

        _finish(execution.pk, 'succeeded', worker_token=new_token, result={'steps': []})
        execution.refresh_from_db()
        self.assertEqual(execution.status, 'succeeded')
        self.assertEqual(execution.worker_token, new_token)

    # ------------------------------------------------------------------
    # 9. Durable per-action idempotency
    # ------------------------------------------------------------------
    def test_concurrent_action_state_creation_and_begin_are_idempotent(self):
        execution = AutomationExecution.objects.create(
            workflow=self.workflow,
            workflow_version=self.version,
            client=self.tenant,
            requested_by=self.manager,
            operator=self.manager,
            execution_context=AutomationExecution.CONTEXT_INTERNAL,
            execution_key='pg-phase5-action-state',
            status='queued',
        )
        steps = [{'index': 0, 'type': 'save_result'}]
        ensure = lambda: ensure_action_states(  # noqa: E731 - local factory for threads
            AutomationExecution.objects.get(pk=execution.pk), steps
        )
        results = run_concurrently([ensure, ensure])

        self.assertEqual([item[0] for item in results], ['ok', 'ok'], results)
        self.assertEqual(ActionExecution.objects.filter(execution=execution).count(), 1)
        action = ActionExecution.objects.get(execution=execution)
        self.assertEqual(action.idempotency_key, idempotency_key_for(execution, steps[0]))
        self.assertEqual(action.action_key, action_key_for(execution, steps[0]))
        self.assertEqual(action.state, 'pending')

        begin = lambda token: begin_action(  # noqa: E731 - local factory for threads
            ActionExecution.objects.get(pk=action.pk), token
        )
        begin_results = run_concurrently([
            lambda: begin('pg-worker-a'),
            lambda: begin('pg-worker-b'),
        ])
        self.assertEqual([item[0] for item in begin_results], ['ok', 'ok'], begin_results)
        action.refresh_from_db()
        self.assertEqual(action.state, 'running')
        self.assertIn(action.worker_token, {'pg-worker-a', 'pg-worker-b'})
        self.assertEqual(action.attempt, 1)

    # ------------------------------------------------------------------
    # 10. Audit chain integrity
    # ------------------------------------------------------------------
    def test_concurrent_audit_appends_preserve_sequence_and_hash_chain(self):
        results = run_concurrently([
            lambda: record_event(
                event_type='pg.phase5.audit',
                action=f'append-{index}',
                object_type='Phase5ConcurrencyTest',
                object_id=str(index),
                payload={'index': index, 'safe': 'synthetic'},
                correlation_id='pg-phase5-audit',
            )
            for index in range(4)
        ])

        self.assertEqual([item[0] for item in results], ['ok'] * 4, results)
        sequences = sorted(AuditEvent.objects.values_list('sequence', flat=True))
        self.assertEqual(sequences, [1, 2, 3, 4])
        self.assertEqual(
            AuditEvent.objects.filter(event_type='pg.phase5.audit').count(),
            4,
        )
        self.assertEqual(
            AuditEvent.objects.filter(event_type='pg.phase5.audit')
            .values('event_hash')
            .distinct()
            .count(),
            4,
        )
        self.assertEqual(verify_chain(), (True, 'ok'))
