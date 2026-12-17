"""Governed intelligence service.

Flow:

1. kill switch gate (fail-safe),
2. active principal + ``ops.propose`` scope check,
3. active, versioned prompt resolution,
4. input redaction, rendering and token-budget check,
5. provider call (deterministic mock or local, loopback-only Ollama),
6. strict output-schema validation and result budget check,
7. invocation record + audit event.

No proposal is created here and no action is executed.  The orchestrator owns
proposals; a human owns approval.
"""
from __future__ import annotations

import hashlib
from decimal import Decimal

from ops_common.enums import ActorType, InvocationStatus
from ops_common.exceptions import (
    BudgetExceeded,
    GovernanceError,
    PrincipalAuthenticationError,
    ProviderError,
    SchemaValidationError,
)
from ops_common.schema import validate

from ops_governance.audit import record_event
from ops_governance.kill_switch import assert_intelligence_enabled

from .budgets import Budget, estimate_tokens
from .models import ModelInvocation, PromptTemplate
from .prompts import PROMPT_NAME, register_default_prompts
from .providers.base import ProviderRequest
from .providers.factory import get_provider
from .redaction import render_variables

PROPOSE_SCOPE = 'ops.propose'


def _active_prompt(name: str) -> PromptTemplate:
    register_default_prompts()
    prompt = PromptTemplate.objects.filter(name=name, is_active=True).order_by('-version').first()
    if prompt is None:
        raise GovernanceError(f'no active prompt named {name!r}')
    return prompt


def _render(prompt: PromptTemplate, variables: dict) -> str:
    safe_variables = render_variables(variables)
    try:
        return prompt.user_template.format_map(safe_variables)
    except (KeyError, IndexError, ValueError):
        raise GovernanceError('prompt variables are incomplete') from None


def analyze_request(
    *,
    principal,
    variables: dict | None = None,
    prompt_name: str = PROMPT_NAME,
    correlation_id: str = '',
    budget: Budget | None = None,
    provider_name: str | None = None,
) -> dict:
    """Run a governed, read-only intelligence request."""
    assert_intelligence_enabled()

    if principal is None or not getattr(principal, 'is_active', False):
        raise PrincipalAuthenticationError('an active AI principal is required')
    if PROPOSE_SCOPE not in principal.active_scope_codes():
        raise PrincipalAuthenticationError('the principal cannot propose operations')

    prompt = _active_prompt(prompt_name)
    user_prompt = _render(prompt, variables or {})

    effective_budget = budget or Budget.from_settings()
    estimated_input = estimate_tokens(f'{prompt.system_prompt}\n{user_prompt}')
    effective_budget.check_input(estimated_input)

    provider = get_provider(provider_name)
    request = ProviderRequest(
        system_prompt=prompt.system_prompt,
        user_prompt=user_prompt,
        output_schema=prompt.output_schema or {},
        max_output_tokens=effective_budget.max_output_tokens,
        metadata={'prompt_name': prompt.name, 'prompt_version': prompt.version},
    )

    invocation = ModelInvocation(
        provider=provider.name,
        model_name='',
        prompt_template=prompt,
        prompt_name=prompt.name,
        prompt_version=prompt.version,
        prompt_sha256=hashlib.sha256(user_prompt.encode('utf-8')).hexdigest(),
        principal=principal,
        correlation_id=str(correlation_id or '')[:64],
        status=InvocationStatus.ERROR,
        structured_output={},
        input_tokens=estimated_input,
        output_tokens=0,
        cost_estimate=Decimal('0'),
    )

    try:
        result = provider.generate(request)
        # Validate against the prompt's own schema; never trust the provider.
        validate(result.structured_output, prompt.output_schema or {})
        effective_budget.check_result(int(result.output_tokens), Decimal(result.cost_estimate))
    except (BudgetExceeded, SchemaValidationError) as exc:
        invocation.error_code = str(getattr(exc, 'code', exc.__class__.__name__))[:64]
        invocation.save()
        record_event(
            event_type='intelligence.blocked',
            action='analyze_request',
            actor_type=ActorType.AI,
            principal=principal,
            object_type='ModelInvocation',
            object_id=invocation.pk,
            payload={'prompt': prompt.name, 'version': prompt.version, 'error': invocation.error_code},
            correlation_id=correlation_id,
        )
        raise
    except Exception as exc:
        # Provider exceptions expose a stable, value-free code.  Generic
        # exceptions never expose their message, which may contain raw data.
        invocation.error_code = str(getattr(exc, 'code', 'ProviderFailure'))[:64]
        invocation.save()
        record_event(
            event_type='intelligence.failed',
            action='analyze_request',
            actor_type=ActorType.AI,
            principal=principal,
            object_type='ModelInvocation',
            object_id=invocation.pk,
            payload={'prompt': prompt.name, 'version': prompt.version, 'error': invocation.error_code},
            correlation_id=correlation_id,
        )
        raise ProviderError('the intelligence provider failed') from None

    invocation.model_name = result.model_name[:120]
    invocation.status = InvocationStatus.SUCCESS
    invocation.input_tokens = int(result.input_tokens or estimated_input)
    invocation.structured_output = result.structured_output
    invocation.output_tokens = int(result.output_tokens)
    invocation.cost_estimate = Decimal(result.cost_estimate)
    invocation.save()

    record_event(
        event_type='intelligence.invoked',
        action='analyze_request',
        actor_type=ActorType.AI,
        principal=principal,
        object_type='ModelInvocation',
        object_id=invocation.pk,
        payload={
            'prompt': prompt.name,
            'version': prompt.version,
            'provider': invocation.provider,
            'input_tokens': invocation.input_tokens,
            'output_tokens': invocation.output_tokens,
        },
        correlation_id=correlation_id,
    )

    return {
        'invocation': invocation,
        'prompt': prompt,
        'output': result.structured_output,
    }
