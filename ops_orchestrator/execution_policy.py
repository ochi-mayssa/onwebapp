"""Strict, server-side policy for the Phase 5 controlled execution bridge.

The model never chooses an action, tool, workflow, URL or parameter.  This
module decides the only executable proposal type and the only executable action,
and rebuilds every parameter from verified, redacted proposal metadata.
"""
from __future__ import annotations

import hashlib
import json
import re

from django.utils import timezone

from automation.security.redaction import redact_text
from ops_common.enums import FailureCategory, RiskClass
from ops_common.exceptions import ExecutionPolicyError
from ops_common.schema import validate
from ops_governance.policies import allowed_approver_groups_for, required_approvals_for

from .models import ApprovalRecord, EvidenceReference

EXECUTABLE_INTENT = 'execution_failure_analysis'
ALLOWED_ACTION = 'save_result'
MAX_EVIDENCE_REFS = 240

_EXECUTION_REF = re.compile(r'^execution:(\d+)$')
_EVIDENCE_REF = re.compile(r'^execution:(\d+):[A-Za-z0-9_:-]+$')

EXECUTION_PARAMETERS_SCHEMA = {
    'type': 'object',
    'properties': {
        'data': {
            'type': 'object',
            'properties': {
                'phase5_proposal': {'type': 'integer', 'minimum': 1},
                'analysis_category': {'type': 'string', 'maxLength': 64},
                'evidence_count': {'type': 'integer', 'minimum': 0, 'maximum': MAX_EVIDENCE_REFS},
                'summary': {'type': 'string', 'minLength': 1, 'maxLength': 300},
            },
            'required': [
                'phase5_proposal', 'analysis_category', 'evidence_count', 'summary'
            ],
            'additionalProperties': False,
        },
        'refs': {'type': 'object', 'maxProperties': 0, 'additionalProperties': False},
    },
    'required': ['data', 'refs'],
    'additionalProperties': False,
}


def _normalise_steps(steps) -> list[dict]:
    result = []
    for item in steps or ():
        if hasattr(item, 'order'):
            result.append({
                'order': int(item.order),
                'action': str(item.action),
                'description': str(item.description),
            })
        elif isinstance(item, dict):
            result.append({
                'order': int(item.get('order', 0)),
                'action': str(item.get('action', '')),
                'description': str(item.get('description', '')),
            })
        else:
            raise ExecutionPolicyError('invalid proposal step in plan hash')
    return result


def _normalise_evidence(evidence) -> list[dict]:
    result = []
    for item in evidence or ():
        if hasattr(item, 'source'):
            result.append({'source': str(item.source), 'reference': str(item.reference)})
        elif isinstance(item, dict):
            result.append({
                'source': str(item.get('source', '')),
                'reference': str(item.get('reference', '')),
            })
        else:
            raise ExecutionPolicyError('invalid evidence reference in plan hash')
    return result


def compute_plan_hash(plan: dict | None, steps=(), evidence=()) -> str:
    """Hash the material proposal content, never creation timestamps or ids."""
    material = {
        'plan': plan if isinstance(plan, dict) else {},
        'steps': _normalise_steps(steps),
        'evidence': _normalise_evidence(evidence),
    }
    encoded = json.dumps(
        material, sort_keys=True, separators=(',', ':'), default=str, ensure_ascii=False
    ).encode('utf-8')
    return hashlib.sha256(encoded).hexdigest()


def plan_hash_for(proposal) -> str:
    return compute_plan_hash(
        proposal.plan,
        proposal.steps.order_by('order'),
        proposal.evidence.order_by('id'),
    )


def validate_action_type(action_type: str) -> str:
    if action_type != ALLOWED_ACTION:
        raise ExecutionPolicyError('the requested action is not in the Phase 5 allowlist')
    return action_type


def validate_execution_parameters(parameters: dict) -> dict:
    validate(parameters, EXECUTION_PARAMETERS_SCHEMA)
    return parameters


def execution_key_for(proposal, plan_hash: str) -> str:
    return f'ops-proposal-{proposal.pk}-{plan_hash[:24]}'


def validate_proposal_type(proposal) -> dict:
    plan = proposal.plan if isinstance(proposal.plan, dict) else {}
    if proposal.intent != EXECUTABLE_INTENT or plan.get('analysis_type') != EXECUTABLE_INTENT:
        raise ExecutionPolicyError('only execution_failure_analysis proposals may execute')
    if not proposal.reversible:
        raise ExecutionPolicyError('an irreversible proposal is not executable')
    if proposal.risk_class not in {RiskClass.LOW, RiskClass.MEDIUM}:
        raise ExecutionPolicyError('this risk class is outside the execution allowlist')
    if proposal.expires_at and proposal.expires_at <= timezone.now():
        raise ExecutionPolicyError('an expired proposal cannot execute')
    validate_action_type(str(plan.get('requested_action', ALLOWED_ACTION)))
    requested_parameters = plan.get('requested_parameters')
    if requested_parameters not in (None, {}):
        raise ExecutionPolicyError('execution parameters are selected by the server')
    return plan


def build_execution_parameters(proposal) -> dict:
    """Build the only permitted action config from verified proposal metadata."""
    plan = validate_proposal_type(proposal)
    category = str(plan.get('failure_category', FailureCategory.UNKNOWN))
    if category not in FailureCategory.values:
        raise ExecutionPolicyError('unsupported failure category in approved plan')

    refs = list(plan.get('evidence_refs') or []) + list(plan.get('affected_execution_refs') or [])
    if len(refs) > MAX_EVIDENCE_REFS:
        raise ExecutionPolicyError('evidence reference count exceeds the policy bound')

    summary = redact_text(str(plan.get('summary') or proposal.summary or ''))[:300].strip()
    if not summary:
        summary = 'Execution failure analysis for human review'
    parameters = {
        'data': {
            'phase5_proposal': int(proposal.pk),
            'analysis_category': category,
            'evidence_count': len(refs),
            'summary': summary,
        },
        'refs': {},
    }
    return validate_execution_parameters(parameters)


def verify_evidence(proposal) -> list[str]:
    """Confirm every referenced execution belongs to this tenant and is canonical."""
    from automation.models import AutomationExecution

    if not proposal.tenant_id:
        raise ExecutionPolicyError('an execution proposal requires a tenant')
    plan = proposal.plan if isinstance(proposal.plan, dict) else {}
    planned = list(plan.get('evidence_refs') or []) + list(plan.get('affected_execution_refs') or [])
    if not planned or len(planned) > MAX_EVIDENCE_REFS:
        raise ExecutionPolicyError('the approved plan has no bounded evidence set')

    stored = list(
        EvidenceReference.objects.filter(proposal=proposal, source='automation.execution')
        .values_list('reference', flat=True)
    )
    stored_set = set(stored)
    for ref in planned:
        if not isinstance(ref, str) or len(ref) > 300 or ref not in stored_set:
            raise ExecutionPolicyError('an evidence reference is not part of the approved proposal')
        if not (_EXECUTION_REF.match(ref) or _EVIDENCE_REF.match(ref)):
            raise ExecutionPolicyError('an evidence reference has an unsupported form')

    execution_ids: set[int] = set()
    for ref in planned:
        match = _EXECUTION_REF.match(ref) or _EVIDENCE_REF.match(ref)
        if match:
            execution_ids.add(int(match.group(1)))
    expected = AutomationExecution.objects.filter(
        pk__in=execution_ids,
        client_id=proposal.tenant_id,
        execution_context=AutomationExecution.CONTEXT_INTERNAL,
    ).count()
    if expected != len(execution_ids):
        raise ExecutionPolicyError('evidence references do not belong to this tenant')
    return sorted(set(planned))


def verify_plan_current(proposal) -> str:
    """Verify the approved content and its human approvals are still current."""
    from automation.access import can_approve

    current_hash = plan_hash_for(proposal)
    if proposal.plan_hash != current_hash or proposal.approved_plan_hash != current_hash:
        raise ExecutionPolicyError('the proposal was modified after approval')

    required = max(int(proposal.approvals_required or 1), required_approvals_for(proposal.risk_class))
    approvals = list(
        ApprovalRecord.objects.filter(proposal=proposal, decision='approve')
        .order_by('created_at', 'pk')
    )
    if len(approvals) < required:
        raise ExecutionPolicyError('the proposal does not have the required approvals')
    if ApprovalRecord.objects.filter(proposal=proposal, decision='reject').exists():
        raise ExecutionPolicyError('a rejected proposal cannot execute')
    if len({item.approver_user_id_snapshot for item in approvals}) != len(approvals):
        raise ExecutionPolicyError('duplicate approvals cannot satisfy the threshold')

    groups = allowed_approver_groups_for(proposal.risk_class)
    for item in approvals:
        if item.plan_hash != current_hash or item.plan_version != proposal.plan_version:
            raise ExecutionPolicyError('an approval applies to a stale proposal version')
        if item.policy_decision != 'approved':
            raise ExecutionPolicyError('an approval has no recorded policy decision')
        if item.approver_user_id_snapshot == proposal.requested_by_human_id:
            raise ExecutionPolicyError('a requester cannot approve the proposal they execute')
        if item.approver is None:
            raise ExecutionPolicyError('an approver record cannot be revalidated')
        if not can_approve(item.approver):
            raise ExecutionPolicyError('an approver is no longer authorized')
        if groups and not item.approver.is_superuser and not item.approver.groups.filter(name__in=groups).exists():
            raise ExecutionPolicyError('an approver is no longer in an allowed group')
    return current_hash
