"""Provider-neutral contract for structured intelligence.

Providers receive prompts that have already been redacted.  They return a
structured object which the service layer validates against the active prompt's
strict output schema before anything is persisted or acted on.
"""
from __future__ import annotations

from dataclasses import dataclass, field
from decimal import Decimal
from typing import Any, Mapping, Protocol


@dataclass(frozen=True)
class ProviderRequest:
    system_prompt: str
    user_prompt: str
    output_schema: Mapping[str, Any]
    max_output_tokens: int = 1024
    metadata: Mapping[str, Any] = field(default_factory=dict)


@dataclass(frozen=True)
class ProviderResult:
    structured_output: dict[str, Any]
    model_name: str
    input_tokens: int = 0
    output_tokens: int = 0
    cost_estimate: Decimal = Decimal('0')


class LLMProvider(Protocol):
    name: str

    def generate(self, request: ProviderRequest) -> ProviderResult:
        """Return a structured result.  Must raise on any failure."""
