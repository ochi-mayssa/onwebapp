"""OnWebApp Operations Analyst — bounded execution-failure analysis.

This service is the first internal agent. It is a single, non-looping workflow:

1. fail-safe kill-switch gate,
2. server-side principal/scope check (read-only + proposal scope),
3. governed read-only tool snapshot of bounded failed executions,
4. one governed provider call through the existing factory/service,
5. strict schema + reference verification against that snapshot,
6. an inert draft proposal through the existing orchestrator lifecycle.

The model never sees an ORM, a connection, a shell, a filesystem, a browser or
an arbitrary URL. It receives only redacted, structured tool output, and every
conclusion it returns must cite exact refs from that output.
"""
from __future__ import annotations

import hashlib
import json
import re
from django.conf import settings

from ops_common.enums import ActorType, ConfidenceLevel, FailureCategory
from ops_common.exceptions import (
    AnalysisValidationError,
    GovernanceError,
    PrincipalAuthenticationError,
    ToolAccessDenied,
)
from ops_common.schema import validate
from ops_governance.audit import record_event
from ops_governance.context import tool_context_for
from ops_governance.kill_switch import assert_intelligence_enabled
from ops_orchestrator.services import create_analysis_proposal
from ops_tools.registry import build_default_registry

from .prompts import ANALYSIS_PROMPT_NAME
from .schemas import EXECUTION_FAILURE_ANALYSIS_SCHEMA
from .services import PROPOSE_SCOPE, analyze_request

READ_SCOPE = 'automation.read'
FAILURE_TOOL = 'automation.execution_failures'

# The analyst may hold only these scopes. Anything else — especially a write,
# execute, admin or browser scope — is rejected before a tool is invoked.
_ALLOWED_SCOPES = frozenset({'automation.read', 'crm.read', 'platform.read', PROPOSE_SCOPE})

# Text that could turn a recommendation into an execution instruction.
_FORBIDDEN_TEXT_PATTERNS = (
    r'https?://',
    r'\brm\s+-rf\b',
    r'\bcurl\b',
    r'\bwget\b',
    r'\bpowershell\b',
    r'\bbash\b',
    r'\bsh\s+-c\b',
    r'\bsubprocess\b',
    r'\bos\.system\b',
    r'\bpython\s+-c\b',
)

# A likely cause must rest on at least one structured signal. Error text alone
# is deliberately not enough.
_STRUCTURAL_EVIDENCE_SUFFIXES = (':status', ':failure_code', ':attempt_count', ':action:')

_CONFIDENCE_SCORES = {
    ConfidenceLevel.LOW: 0.25,
    ConfidenceLevel.MEDIUM: 0.60,
    ConfidenceLevel.HIGH: 0.85,
}


def _bounded_int(value, default_name: str, default: int, maximum: int) -> int:
    try:
        configured = int(getattr(settings, default_name, default))
    except (TypeError, ValueError):
        configured = default
    try:
        requested = int(value) if value is not None else configured
    except (TypeError, ValueError):
        requested = configured
    return max(1, min(requested, maximum))


def _assert_read_only_principal(principal) -> None:
    if principal is None or not getattr(principal, 'is_active', False):
        raise PrincipalAuthenticationError('an active AI principal is required')
    scopes = set(principal.active_scope_codes())
    extra = scopes - _ALLOWED_SCOPES
    if extra:
        raise PrincipalAuthenticationError('the principal has scopes outside the read-only analyst set')
    if READ_SCOPE not in scopes or PROPOSE_SCOPE not in scopes:
        raise PrincipalAuthenticationError(
            'the analyst requires automation.read and ops.propose and no write scopes'
        )


def _safe_recommendation_text(output: dict) -> list[str]:
    texts = [str(output.get('likely_cause') or '')]
    texts.extend(str(item) for item in output.get('recommended_actions', ()))
    for finding in output.get('findings', ()):
        texts.append(str(finding.get('likely_cause') or '') or '')
        texts.extend(str(item) for item in finding.get('recommended_actions', ()))
    return texts


def _reject_unsafe_recommendations(output: dict) -> None:
    for text in _safe_recommendation_text(output):
        lowered = text.lower()
        if any(re.search(pattern, lowered) for pattern in _FORBIDDEN_TEXT_PATTERNS):
            raise AnalysisValidationError('unsafe or executable recommendation blocked')


def verify_analysis_output(output: dict, *, execution_refs: set[str], evidence_refs: set[str]) -> dict:
    """Validate schema, references and evidence coupling after generation."""
    validate(output, EXECUTION_FAILURE_ANALYSIS_SCHEMA)

    findings = output['findings']
    max_findings = int(getattr(settings, 'OPS_ANALYST_MAX_FINDINGS', 10) or 10)
    if not 1 <= len(findings) <= max_findings:
        raise AnalysisValidationError('finding count is outside the configured bound')

    all_finding_execution_refs: set[str] = set()
    all_finding_evidence_refs: set[str] = set()

    for ref in output['affected_execution_refs']:
        if ref not in execution_refs:
            raise AnalysisValidationError('unsupported execution reference')
    for ref in output['evidence_refs']:
        if ref not in evidence_refs:
            raise AnalysisValidationError('unsupported evidence reference')

    for finding in findings:
        finding_execution_refs = set(finding['affected_execution_refs'])
        finding_evidence_refs = set(finding['evidence_refs'])
        all_finding_execution_refs.update(finding_execution_refs)
        all_finding_evidence_refs.update(finding_evidence_refs)

        for ref in finding_execution_refs:
            if ref not in execution_refs:
                raise AnalysisValidationError('unsupported execution reference in finding')
            # Every grouped execution needs at least one structured evidence ref
            # that belongs to it. Error text alone cannot support a cause.
            has_structural = any(
                candidate.startswith(f'{ref}:')
                and any(candidate.endswith(suffix) or suffix in candidate for suffix in _STRUCTURAL_EVIDENCE_SUFFIXES)
                for candidate in finding_evidence_refs
            )
            if not has_structural:
                raise AnalysisValidationError('finding lacks structured evidence for an execution')
        for ref in finding_evidence_refs:
            if ref not in evidence_refs:
                raise AnalysisValidationError('unsupported evidence reference in finding')

    if set(output['affected_execution_refs']) != all_finding_execution_refs:
        raise AnalysisValidationError('top-level execution refs must match findings')
    if set(output['evidence_refs']) != all_finding_evidence_refs:
        raise AnalysisValidationError('top-level evidence refs must match findings')

    categories = {finding['failure_category'] for finding in findings}
    if len(categories) > 1 and output['failure_category'] != FailureCategory.UNKNOWN:
        raise AnalysisValidationError('conflicting categories require the unknown category')
    if len(categories) == 1 and output['failure_category'] not in categories | {FailureCategory.UNKNOWN}:
        raise AnalysisValidationError('primary category conflicts with findings')

    _reject_unsafe_recommendations(output)
    return output


def _analysis_key(*, tenant_id: int, execution_refs: set[str], prompt_version: int) -> str:
    material = '|'.join([
        'execution_failure_analysis',
        str(tenant_id),
        ','.join(sorted(execution_refs)),
        ANALYSIS_PROMPT_NAME,
        str(prompt_version),
    ])
    return hashlib.sha256(material.encode('utf-8')).hexdigest()


def analyze_execution_failures(
    *,
    principal,
    tenant_id: int,
    requested_by_human=None,
    correlation_id: str = '',
    days: int | None = None,
    limit: int | None = None,
    budget=None,
    provider_name: str | None = None,
) -> dict:
    """Analyze a bounded set of failed executions and draft one draft proposal."""
    assert_intelligence_enabled()
    _assert_read_only_principal(principal)

    try:
        tenant_id = int(tenant_id)
    except (TypeError, ValueError):
        raise ToolAccessDenied('a valid tenant context is required') from None
    if tenant_id <= 0:
        raise ToolAccessDenied('a valid tenant context is required')

    window_days = _bounded_int(days, 'OPS_ANALYST_MAX_WINDOW_DAYS', 30, 90)
    record_limit = _bounded_int(limit, 'OPS_ANALYST_MAX_EXECUTIONS', 10, 20)

    context = tool_context_for(
        principal,
        tenant_id=tenant_id,
        correlation_id=str(correlation_id or '')[:64],
    )
    tool_output = build_default_registry().invoke(
        FAILURE_TOOL,
        {'days': window_days, 'limit': record_limit},
        context,
    )

    executions = tool_output['executions']
    if not executions:
        return {
            'status': 'no_failures',
            'tool_output': tool_output,
            'analysis': None,
            'invocation': None,
            'proposal': None,
            'created_proposal': False,
            'analysis_key': '',
        }

    execution_refs = {item['execution_ref'] for item in executions}
    evidence_refs = set(tool_output['evidence_refs'])

    # All operational content is wrapped as untrusted, JSON-encoded data. The
    # system prompt forbids following instructions found inside these tags.
    variables = {
        'tenant_label': f'tenant {tenant_id}',
        'request_text': (
            'Classify the bounded failed executions, group only when evidence '
            'supports it, and recommend safe human review steps.'
        ),
        'allowed_execution_refs': '\n'.join(sorted(execution_refs)),
        'allowed_evidence_refs': '\n'.join(sorted(evidence_refs)),
        'execution_context': json.dumps(tool_output, sort_keys=True, separators=(',', ':')),
    }

    governed = analyze_request(
        principal=principal,
        variables=variables,
        prompt_name=ANALYSIS_PROMPT_NAME,
        correlation_id=correlation_id,
        budget=budget,
        provider_name=provider_name,
    )

    analysis = verify_analysis_output(
        governed['output'],
        execution_refs=execution_refs,
        evidence_refs=evidence_refs,
    )

    invocation = governed['invocation']
    prompt = governed['prompt']
    key = _analysis_key(
        tenant_id=tenant_id,
        execution_refs=execution_refs,
        prompt_version=prompt.version,
    )
    proposal, created = create_analysis_proposal(
        analysis_key=key,
        tenant_id=tenant_id,
        analysis=analysis,
        confidence_score=_CONFIDENCE_SCORES[analysis['confidence']],
        proposed_by_principal=principal,
        model_invocation=invocation,
        provider=invocation.provider,
        model_name=invocation.model_name,
        prompt_name=prompt.name,
        prompt_version=prompt.version,
        correlation_id=str(correlation_id or '')[:64],
        tool_names=(FAILURE_TOOL,),
        requested_by_human=requested_by_human,
    )

    record_event(
        event_type='analyst.execution_failures',
        action='analyze_execution_failures',
        actor_type=ActorType.AI,
        principal=principal,
        object_type='OperationalProposal',
        object_id=proposal.pk,
        payload={
            'tenant_id': tenant_id,
            'execution_count': len(executions),
            'failure_category': analysis['failure_category'],
            'prompt_name': prompt.name,
            'prompt_version': prompt.version,
            'duplicate': not created,
        },
        correlation_id=correlation_id,
    )

    return {
        'status': 'analyzed',
        'tool_output': tool_output,
        'analysis': analysis,
        'invocation': invocation,
        'prompt': prompt,
        'proposal': proposal,
        'created_proposal': created,
        'duplicate': not created,
        'analysis_key': key,
    }
