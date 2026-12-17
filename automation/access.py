"""Dedicated access control for the internal RPA console.

Django's ``is_staff`` flag is an *admin-site* flag. It must not implicitly grant
access to OnWebApp's internal RPA operations: a staff account can exist for the
Django admin without being trusted to run or approve automations.

RPA access is explicit. Superusers always pass; every other user must belong to
one of the dedicated groups below:

* ``RPA Operators``  - view the console and start/retry executions.
* ``RPA Approvers``  - view the console, approve requests and workflow versions.
* ``RPA Managers``   - full control: create/edit workflows and versions, operate,
  and approve.

Anonymous users are redirected to the login page; authenticated users without a
role receive a 403 rather than a marketing-page redirect, so the boundary is
unambiguous.
"""
from __future__ import annotations

from functools import wraps

from django.contrib.auth.views import redirect_to_login
from django.core.exceptions import PermissionDenied

GROUP_OPERATORS = 'RPA Operators'
GROUP_APPROVERS = 'RPA Approvers'
GROUP_MANAGERS = 'RPA Managers'

RPA_GROUPS = (GROUP_OPERATORS, GROUP_APPROVERS, GROUP_MANAGERS)

_OPERATE_GROUPS = (GROUP_OPERATORS, GROUP_MANAGERS)
_APPROVE_GROUPS = (GROUP_APPROVERS, GROUP_MANAGERS)
_MANAGE_GROUPS = (GROUP_MANAGERS,)

ROLE_OPERATOR = 'operator'
ROLE_APPROVER = 'approver'
ROLE_MANAGER = 'manager'


def _authenticated(user) -> bool:
    return bool(user and user.is_authenticated)


def _in_any_group(user, names) -> bool:
    if not _authenticated(user):
        return False
    return user.groups.filter(name__in=names).exists()


def has_rpa_access(user) -> bool:
    """Read access to dashboards, lists, details and exports."""
    if not _authenticated(user):
        return False
    return bool(user.is_superuser or _in_any_group(user, RPA_GROUPS))


def can_operate(user) -> bool:
    """Start or retry executions."""
    if not _authenticated(user):
        return False
    return bool(user.is_superuser or _in_any_group(user, _OPERATE_GROUPS))


def can_approve(user) -> bool:
    """Approve incoming requests and workflow versions."""
    if not _authenticated(user):
        return False
    return bool(user.is_superuser or _in_any_group(user, _APPROVE_GROUPS))


def can_manage(user) -> bool:
    """Create and edit workflows and workflow versions."""
    if not _authenticated(user):
        return False
    return bool(user.is_superuser or _in_any_group(user, _MANAGE_GROUPS))


def roles_for(user) -> list[str]:
    """Human-readable role labels for templates/tests."""
    if not _authenticated(user):
        return []
    if user.is_superuser:
        return [ROLE_MANAGER, ROLE_APPROVER, ROLE_OPERATOR]
    roles = []
    if _in_any_group(user, (GROUP_OPERATORS,)):
        roles.append(ROLE_OPERATOR)
    if _in_any_group(user, (GROUP_APPROVERS,)):
        roles.append(ROLE_APPROVER)
    if _in_any_group(user, (GROUP_MANAGERS,)):
        roles.append(ROLE_MANAGER)
    return roles


def _rpa_required(check):
    """Authenticate, then enforce ``check`` with a 403 on failure."""

    def decorator(view_func):
        @wraps(view_func)
        def _wrapped(request, *args, **kwargs):
            if not _authenticated(request.user):
                return redirect_to_login(request.get_full_path())
            if not check(request.user):
                raise PermissionDenied
            return view_func(request, *args, **kwargs)

        return _wrapped

    return decorator


# Any RPA role (or superuser) may read the console.
rpa_view_required = _rpa_required(has_rpa_access)
# Operators/managers may start and retry executions.
rpa_operate_required = _rpa_required(can_operate)
# Approvers/managers may approve requests and versions.
rpa_approve_required = _rpa_required(can_approve)
# Managers may create/edit workflows and versions.
rpa_manage_required = _rpa_required(can_manage)
