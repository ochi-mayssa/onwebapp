"""Deterministic, offline mock provider.

This is the *only* provider enabled in Phase 2.  It makes no network calls and
echoes no prompt content.  Its output is intentionally low-confidence so it can
never be mistaken for a real analysis.
"""
from __future__ import annotations

import hashlib
import re
from decimal import Decimal

from .base import ProviderRequest, ProviderResult


class MockProvider:
    name = 'mock'
    model_name = 'mock-governed-v1'

    @staticmethod
    def _is_analysis_request(request: ProviderRequest) -> bool:
        properties = request.output_schema.get('properties') or {}
        return 'findings' in properties and 'failure_category' in properties

    @staticmethod
    def _analysis_output(request: ProviderRequest) -> dict:
        """Offline, low-confidence analysis using only refs in the prompt."""
        exec_refs = list(dict.fromkeys(re.findall(r'execution:\d+', request.user_prompt)))
        evidence_refs = list(dict.fromkeys(
            re.findall(r'execution:\d+:(?:status|failure_code|failure_reason|attempt_count|action:[^\s]+)', request.user_prompt)
        ))
        primary = exec_refs[:1]
        primary_prefix = f'{primary[0]}:' if primary else ''
        primary_evidence = [
            ref for ref in evidence_refs if primary_prefix and ref.startswith(primary_prefix)
        ][:4]
        cause = (
            'Evidence is insufficient to attribute a cause; the structured signals are '
            'limited and error text alone is not treated as proof.'
        )
        actions = ['A human reviewer should inspect the referenced execution evidence before deciding next steps.']
        missing = [
            'No additional structured evidence was supplied for this execution.',
        ]
        alternatives = ['The recorded failure code may be incomplete or stale.']
        return {
            'summary': 'Deterministic mock analysis. No external model was called and no action is authorized.',
            'findings': [{
                'failure_category': 'unknown',
                'affected_execution_refs': primary,
                'evidence_refs': primary_evidence,
                'likely_cause': cause,
                'alternative_explanations': alternatives,
                'confidence': 'low',
                'risk_level': 'low',
                'recommended_actions': actions,
                'missing_information': missing,
            }],
            'failure_category': 'unknown',
            'affected_execution_refs': primary,
            'evidence_refs': primary_evidence,
            'likely_cause': cause,
            'alternative_explanations': alternatives,
            'confidence': 'low',
            'risk_level': 'low',
            'recommended_actions': actions,
            'missing_information': missing,
        }

    def generate(self, request: ProviderRequest) -> ProviderResult:
        if self._is_analysis_request(request):
            output = self._analysis_output(request)
            return ProviderResult(
                structured_output=output,
                model_name=self.model_name,
                input_tokens=max(1, len(request.user_prompt) // 4),
                output_tokens=max(1, len(str(output)) // 4),
                cost_estimate=Decimal('0'),
            )

        digest = hashlib.sha256(
            f'{request.system_prompt}\n{request.user_prompt}'.encode('utf-8')
        ).hexdigest()
        token = digest[:8]
        output = {
            'title': f'Mock proposal {token}',
            'summary': 'Deterministic mock analysis. No external model was called and no action is authorized.',
            'intent': 'mock_analysis',
            'risk_class': 'medium',
            'reversible': True,
            'confidence': 0.0,
            'steps': [
                {
                    'order': 1,
                    'action': 'review',
                    'description': 'A human must review the mock proposal before any next step.',
                }
            ],
            'evidence': [],
            'requires_tools': [],
        }
        input_tokens = max(1, len(request.user_prompt) // 4)
        output_tokens = max(1, len(str(output)) // 4)
        return ProviderResult(
            structured_output=output,
            model_name=self.model_name,
            input_tokens=input_tokens,
            output_tokens=output_tokens,
            # Mock inference is free; keep the field for the real provider budget.
            cost_estimate=Decimal('0'),
        )
