"""Fail-safe kill switch for intelligence-driven operations.

The switch is disabled by default.  Intelligence is permitted only when the
deployment setting ``OPS_INTELLIGENCE_ENABLED`` is true *and* a human manager
has explicitly enabled the singleton switch.  Phase 5 dispatch additionally
requires ``OPS_EXECUTION_ENABLED``.  Any error while reading the switch is
treated as disabled.
"""
from __future__ import annotations

from django.conf import settings

from ops_common.enums import ActorType
from ops_common.exceptions import KillSwitchBlocked

from .audit import record_event
from .models import KillSwitch


def _setting_enabled() -> bool:
    return bool(getattr(settings, 'OPS_INTELLIGENCE_ENABLED', False))


def is_intelligence_enabled() -> bool:
    if not _setting_enabled():
        return False
    try:
        return bool(KillSwitch.load().is_enabled)
    except Exception:
        # Fail closed if the switch cannot be read.
        return False


def assert_intelligence_enabled() -> None:
    if not is_intelligence_enabled():
        raise KillSwitchBlocked('intelligence-driven operations are disabled by the kill switch')


def _execution_setting_enabled() -> bool:
    return bool(getattr(settings, 'OPS_EXECUTION_ENABLED', False))


def is_execution_enabled() -> bool:
    """Phase 5 dispatch gate; the human-controlled switch applies to both paths."""
    if not _execution_setting_enabled():
        return False
    try:
        return bool(KillSwitch.load().is_enabled)
    except Exception:
        return False


def assert_execution_enabled() -> None:
    if not is_execution_enabled():
        raise KillSwitchBlocked('controlled execution dispatch is disabled by the kill switch')


def set_kill_switch(*, enabled: bool, reason: str, actor_user, correlation_id: str = '') -> KillSwitch:
    """Enable or disable the switch.  Requires an authenticated human manager."""
    from automation.access import can_manage

    if not getattr(actor_user, 'is_authenticated', False):
        raise KillSwitchBlocked('an authenticated human is required to change the kill switch')
    if not can_manage(actor_user):
        raise KillSwitchBlocked('a human RPA manager is required to change the kill switch')

    switch = KillSwitch.load()
    switch.is_enabled = bool(enabled)
    switch.reason = str(reason or '')[:255]
    switch.updated_by = actor_user
    switch.save(update_fields=['is_enabled', 'reason', 'updated_by', 'updated_at'])

    record_event(
        event_type='kill_switch.changed',
        action='enable' if enabled else 'disable',
        actor_type=ActorType.HUMAN,
        actor_user=actor_user,
        object_type='KillSwitch',
        object_id=KillSwitch.SINGLETON_ID,
        payload={'enabled': bool(enabled), 'reason': switch.reason},
        correlation_id=correlation_id,
    )
    return switch


def status() -> dict:
    switch = KillSwitch.load()
    return {
        'setting_enabled': _setting_enabled(),
        'switch_enabled': bool(switch.is_enabled),
        'intelligence_enabled': is_intelligence_enabled(),
        'execution_enabled': is_execution_enabled(),
        'reason': switch.reason,
        'updated_at': switch.updated_at.isoformat() if switch.updated_at else None,
    }
