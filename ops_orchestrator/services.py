"""Proposal lifecycle and approval services.

Invariants enforced here:

* Only authenticated, active humans with ``automation.access.can_approve`` may
  decide a proposal.  AI principals are not Django users and can never approve.
* The requesting human cannot approve their own proposal.
* Each human may decide a given proposal exactly once.
* Approval thresholds come from governance policy and a hard floor.
* Nothing executes.  Approval is a recorded decision only.
"""
from __future__ import annotations

from django.db import transaction
from django.utils import timezone

from ops_common.enums import ActorType, ApprovalDecision, ProposalStatus, RiskClass
from ops_common.exceptions import ApprovalError
from ops_governance.audit import record_event
from ops_governance.policies import allowed_approver_groups_for, required_approvals_for

from .execution_policy import compute_plan_hash
from .models import ApprovalRecord, EvidenceReference, OperationalProposal, ProposalStep


def _require_human(actor, message: str):
    if actor is None or not getattr(actor, 'is_authenticated', False) or not getattr(actor, 'is_active', False):
        raise ApprovalError(message)
    return actor


def create_proposal(
    *,
    title: str,
    summary: str,
    intent: str = '',
    risk_class: str,
    reversible: bool,
    confidence: float,
    tenant=None,
    tenant_id: int | None = None,
    requested_by_human=None,
    proposed_by_principal=None,
    model_invocation=None,
    steps=(),
    evidence=(),
    plan=None,
    correlation_id: str = '',
    expires_at=None,
) -> OperationalProposal:
    if requested_by_human is not None:
        _require_human(requested_by_human, 'a proposal requester must be an authenticated human')
    if risk_class not in RiskClass.values:
        raise ApprovalError('invalid risk class')

    steps = list(steps or ())
    evidence = list(evidence or ())
    clean_plan = plan or {}
    create_fields = {
        'correlation_id': str(correlation_id or '')[:64],
        'title': str(title)[:200],
        'summary': str(summary),
        'intent': str(intent or '')[:120],
        'risk_class': risk_class,
        'reversible': bool(reversible),
        'confidence': max(0.0, min(1.0, float(confidence))),
        'requested_by_human': requested_by_human,
        'proposed_by_principal': proposed_by_principal,
        'model_invocation': model_invocation,
        'plan': clean_plan,
        'plan_hash': compute_plan_hash(clean_plan, steps, evidence),
        'approvals_required': required_approvals_for(risk_class),
        'expires_at': expires_at,
    }
    if tenant is not None:
        create_fields['tenant'] = tenant
    elif tenant_id is not None:
        # Use the raw id field; a bare integer cannot be assigned to the FK
        # descriptor without fetching a Customer instance.
        create_fields['tenant_id'] = int(tenant_id)

    proposal = OperationalProposal.objects.create(**create_fields)
    for item in steps:
        ProposalStep.objects.create(
            proposal=proposal,
            order=int(item['order']),
            action=str(item['action'])[:80],
            description=str(item['description'])[:500],
        )
    for item in evidence:
        EvidenceReference.objects.create(
            proposal=proposal,
            source=str(item['source'])[:120],
            reference=str(item['reference'])[:300],
        )
    record_event(
        event_type='proposal.created',
        action='create_proposal',
        actor_type=ActorType.AI if proposed_by_principal else ActorType.HUMAN,
        actor_user=requested_by_human,
        principal=proposed_by_principal,
        object_type='OperationalProposal',
        object_id=proposal.pk,
        payload={
            'status': proposal.status,
            'risk_class': proposal.risk_class,
            'tenant_id': proposal.tenant_id,
            'approvals_required': proposal.approvals_required,
        },
        correlation_id=correlation_id,
    )
    return proposal


def create_from_analysis(
    *,
    output: dict,
    tenant=None,
    requested_by_human=None,
    proposed_by_principal=None,
    model_invocation=None,
    correlation_id: str = '',
    expires_at=None,
) -> OperationalProposal:
    return create_proposal(
        title=output.get('title', 'Untitled proposal'),
        summary=output.get('summary', ''),
        intent=output.get('intent', ''),
        risk_class=output.get('risk_class', 'medium'),
        reversible=output.get('reversible', False),
        confidence=output.get('confidence', 0.0),
        tenant=tenant,
        requested_by_human=requested_by_human,
        proposed_by_principal=proposed_by_principal,
        model_invocation=model_invocation,
        steps=output.get('steps', ()),
        evidence=output.get('evidence', ()),
        plan={'requires_tools': list(output.get('requires_tools', ()))},
        correlation_id=correlation_id,
        expires_at=expires_at,
    )


def find_proposal_by_analysis_key(*, tenant_id: int, analysis_key: str):
    """Find a prior advisory proposal for the same bounded analysis issue."""
    if not analysis_key:
        return None
    return (
        OperationalProposal.objects
        .filter(tenant_id=tenant_id, plan__analysis_key=analysis_key)
        .order_by('-created_at')
        .first()
    )


@transaction.atomic
def create_analysis_proposal(
    *,
    analysis_key: str,
    tenant_id: int,
    analysis: dict,
    confidence_score: float,
    proposed_by_principal=None,
    model_invocation=None,
    provider: str = '',
    model_name: str = '',
    prompt_name: str = '',
    prompt_version: int = 0,
    correlation_id: str = '',
    tool_names=(),
    requested_by_human=None,
):
    """Persist an Operations Analyst proposal through the existing lifecycle.

    Returns ``(proposal, created)``. A repeat analysis of the same bounded
    execution issue returns the original draft and records only a deduplication
    event; it never creates a second proposal or submits either one.
    """
    existing = find_proposal_by_analysis_key(tenant_id=tenant_id, analysis_key=analysis_key)
    if existing is not None:
        record_event(
            event_type='proposal.analysis_duplicate',
            action='deduplicate_analysis',
            actor_type=ActorType.AI,
            principal=proposed_by_principal,
            object_type='OperationalProposal',
            object_id=existing.pk,
            payload={
                'analysis_key_prefix': str(analysis_key)[:12],
                'prompt_name': str(prompt_name)[:120],
                'prompt_version': int(prompt_version or 0),
            },
            correlation_id=correlation_id,
        )
        return existing, False

    steps = [
        {
            'order': index + 1,
            'action': 'human_review',
            'description': str(action)[:500],
        }
        for index, action in enumerate(analysis.get('recommended_actions', ()))
    ]
    evidence = [
        {'source': 'automation.execution', 'reference': str(ref)[:300]}
        for ref in analysis.get('evidence_refs', ())
    ]
    evidence.extend(
        {'source': 'automation.execution', 'reference': str(ref)[:300]}
        for ref in analysis.get('affected_execution_refs', ())
    )

    plan = {
        'analysis_key': str(analysis_key),
        'analysis_type': 'execution_failure_analysis',
        'findings': analysis.get('findings', []),
        'failure_category': analysis.get('failure_category', ''),
        'affected_execution_refs': analysis.get('affected_execution_refs', []),
        'evidence_refs': analysis.get('evidence_refs', []),
        'likely_cause': analysis.get('likely_cause', ''),
        'alternative_explanations': analysis.get('alternative_explanations', []),
        'missing_information': analysis.get('missing_information', []),
        'confidence_level': analysis.get('confidence', ''),
        'risk_level': analysis.get('risk_level', ''),
        'provider': str(provider)[:64],
        'model_name': str(model_name)[:120],
        'prompt_name': str(prompt_name)[:120],
        'prompt_version': int(prompt_version or 0),
        'correlation_id': str(correlation_id or '')[:64],
        'tools_used': [str(name)[:120] for name in tool_names],
        'execution_authorized': False,
    }

    findings = analysis.get('findings', [])
    summary = str(analysis.get('summary', '')).strip()
    if findings:
        summary = f"{summary} Findings: {len(findings)} evidence-backed group(s)."

    proposal = create_proposal(
        title='Execution failure analysis for human review',
        summary=summary,
        intent='execution_failure_analysis',
        risk_class=analysis.get('risk_level', RiskClass.MEDIUM),
        reversible=True,
        confidence=confidence_score,
        tenant_id=tenant_id,
        requested_by_human=requested_by_human,
        proposed_by_principal=proposed_by_principal,
        model_invocation=model_invocation,
        steps=steps,
        evidence=evidence,
        plan=plan,
        correlation_id=correlation_id,
    )
    return proposal, True


@transaction.atomic
def submit_proposal(proposal: OperationalProposal, actor) -> OperationalProposal:
    _require_human(actor, 'only an authenticated human may submit a proposal')
    proposal = OperationalProposal.objects.select_for_update().get(pk=proposal.pk)
    if proposal.status != ProposalStatus.DRAFT:
        raise ApprovalError('only a draft proposal can be submitted')

    from automation.access import can_manage

    if proposal.requested_by_human_id and proposal.requested_by_human_id != actor.pk and not can_manage(actor):
        raise ApprovalError('only the requester or a manager may submit this proposal')

    proposal.status = ProposalStatus.SUBMITTED
    proposal.submitted_at = timezone.now()
    proposal.approvals_required = required_approvals_for(proposal.risk_class)
    proposal.plan_hash = compute_plan_hash(
        proposal.plan,
        proposal.steps.order_by('order'),
        proposal.evidence.order_by('id'),
    )
    proposal.save(
        update_fields=['status', 'submitted_at', 'approvals_required', 'plan_hash', 'updated_at']
    )
    record_event(
        event_type='proposal.submitted',
        action='submit_proposal',
        actor_type=ActorType.HUMAN,
        actor_user=actor,
        object_type='OperationalProposal',
        object_id=proposal.pk,
        payload={'risk_class': proposal.risk_class, 'approvals_required': proposal.approvals_required},
        correlation_id=proposal.correlation_id,
    )
    return proposal


@transaction.atomic
def record_decision(
    proposal: OperationalProposal,
    approver,
    decision: str,
    *,
    reason: str = '',
    correlation_id: str = '',
) -> ApprovalRecord:
    """Record one human decision and advance the proposal when thresholds are met."""
    _require_human(approver, 'only an authenticated human may decide a proposal')
    if decision not in ApprovalDecision.values:
        raise ApprovalError('invalid approval decision')

    from automation.access import can_approve

    if not can_approve(approver):
        raise ApprovalError('the approver is not authorized to approve proposals')

    proposal = OperationalProposal.objects.select_for_update().get(pk=proposal.pk)
    if proposal.status != ProposalStatus.SUBMITTED:
        raise ApprovalError('only a submitted proposal can be decided')
    if proposal.expires_at and proposal.expires_at <= timezone.now():
        raise ApprovalError('an expired proposal cannot be decided')
    if decision == ApprovalDecision.REJECT and not str(reason or '').strip():
        raise ApprovalError('a rejection requires a recorded reason')
    if proposal.requested_by_human_id and proposal.requested_by_human_id == approver.pk:
        raise ApprovalError('a requester cannot approve or reject their own proposal')

    plan_hash = compute_plan_hash(
        proposal.plan,
        proposal.steps.order_by('order'),
        proposal.evidence.order_by('id'),
    )
    evidence_refs = set()
    plan = proposal.plan if isinstance(proposal.plan, dict) else {}
    for key in ('evidence_refs', 'affected_execution_refs'):
        for ref in plan.get(key) or ():
            if isinstance(ref, str):
                evidence_refs.add(ref)
    evidence_refs.update(
        proposal.evidence.filter(source='automation.execution').values_list('reference', flat=True)
    )

    groups = allowed_approver_groups_for(proposal.risk_class)
    if groups and not approver.is_superuser and not approver.groups.filter(name__in=groups).exists():
        raise ApprovalError('the approver is not in an allowed approver group')

    if ApprovalRecord.objects.filter(
        proposal=proposal, approver_user_id_snapshot=approver.pk
    ).exists():
        raise ApprovalError('this approver has already decided on the proposal')

    record = ApprovalRecord.objects.create(
        proposal=proposal,
        approver=approver,
        approver_user_id_snapshot=approver.pk,
        approver_username=str(getattr(approver, 'username', '') or '')[:150],
        decision=decision,
        reason=str(reason or '')[:500],
        plan_version=proposal.plan_version,
        plan_hash=plan_hash,
        evidence_refs=sorted(evidence_refs)[:240],
        policy_decision='approved' if decision == ApprovalDecision.APPROVE else 'rejected',
        correlation_id=str(correlation_id or proposal.correlation_id or '')[:64],
    )
    record_event(
        event_type='approval.recorded',
        action='record_decision',
        actor_type=ActorType.HUMAN,
        actor_user=approver,
        object_type='OperationalProposal',
        object_id=proposal.pk,
        decision=decision,
        payload={
            'reason': record.reason,
            'risk_class': proposal.risk_class,
            'plan_version': record.plan_version,
            'plan_hash_prefix': record.plan_hash[:12],
            'evidence_count': len(record.evidence_refs),
            'policy_decision': record.policy_decision,
        },
        correlation_id=record.correlation_id,
    )

    if decision == ApprovalDecision.REJECT:
        proposal.status = ProposalStatus.REJECTED
        proposal.decided_at = timezone.now()
        proposal.rejected_by = approver
        proposal.rejection_reason = record.reason
        proposal.save(update_fields=['status', 'decided_at', 'rejected_by', 'rejection_reason', 'updated_at'])
        record_event(
            event_type='proposal.rejected',
            action='reject_proposal',
            actor_type=ActorType.HUMAN,
            actor_user=approver,
            object_type='OperationalProposal',
            object_id=proposal.pk,
            decision=ApprovalDecision.REJECT,
            payload={'reason': record.reason},
            correlation_id=record.correlation_id,
        )
        return record

    approvals = ApprovalRecord.objects.filter(
        proposal=proposal, decision=ApprovalDecision.APPROVE
    ).count()
    if approvals >= proposal.approvals_required:
        proposal.status = ProposalStatus.APPROVED
        proposal.decided_at = timezone.now()
        proposal.approved_by = approver
        proposal.plan_hash = plan_hash
        proposal.approved_plan_hash = plan_hash
        proposal.save(
            update_fields=[
                'status', 'decided_at', 'approved_by', 'plan_hash', 'approved_plan_hash', 'updated_at'
            ]
        )
        record_event(
            event_type='proposal.approved',
            action='approve_proposal',
            actor_type=ActorType.HUMAN,
            actor_user=approver,
            object_type='OperationalProposal',
            object_id=proposal.pk,
            decision=ApprovalDecision.APPROVE,
            payload={
                'approvals': approvals,
                'required': proposal.approvals_required,
                'plan_version': proposal.plan_version,
                'plan_hash_prefix': proposal.approved_plan_hash[:12],
                'evidence_count': len(evidence_refs),
            },
            correlation_id=record.correlation_id,
        )
    return record


@transaction.atomic
def withdraw_proposal(proposal: OperationalProposal, actor) -> OperationalProposal:
    _require_human(actor, 'only an authenticated human may withdraw a proposal')
    proposal = OperationalProposal.objects.select_for_update().get(pk=proposal.pk)
    if proposal.status not in {ProposalStatus.DRAFT, ProposalStatus.SUBMITTED}:
        raise ApprovalError('only a draft or submitted proposal can be withdrawn')

    from automation.access import can_manage

    if proposal.requested_by_human_id != actor.pk and not can_manage(actor):
        raise ApprovalError('only the requester or a manager may withdraw this proposal')

    proposal.status = ProposalStatus.WITHDRAWN
    proposal.decided_at = timezone.now()
    proposal.save(update_fields=['status', 'decided_at', 'updated_at'])
    record_event(
        event_type='proposal.withdrawn',
        action='withdraw_proposal',
        actor_type=ActorType.HUMAN,
        actor_user=actor,
        object_type='OperationalProposal',
        object_id=proposal.pk,
        payload={},
        correlation_id=proposal.correlation_id,
    )
    return proposal


@transaction.atomic
def expire_proposal(proposal: OperationalProposal) -> OperationalProposal:
    """Expire a submitted proposal without overwriting a later human decision.

    The caller may hold a stale snapshot. Re-read the row under a lock and apply
    both the status and expiry checks to the locked row so a concurrent
    approval, rejection or withdrawal is never replaced by ``expired``.
    """
    locked = OperationalProposal.objects.select_for_update().get(pk=proposal.pk)
    now = timezone.now()
    if (
        locked.status == ProposalStatus.SUBMITTED
        and locked.expires_at is not None
        and locked.expires_at <= now
    ):
        locked.status = ProposalStatus.EXPIRED
        locked.decided_at = now
        locked.save(update_fields=['status', 'decided_at', 'updated_at'])
        record_event(
            event_type='proposal.expired',
            action='expire_proposal',
            actor_type=ActorType.SYSTEM,
            object_type='OperationalProposal',
            object_id=locked.pk,
            payload={},
            correlation_id=locked.correlation_id,
        )
    return locked
