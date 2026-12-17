"""Token and cost budget interfaces.

Budgets are evaluated before a provider call and again on the result.  A
breach raises :class:`BudgetExceeded` and is recorded as a failed invocation;
it never silently truncates and proceeds.
"""
from __future__ import annotations

from dataclasses import dataclass
from decimal import Decimal

from django.conf import settings

from ops_common.exceptions import BudgetExceeded


def estimate_tokens(text: str) -> int:
    # Conservative, provider-neutral heuristic.  A real provider adapter should
    # use the vendor's tokenizer once a vendor is approved.
    return max(1, len(str(text or '')) // 4)


@dataclass(frozen=True)
class Budget:
    max_input_tokens: int
    max_output_tokens: int
    max_cost: Decimal

    @classmethod
    def from_settings(cls) -> 'Budget':
        return cls(
            max_input_tokens=int(getattr(settings, 'OPS_INTELLIGENCE_MAX_INPUT_TOKENS', 4000)),
            max_output_tokens=int(getattr(settings, 'OPS_INTELLIGENCE_MAX_OUTPUT_TOKENS', 1024)),
            max_cost=Decimal(str(getattr(settings, 'OPS_INTELLIGENCE_MAX_COST', '0'))),
        )

    def check_input(self, estimated_input_tokens: int) -> None:
        if estimated_input_tokens > self.max_input_tokens:
            raise BudgetExceeded('input token budget exceeded')

    def check_result(self, output_tokens: int, cost_estimate: Decimal) -> None:
        if output_tokens > self.max_output_tokens:
            raise BudgetExceeded('output token budget exceeded')
        if self.max_cost > 0 and Decimal(cost_estimate) > self.max_cost:
            raise BudgetExceeded('cost budget exceeded')
