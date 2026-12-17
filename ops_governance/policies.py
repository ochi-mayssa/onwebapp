"""Approval policy resolution.

Defaults are conservative and identical even before any policy rows exist:
high and critical risk proposals require two approvals; low and medium require
one.  A database policy may raise but never silently lower the built-in floor
for high/critical risk.
"""
from __future__ import annotations

from ops_common.enums import RiskClass

from .models import ApprovalPolicy

_DEFAULT_REQUIRED = {
    RiskClass.LOW: 1,
    RiskClass.MEDIUM: 1,
    RiskClass.HIGH: 2,
    RiskClass.CRITICAL: 2,
}

#: Hard floor that a policy row cannot go below.
_FLOOR = {
    RiskClass.LOW: 1,
    RiskClass.MEDIUM: 1,
    RiskClass.HIGH: 2,
    RiskClass.CRITICAL: 2,
}


def policy_for(risk_class: str) -> ApprovalPolicy | None:
    return ApprovalPolicy.objects.filter(risk_class=risk_class, is_active=True).first()


def required_approvals_for(risk_class: str) -> int:
    floor = _FLOOR.get(risk_class, 1)
    policy = policy_for(risk_class)
    if policy is None:
        return _DEFAULT_REQUIRED.get(risk_class, 1)
    return max(int(policy.required_approvals or 1), floor)


def allowed_approver_groups_for(risk_class: str) -> list[str]:
    policy = policy_for(risk_class)
    if policy and policy.allowed_approver_groups:
        return list(policy.allowed_approver_groups)
    return []
