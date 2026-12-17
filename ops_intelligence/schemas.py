"""Structured output schemas for governed intelligence.

The proposal schema is deliberately narrow.  A model may describe a proposed
action, but the output contains no executable code, no credentials, no URLs to
fetch and no database identifiers beyond what a human supplies later.
"""
from __future__ import annotations

from ops_common.enums import ConfidenceLevel, FailureCategory, RiskClass

PROPOSAL_OUTPUT_SCHEMA = {
    'type': 'object',
    'properties': {
        'title': {'type': 'string', 'minLength': 1, 'maxLength': 200},
        'summary': {'type': 'string', 'minLength': 1, 'maxLength': 2000},
        'intent': {'type': 'string', 'minLength': 1, 'maxLength': 120},
        'risk_class': {'type': 'string', 'enum': ['low', 'medium', 'high', 'critical']},
        'reversible': {'type': 'boolean'},
        'confidence': {'type': 'number', 'minimum': 0, 'maximum': 1},
        'steps': {
            'type': 'array',
            'maxItems': 20,
            'items': {
                'type': 'object',
                'properties': {
                    'order': {'type': 'integer', 'minimum': 1},
                    'action': {'type': 'string', 'minLength': 1, 'maxLength': 80},
                    'description': {'type': 'string', 'minLength': 1, 'maxLength': 500},
                },
                'required': ['order', 'action', 'description'],
                'additionalProperties': False,
            },
        },
        'evidence': {
            'type': 'array',
            'maxItems': 20,
            'items': {
                'type': 'object',
                'properties': {
                    'source': {'type': 'string', 'minLength': 1, 'maxLength': 120},
                    'reference': {'type': 'string', 'minLength': 1, 'maxLength': 300},
                },
                'required': ['source', 'reference'],
                'additionalProperties': False,
            },
        },
        'requires_tools': {
            'type': 'array',
            'maxItems': 20,
            'items': {'type': 'string', 'minLength': 1, 'maxLength': 120},
        },
    },
    'required': [
        'title', 'summary', 'intent', 'risk_class', 'reversible', 'confidence',
        'steps', 'evidence', 'requires_tools',
    ],
    'additionalProperties': False,
}


_EXECUTION_REF = {
    'type': 'string',
    'pattern': '^execution:\\d+$',
    'maxLength': 40,
}

_EVIDENCE_REF = {
    'type': 'string',
    'pattern': '^execution:\\d+:',
    'maxLength': 120,
}

_RECOMMENDED_ACTION = {'type': 'string', 'minLength': 1, 'maxLength': 500}
_SHORT_TEXT = {'type': 'string', 'minLength': 1, 'maxLength': 300}

_FINDING_SCHEMA = {
    'type': 'object',
    'properties': {
        'failure_category': {'type': 'string', 'enum': list(FailureCategory.values)},
        'affected_execution_refs': {
            'type': 'array',
            'minItems': 1,
            'maxItems': 20,
            'uniqueItems': True,
            'items': _EXECUTION_REF,
        },
        'evidence_refs': {
            'type': 'array',
            'minItems': 1,
            'maxItems': 20,
            'uniqueItems': True,
            'items': _EVIDENCE_REF,
        },
        'likely_cause': {'type': 'string', 'minLength': 1, 'maxLength': 500},
        'alternative_explanations': {
            'type': 'array', 'minItems': 1, 'maxItems': 5, 'items': _SHORT_TEXT,
        },
        'confidence': {'type': 'string', 'enum': list(ConfidenceLevel.values)},
        'risk_level': {'type': 'string', 'enum': list(RiskClass.values)},
        'recommended_actions': {
            'type': 'array', 'minItems': 1, 'maxItems': 10, 'items': _RECOMMENDED_ACTION,
        },
        'missing_information': {
            'type': 'array', 'minItems': 1, 'maxItems': 10, 'items': _SHORT_TEXT,
        },
    },
    'required': [
        'failure_category', 'affected_execution_refs', 'evidence_refs', 'likely_cause',
        'alternative_explanations', 'confidence', 'risk_level', 'recommended_actions',
        'missing_information',
    ],
    'additionalProperties': False,
}

#: Strict contract for the Operations Analyst's execution-failure analysis.
#:
#: The model supplies judgements and references only.  The agent service checks
#: every reference against the governed tool snapshot before any proposal is
#: persisted, so invented execution ids, evidence and tool names are rejected.
EXECUTION_FAILURE_ANALYSIS_SCHEMA = {
    'type': 'object',
    'properties': {
        'summary': {'type': 'string', 'minLength': 1, 'maxLength': 2000},
        'findings': {'type': 'array', 'minItems': 1, 'maxItems': 10, 'items': _FINDING_SCHEMA},
        'failure_category': {'type': 'string', 'enum': list(FailureCategory.values)},
        'affected_execution_refs': {
            'type': 'array',
            'minItems': 1,
            'maxItems': 20,
            'uniqueItems': True,
            'items': _EXECUTION_REF,
        },
        'evidence_refs': {
            'type': 'array',
            'minItems': 1,
            'maxItems': 20,
            'uniqueItems': True,
            'items': _EVIDENCE_REF,
        },
        'likely_cause': {'type': 'string', 'minLength': 1, 'maxLength': 500},
        'alternative_explanations': {
            'type': 'array', 'minItems': 1, 'maxItems': 5, 'items': _SHORT_TEXT,
        },
        'confidence': {'type': 'string', 'enum': list(ConfidenceLevel.values)},
        'risk_level': {'type': 'string', 'enum': list(RiskClass.values)},
        'recommended_actions': {
            'type': 'array', 'minItems': 1, 'maxItems': 10, 'items': _RECOMMENDED_ACTION,
        },
        'missing_information': {
            'type': 'array', 'minItems': 1, 'maxItems': 10, 'items': _SHORT_TEXT,
        },
    },
    'required': [
        'summary', 'findings', 'failure_category', 'affected_execution_refs', 'evidence_refs',
        'likely_cause', 'alternative_explanations', 'confidence', 'risk_level',
        'recommended_actions', 'missing_information',
    ],
    'additionalProperties': False,
}
