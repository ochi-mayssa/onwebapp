"""Human-controlled bridge from approved proposals to the existing engine.

This module is the only Phase 5 path that may call
``automation.execution.engine.enqueue_workflow_execution``.  Approval never
enqueues directly.  The bridge creates an immutable execution intent, records a
stable idempotency key, and dispatches only a server-selected allowlisted action.
"""
from __future__ import annotations

from django.db import transaction
from django.utils import timezone

from automation.access import can_operate, has_rpa_access
from automation.execution.engine import enqueue_workflow_execution
from automation.models import AutomationExecution, AutomationWorkflow, WorkflowVersion
from ops_common.enums import ActorType, ExecutionDispatchStatus, ProposalStatus
from workload.permissions import is_global_manager
from ops_common.exceptions import (
    ApprovalError,
    ExecutionDispatchError,
    KillSwitchBlocked,
)
from ops_governance.audit import AuditEvent, record_event
from ops_governance.kill_switch import assert_execution_enabled
from ops_monitor.services import observe_execution, record_outcome

from .execution_policy import (
    ALLOWED_ACTION,
    build_execution_parameters,
    execution_key_for,
    verify_evidence,
    verify_plan_current,
)
from .models import ExecutionDispatch, ExecutionIntent, OperationalProposal

_TERMINAL_DISPATCH = {
    ExecutionDispatchStatus.SUCCEEDED,
    ExecutionDispatchStatus.FAILED,
}


def _result(intent: ExecutionIntent, dispatch: ExecutionDispatch, execution=None) -> dict:
    return {
        'status': dispatch.status,
        'intent': intent,
        'dispatch': dispatch,
        'execution': execution if execution is not None else dispatch.automation_execution,
        'proposal': intent.proposal,
    }


def _require_actor(actor):
    if actor is None or not getattr(actor, 'is_authenticated', False) or not getattr(actor, 'is_active', False):
        raise ApprovalError('an authenticated, active human is required')
    return actor


def _require_operator(actor):
    _require_actor(actor)
    if not can_operate(actor) or not is_global_manager(actor):
        # The engine requires a global staff operator for internal context, so
        # reject here rather than creating an intent that would fail later.
        raise ExecutionDispatchError('only an authorized human operator may dispatch a proposal')
    return actor


def _require_viewer(actor):
    _require_actor(actor)
    if not has_rpa_access(actor):
        raise ApprovalError('the user is not authorized to view governance records')
    return actor


def _check_tenant(proposal: OperationalProposal, tenant_id) -> int:
    try:
        tenant = int(tenant_id)
    except (TypeError, ValueError):
        raise ExecutionDispatchError('a valid tenant context is required') from None
    if tenant <= 0 or proposal.tenant_id != tenant:
        raise ExecutionDispatchError('cross-tenant proposal access is rejected')
    return tenant


def _log(
    *,
    event_type: str,
    action: str,
    actor,
    intent: ExecutionIntent,
    payload: dict,
    correlation_id: str = '',
) -> None:
    record_event(
        event_type=event_type,
        action=action,
        actor_type=ActorType.HUMAN,
        actor_user=actor,
        object_type='ExecutionIntent',
        object_id=intent.pk,
        payload=payload,
        correlation_id=str(correlation_id or intent.proposal.correlation_id or '')[:64],
    )


def _load_compiled_workflow(intent: ExecutionIntent):
    if not intent.workflow_id or not intent.workflow_version_id:
        raise ExecutionDispatchError('the execution intent has no compiled workflow')
    workflow = AutomationWorkflow.objects.filter(
        pk=intent.workflow_id,
        customer_id=intent.tenant_id,
        managed_internally=True,
        status='active',
    ).first()
    if workflow is None:
        raise ExecutionDispatchError('the compiled workflow is unavailable')
    version = WorkflowVersion.objects.filter(
        pk=intent.workflow_version_id,
        workflow=workflow,
        approved=True,
        config=workflow.config,
    ).first()
    if version is None:
        raise ExecutionDispatchError('the approved compiled version is unavailable')
    return workflow, version


@transaction.atomic
def _finalize_from_execution(intent: ExecutionIntent, actor, correlation_id: str = '') -> dict:
    dispatch = ExecutionDispatch.objects.select_for_update().get(intent=intent)
    execution = dispatch.automation_execution
    if execution is None:
        return _result(intent, dispatch, execution)
    execution.refresh_from_db()
    observe_execution(execution)

    if execution.status == 'succeeded':
        dispatch.status = ExecutionDispatchStatus.SUCCEEDED
        proposal_status = ProposalStatus.COMPLETED
        outcome = 'succeeded'
    elif execution.status in {'failed', 'timed_out', 'cancelled'}:
        dispatch.status = ExecutionDispatchStatus.FAILED
        proposal_status = ProposalStatus.FAILED
        outcome = 'failed'
    else:
        dispatch.status = ExecutionDispatchStatus.DISPATCHED
        proposal_status = ProposalStatus.EXECUTING
        outcome = ''

    fields = ['status', 'updated_at']
    if outcome and dispatch.outcome_record_id is None:
        metrics = {
            'failure_code': str(execution.failure_code or '')[:64],
            'attempt_count': int(execution.attempt_count or 0),
        }
        outcome_row = record_outcome(
            execution=execution,
            proposal=intent.proposal,
            outcome=outcome,
            metrics=metrics,
            correlation_id=correlation_id,
        )
        dispatch.outcome_record_id = outcome_row.pk
        fields.append('outcome_record_id')
    if execution.is_terminal and dispatch.finished_at is None:
        dispatch.finished_at = timezone.now()
        fields.append('finished_at')

    dispatch.save(update_fields=fields)
    proposal = OperationalProposal.objects.select_for_update().get(pk=intent.proposal_id)
    if proposal.status != proposal_status:
        proposal.status = proposal_status
        proposal.save(update_fields=['status', 'updated_at'])

    if outcome and dispatch.outcome_record_id:
        _log(
            event_type='execution.outcome_recorded',
            action='record_execution_outcome',
            actor=actor,
            intent=intent,
            payload={
                'execution_ref': f'execution:{execution.pk}',
                'execution_status': execution.status,
                'proposal_status': proposal_status,
                'outcome': outcome,
            },
            correlation_id=correlation_id,
        )
    return _result(intent, dispatch, execution)


def _record_dispatch_blocked(intent: ExecutionIntent, actor, code: str, correlation_id: str = '') -> dict:
    """Close out an intent that was created but can no longer be dispatched."""
    with transaction.atomic():
        dispatch = ExecutionDispatch.objects.select_for_update().get(intent=intent)
        dispatch.status = ExecutionDispatchStatus.FAILED
        dispatch.error_code = code[:64]
        dispatch.finished_at = timezone.now()
        dispatch.save(update_fields=['status', 'error_code', 'finished_at', 'updated_at'])
        proposal = OperationalProposal.objects.select_for_update().get(pk=intent.proposal_id)
        if proposal.status == ProposalStatus.EXECUTING:
            proposal.status = ProposalStatus.FAILED
            proposal.save(update_fields=['status', 'updated_at'])
        _log(
            event_type='execution.dispatch_failed',
            action='dispatch_blocked',
            actor=actor,
            intent=intent,
            payload={'error_code': dispatch.error_code},
            correlation_id=correlation_id,
        )
    return _result(intent, dispatch, None)


def _perform_dispatch(intent: ExecutionIntent, actor, correlation_id: str = '') -> dict:
    try:
        assert_execution_enabled()
    except KillSwitchBlocked:
        return _record_dispatch_blocked(intent, actor, 'kill_switch_blocked', correlation_id)

    try:
        workflow, version = _load_compiled_workflow(intent)
        execution, created = enqueue_workflow_execution(
            workflow,
            workflow_version=version,
            trigger='manual',
            payload={
                'phase5_proposal_id': intent.proposal_id,
                'execution_intent_id': intent.pk,
            },
            execution_key=intent.execution_key,
            context=AutomationExecution.CONTEXT_INTERNAL,
            client=intent.tenant,
            requested_by=actor,
            operator=actor,
        )
    except KillSwitchBlocked:
        raise
    except Exception as exc:
        code = getattr(exc, 'code', 'execution_dispatch_failed')
        if not isinstance(code, str) or len(code) > 64:
            code = 'execution_dispatch_failed'
        execution = AutomationExecution.objects.filter(execution_key=intent.execution_key).first()
        with transaction.atomic():
            dispatch = ExecutionDispatch.objects.select_for_update().get(intent=intent)
            dispatch.error_code = code
            dispatch.finished_at = timezone.now()
            if execution is not None:
                dispatch.status = ExecutionDispatchStatus.UNCERTAIN
                dispatch.automation_execution = execution
                dispatch.save(update_fields=['status', 'error_code', 'automation_execution', 'finished_at', 'updated_at'])
                _log(
                    event_type='execution.dispatch_uncertain',
                    action='dispatch_uncertain',
                    actor=actor,
                    intent=intent,
                    payload={'error_code': code, 'execution_ref': f'execution:{execution.pk}'},
                    correlation_id=correlation_id,
                )
                return _result(intent, dispatch, execution)
            dispatch.status = ExecutionDispatchStatus.FAILED
            dispatch.save(update_fields=['status', 'error_code', 'finished_at', 'updated_at'])
            proposal = OperationalProposal.objects.select_for_update().get(pk=intent.proposal_id)
            if proposal.status == ProposalStatus.EXECUTING:
                proposal.status = ProposalStatus.FAILED
                proposal.save(update_fields=['status', 'updated_at'])
            _log(
                event_type='execution.dispatch_failed',
                action='dispatch_failed',
                actor=actor,
                intent=intent,
                payload={'error_code': code},
                correlation_id=correlation_id,
            )
            return _result(intent, dispatch, None)

    with transaction.atomic():
        dispatch = ExecutionDispatch.objects.select_for_update().get(intent=intent)
        dispatch.automation_execution = execution
        dispatch.status = ExecutionDispatchStatus.DISPATCHED
        dispatch.error_code = ''
        dispatch.evidence = {
            'execution_ref': f'execution:{execution.pk}',
            'created': bool(created),
        }
        dispatch.save(
            update_fields=['automation_execution', 'status', 'error_code', 'evidence', 'updated_at']
        )
        _log(
            event_type='execution.dispatch_linked',
            action='link_automation_execution',
            actor=actor,
            intent=intent,
            payload={
                'execution_ref': f'execution:{execution.pk}',
                'created': bool(created),
            },
            correlation_id=correlation_id,
        )
    return _finalize_from_execution(intent, actor, correlation_id)


def dispatch_approved_proposal(
    proposal: OperationalProposal,
    *,
    actor,
    tenant_id: int,
    correlation_id: str = '',
) -> dict:
    """Revalidate an approval and dispatch one allowlisted engine action."""
    _require_operator(actor)
    _check_tenant(proposal, tenant_id)
    assert_execution_enabled()

    with transaction.atomic():
        locked = OperationalProposal.objects.select_for_update().get(pk=proposal.pk)
        _check_tenant(locked, tenant_id)
        intent = ExecutionIntent.objects.filter(proposal=locked).first()

        post_dispatch = {
            ProposalStatus.EXECUTING,
            ProposalStatus.COMPLETED,
            ProposalStatus.FAILED,
        }
        if intent is not None and locked.status in post_dispatch:
            dispatch = ExecutionDispatch.objects.select_for_update().get(intent=intent)
            if dispatch.status in _TERMINAL_DISPATCH or dispatch.status == ExecutionDispatchStatus.UNCERTAIN:
                return _result(intent, dispatch)
            execution = AutomationExecution.objects.filter(execution_key=intent.execution_key).first()
            if execution is not None:
                return _finalize_from_execution(intent, actor, correlation_id)
            # A first dispatch attempt is already recorded. Do not send a second
            # request from a duplicate call; reconciliation is explicit.
            return _result(intent, dispatch)

        if locked.status != ProposalStatus.APPROVED:
            raise ExecutionDispatchError('only an approved proposal can be dispatched')
        if intent is not None:
            raise ExecutionDispatchError('an approved proposal already has an execution intent')

        plan_hash = verify_plan_current(locked)
        verify_evidence(locked)
        parameters = build_execution_parameters(locked)
        execution_key = execution_key_for(locked, plan_hash)

        workflow = AutomationWorkflow.objects.create(
            customer_id=locked.tenant_id,
            title=f'Ops proposal {locked.pk} controlled result',
            description='Phase 5 server-selected, reversible result recording step.',
            status='active',
            trigger='manual',
            managed_internally=True,
            config={
                'steps': [{
                    'type': ALLOWED_ACTION,
                    'name': 'phase5_controlled_result',
                    'config': parameters,
                }],
            },
            created_by=actor,
        )
        version = WorkflowVersion.objects.create(
            workflow=workflow,
            version_number=1,
            config=workflow.config,
            change_log='Phase 5 allowlisted save_result action from an approved proposal.',
            created_by=actor,
            approved=True,
            approved_by=locked.approved_by or actor,
        )

        intent = ExecutionIntent.objects.create(
            proposal=locked,
            tenant_id=locked.tenant_id,
            plan_version=locked.plan_version,
            plan_hash=plan_hash,
            execution_key=execution_key,
            action_type=ALLOWED_ACTION,
            parameters=parameters,
            workflow_id=workflow.pk,
            workflow_version_id=version.pk,
            requested_by=actor,
            approved_by=locked.approved_by,
        )
        dispatch = ExecutionDispatch.objects.create(
            intent=intent,
            status=ExecutionDispatchStatus.DISPATCHING,
            attempt_count=1,
            started_at=timezone.now(),
            evidence={'refs_verified': True},
        )
        locked.status = ProposalStatus.EXECUTING
        locked.save(update_fields=['status', 'updated_at'])

        _log(
            event_type='execution.intent_created',
            action='create_execution_intent',
            actor=actor,
            intent=intent,
            payload={
                'plan_version': intent.plan_version,
                'plan_hash_prefix': intent.plan_hash[:12],
                'action_type': intent.action_type,
                'execution_key_prefix': intent.execution_key[:32],
            },
            correlation_id=correlation_id,
        )
        _log(
            event_type='execution.dispatch_started',
            action='dispatch_approved_proposal',
            actor=actor,
            intent=intent,
            payload={'attempt': dispatch.attempt_count},
            correlation_id=correlation_id,
        )

    return _perform_dispatch(intent, actor, correlation_id)


def reconcile_execution_dispatch(
    intent: ExecutionIntent,
    *,
    actor,
    tenant_id: int,
    correlation_id: str = '',
) -> dict:
    """Explicitly reconcile a stuck dispatch without creating a second intent."""
    _require_operator(actor)
    if intent.tenant_id != _check_tenant(intent.proposal, tenant_id):
        raise ExecutionDispatchError('cross-tenant execution is rejected')
    assert_execution_enabled()

    with transaction.atomic():
        dispatch = ExecutionDispatch.objects.select_for_update().get(intent=intent)
        if dispatch.status in _TERMINAL_DISPATCH:
            return _result(intent, dispatch)
        execution = AutomationExecution.objects.filter(execution_key=intent.execution_key).first()
        if dispatch.status == ExecutionDispatchStatus.UNCERTAIN:
            # Never replay an uncertain business dispatch. Only a canonical
            # terminal execution may be linked; otherwise an operator uses the
            # existing automation recovery path out of band.
            if execution is not None and execution.is_terminal:
                dispatch.automation_execution = execution
                dispatch.status = ExecutionDispatchStatus.DISPATCHED
                dispatch.save(update_fields=['automation_execution', 'status', 'updated_at'])
                return _finalize_from_execution(intent, actor, correlation_id)
            return _result(intent, dispatch, execution)
        if execution is not None:
            dispatch.automation_execution = execution
            dispatch.status = ExecutionDispatchStatus.DISPATCHED
            dispatch.save(update_fields=['automation_execution', 'status', 'updated_at'])
            return _finalize_from_execution(intent, actor, correlation_id)

        proposal = OperationalProposal.objects.select_for_update().get(pk=intent.proposal_id)
        verify_plan_current(proposal)
        verify_evidence(proposal)
        dispatch.attempt_count += 1
        dispatch.status = ExecutionDispatchStatus.DISPATCHING
        dispatch.error_code = ''
        dispatch.save(update_fields=['attempt_count', 'status', 'error_code', 'updated_at'])
        _log(
            event_type='execution.dispatch_recovery',
            action='reconcile_execution_dispatch',
            actor=actor,
            intent=intent,
            payload={'attempt': dispatch.attempt_count},
            correlation_id=correlation_id,
        )

    return _perform_dispatch(intent, actor, correlation_id)


@transaction.atomic
def refresh_execution_outcome(
    intent: ExecutionIntent,
    *,
    actor,
    tenant_id: int,
    correlation_id: str = '',
) -> dict:
    """Read the canonical engine result and advance the proposal status."""
    _require_operator(actor)
    if intent.tenant_id != _check_tenant(intent.proposal, tenant_id):
        raise ExecutionDispatchError('cross-tenant execution is rejected')
    dispatch = ExecutionDispatch.objects.select_for_update().get(intent=intent)
    if dispatch.automation_execution_id is None:
        return _result(intent, dispatch)
    return _finalize_from_execution(intent, actor, correlation_id)


def pending_proposals_for(actor, tenant_id=None) -> list[dict]:
    """Minimal server-side governance view of submitted proposals."""
    _require_viewer(actor)
    queryset = OperationalProposal.objects.filter(status=ProposalStatus.SUBMITTED)
    if tenant_id is not None:
        try:
            tenant = int(tenant_id)
        except (TypeError, ValueError):
            raise ApprovalError('a valid tenant context is required') from None
        queryset = queryset.filter(tenant_id=tenant)
    return [
        {
            'id': item.pk,
            'tenant_id': item.tenant_id,
            'title': item.title,
            'risk_class': item.risk_class,
            'status': item.status,
            'approvals_required': item.approvals_required,
            'expires_at': item.expires_at.isoformat() if item.expires_at else None,
        }
        for item in queryset.order_by('-created_at')[:100]
    ]


def proposal_detail_for(actor, proposal_id: int, tenant_id=None) -> dict:
    """Return evidence and risk explanation without exposing raw plan content."""
    _require_viewer(actor)
    proposal = OperationalProposal.objects.get(pk=proposal_id)
    if tenant_id is not None and int(tenant_id) != proposal.tenant_id:
        raise ApprovalError('cross-tenant proposal access is rejected')
    plan = proposal.plan if isinstance(proposal.plan, dict) else {}
    return {
        'id': proposal.pk,
        'tenant_id': proposal.tenant_id,
        'title': proposal.title,
        'summary': str(proposal.summary)[:2000],
        'risk_class': proposal.risk_class,
        'reversible': proposal.reversible,
        'confidence': proposal.confidence,
        'status': proposal.status,
        'failure_category': str(plan.get('failure_category', ''))[:64],
        'missing_information': list(plan.get('missing_information') or ())[:10],
        'evidence': [
            {'source': item.source, 'reference': item.reference}
            for item in proposal.evidence.order_by('id')
        ],
        'approvals': [
            {
                'approver_username': item.approver_username,
                'decision': item.decision,
                'plan_version': item.plan_version,
                'policy_decision': item.policy_decision,
                'created_at': item.created_at.isoformat(),
            }
            for item in proposal.approval_records.order_by('created_at')
        ],
        'audit': audit_history_for(actor, proposal.pk),
    }


def execution_results_for(actor, tenant_id=None) -> list[dict]:
    _require_viewer(actor)
    queryset = ExecutionIntent.objects.select_related('dispatch').order_by('-created_at')
    if tenant_id is not None:
        try:
            tenant = int(tenant_id)
        except (TypeError, ValueError):
            raise ApprovalError('a valid tenant context is required') from None
        queryset = queryset.filter(tenant_id=tenant)
    results = []
    for intent in queryset[:100]:
        dispatch = getattr(intent, 'dispatch', None)
        results.append({
            'proposal_id': intent.proposal_id,
            'tenant_id': intent.tenant_id,
            'execution_ref': (
                f'execution:{dispatch.automation_execution_id}' if dispatch and dispatch.automation_execution_id else ''
            ),
            'dispatch_status': dispatch.status if dispatch else ExecutionDispatchStatus.PLANNED,
            'proposal_status': intent.proposal.status,
        })
    return results


def audit_history_for(actor, proposal_id: int) -> list[dict]:
    _require_viewer(actor)
    queryset = AuditEvent.objects.filter(
        object_type='OperationalProposal', object_id=str(proposal_id)
    ).order_by('sequence')
    return [
        {
            'sequence': item.sequence,
            'event_type': item.event_type,
            'action': item.action,
            'actor_type': item.actor_type,
            'actor_user_id': item.actor_user_id,
            'decision': item.decision,
            'payload': item.payload,
            'created_at': item.created_at.isoformat() if item.created_at else None,
        }
        for item in queryset[:200]
    ]
