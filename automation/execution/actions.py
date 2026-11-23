"""Explicitly approved action handlers.

There is intentionally no dynamic import, ``eval``, ``exec`` or customer-supplied
Python path here. A workflow can only refer to a type registered in ``REGISTRY``.
"""

from __future__ import annotations

import logging
import re
import time
import uuid
from dataclasses import dataclass, field
from typing import Any, Callable

from django.conf import settings
from django.core.exceptions import ValidationError
from django.core.mail import EmailMessage
from django.core.validators import validate_email

from ..models import IntegrationConnection
from ..security.redaction import is_sensitive_key
from ..security.ssrf import (
    OutboundRequestBlocked,
    OutboundRequestError,
    safe_http_request,
)
from .artifacts import save_screenshot
from .browser import (
    BROWSER_ACTION_TYPES,
    cleanup_action_runtime,
    get_browser_session,
    workflow_uses_browser_actions,
)
from .errors import ActionError, ExecutionConfigurationError

logger = logging.getLogger('automation')

DEFAULT_MAX_EMAIL_RECIPIENTS = 20
MAX_EMAIL_BODY_BYTES = 200_000
MAX_HTTP_BODY_BYTES = 100_000
MAX_HEADER_COUNT = 20
MAX_HEADER_VALUE = 2_000
DISALLOWED_HTTP_HEADERS = {
    'authorization',
    'cookie',
    'host',
    'content-length',
    'transfer-encoding',
    'connection',
    'proxy-authorization',
    'proxy-connection',
    'upgrade',
}


@dataclass(frozen=True)
class ActionContext:
    execution: Any
    workflow: Any
    customer: Any
    # Mutable per-attempt state is intentionally isolated from persisted config.
    runtime: dict[str, Any] = field(default_factory=dict)
    deadline: float | None = None
    # Phase 5.1 durable action identity, supplied by the engine. It is never
    # accepted from workflow config or user input.
    action_idempotency_key: str | None = None
    action_state_id: int | None = None


@dataclass(frozen=True)
class ActionHandler:
    type: str
    execute: Callable[[dict[str, Any], ActionContext], dict[str, Any]]


def _send_email(*, subject: str, body: str, from_email: str, recipients: list[str], html: bool) -> dict[str, Any]:
    """Indirection so unit tests can mock delivery without touching SMTP.

    A stable client Message-ID lets operators correlate a SMTP acceptance with
    this action without persisting recipients or message bodies.
    """
    client_message_id = f'<{uuid.uuid4().hex}@onwebapp.invalid>'
    message = EmailMessage(
        subject=subject,
        body=body,
        from_email=from_email,
        to=recipients,
        headers={'Message-ID': client_message_id},
    )
    if html:
        message.content_subtype = 'html'
    accepted = message.send(fail_silently=False)
    return {
        'accepted_count': int(accepted or 0),
        'client_message_id': client_message_id,
    }


def _validate_plain_text(value: Any, field: str, *, max_length: int) -> str:
    if not isinstance(value, str) or not value.strip():
        raise ActionError(f'{field} is required.', code='invalid_action_config')
    if len(value) > max_length:
        raise ActionError(f'{field} is too long.', code='invalid_action_config')
    return value


def _validate_email_config(config: dict[str, Any]) -> dict[str, Any]:
    if not isinstance(config, dict):
        raise ActionError('Email action config must be an object.', code='invalid_action_config')

    recipients = config.get('to')
    if isinstance(recipients, str):
        recipients = [part for part in recipients.replace(';', ',').split(',') if part.strip()]
    if not isinstance(recipients, list) or not recipients:
        raise ActionError('At least one email recipient is required.', code='invalid_action_config')
    max_recipients = int(getattr(settings, 'AUTOMATION_MAX_EMAIL_RECIPIENTS', DEFAULT_MAX_EMAIL_RECIPIENTS))
    if len(recipients) > max_recipients:
        raise ActionError('Too many email recipients.', code='invalid_action_config')

    clean_recipients: list[str] = []
    for recipient in recipients:
        if not isinstance(recipient, str):
            raise ActionError('Email recipients must be strings.', code='invalid_action_config')
        recipient = recipient.strip()
        try:
            validate_email(recipient)
        except ValidationError as exc:
            raise ActionError('Email recipient is invalid.', code='invalid_action_config') from exc
        clean_recipients.append(recipient)

    subject = _validate_plain_text(config.get('subject'), 'subject', max_length=255)
    body = _validate_plain_text(config.get('body'), 'body', max_length=MAX_EMAIL_BODY_BYTES)

    from_email = config.get('from_email') or getattr(settings, 'DEFAULT_FROM_EMAIL', None)
    if not from_email:
        raise ActionError('A sender address is required.', code='invalid_action_config')
    if config.get('from_email'):
        try:
            validate_email(from_email)
        except ValidationError as exc:
            raise ActionError('Sender address is invalid.', code='invalid_action_config') from exc

    html = config.get('html', False)
    if not isinstance(html, bool):
        raise ActionError('html must be a boolean.', code='invalid_action_config')

    return {
        'to': clean_recipients,
        'subject': subject,
        'body': body,
        'from_email': str(from_email),
        'html': html,
    }


def execute_email_action(config: dict[str, Any], context: ActionContext) -> dict[str, Any]:
    clean = _validate_email_config(config)
    try:
        delivery = _send_email(**clean) or {}
    except Exception as exc:
        # SMTP has no generic "definitely not sent" failure. A connection can
        # drop after DATA was accepted, so this is never auto-retried.
        logger.warning('Email outcome unknown for execution %s: %s', context.execution.pk, exc.__class__.__name__)
        raise ActionError(
            'Email delivery outcome is unknown; the message may have been accepted.',
            code='email_delivery_outcome_unknown',
            retryable=False,
            failure_classification='post_send_unknown',
            metadata={'delivery_acceptance': 'unknown', 'failure_phase': 'post_send'},
        ) from exc

    if isinstance(delivery, dict):
        accepted = int(delivery.get('accepted_count', 0) or 0)
        provider_id = delivery.get('provider_message_id') or None
        client_id = delivery.get('client_message_id') or None
    else:
        # Preserve compatibility with simple mocked/testing backends.
        accepted = 1 if delivery else 0
        provider_id = getattr(delivery, 'provider_message_id', None)
        client_id = getattr(delivery, 'client_message_id', None)
    if accepted <= 0:
        raise ActionError(
            'Email provider did not confirm acceptance; delivery outcome is unknown.',
            code='email_delivery_outcome_unknown',
            retryable=False,
            failure_classification='post_send_unknown',
            metadata={'delivery_acceptance': 'unknown', 'failure_phase': 'post_send'},
        )

    result: dict[str, Any] = {
        'recipients': len(clean['to']),
        'html': clean['html'],
        'delivery_acceptance': 'accepted_by_provider',
    }
    if provider_id:
        result['provider_message_id'] = str(provider_id)[:200]
    if client_id:
        result['client_message_id'] = str(client_id)[:200]
    return result


def _validate_http_headers(value: Any) -> dict[str, str]:
    if value is None:
        return {}
    if not isinstance(value, dict) or len(value) > MAX_HEADER_COUNT:
        raise ActionError('HTTP headers must be a small object.', code='invalid_action_config')
    clean: dict[str, str] = {}
    for key, header_value in value.items():
        if not isinstance(key, str) or not isinstance(header_value, str):
            raise ActionError('HTTP headers must be string pairs.', code='invalid_action_config')
        lower = key.strip().lower()
        if lower in DISALLOWED_HTTP_HEADERS or is_sensitive_key(lower):
            raise ActionError(
                'Sensitive or transport headers must be supplied by an integration connection.',
                code='invalid_action_config',
            )
        if not lower or len(lower) > 100 or len(header_value) > MAX_HEADER_VALUE:
            raise ActionError('HTTP header is invalid.', code='invalid_action_config')
        if '\r' in header_value or '\n' in header_value or ':' in lower:
            raise ActionError('HTTP header contains invalid characters.', code='invalid_action_config')
        clean[lower] = header_value
    return clean


def _load_connection(context: ActionContext, connection_id: Any) -> IntegrationConnection:
    if connection_id in (None, ''):
        raise ActionError('This action requires an integration connection.', code='invalid_action_config')
    try:
        connection_id = int(connection_id)
    except (TypeError, ValueError) as exc:
        raise ActionError('connection_id must be an integer.', code='invalid_action_config') from exc
    try:
        connection = IntegrationConnection.objects.get(
            pk=connection_id,
            customer=context.customer,
            status='active',
        )
    except IntegrationConnection.DoesNotExist as exc:
        # Deliberately do not reveal whether another tenant owns the connection.
        raise ActionError('Integration connection is not available.', code='connection_not_found') from exc
    return connection


def _credential_value(credentials: dict[str, Any], credential_key: str) -> str:
    candidates = [credential_key, 'token', 'api_key', 'access_token', 'secret']
    for key in candidates:
        value = credentials.get(key)
        if isinstance(value, str) and value:
            return value
    raise ActionError('Integration connection has no usable credential.', code='credential_missing')


RETRY_SAFETY_POLICIES = frozenset({'provider_idempotency', 'safe', 'none'})
SAFE_HTTP_METHODS = frozenset({'GET', 'HEAD'})


def _http_retry_safety(method: str, config: dict[str, Any]) -> str:
    """Return the declared retry policy without making unsafe assumptions.

    GET/HEAD keep their historical safe retry behavior. Mutating methods may
    only be retried automatically when the approved workflow explicitly states
    that the provider supports idempotency keys or that a repeat is otherwise
    safe. Existing workflows without this key still execute once.
    """
    if method in SAFE_HTTP_METHODS:
        return 'safe'
    raw = config.get('retry_safety')
    if raw is None:
        return 'unspecified'
    policy = str(raw).strip().lower()
    if policy not in RETRY_SAFETY_POLICIES:
        raise ExecutionConfigurationError(
            'HTTP retry_safety must be provider_idempotency, safe, or none.'
        )
    return policy


def _http_retry_permitted(retry_safety: str) -> bool:
    return retry_safety in {'safe', 'provider_idempotency'}


def execute_http_action(config: dict[str, Any], context: ActionContext) -> dict[str, Any]:
    if not isinstance(config, dict):
        raise ActionError('HTTP action config must be an object.', code='invalid_action_config')

    allowed_keys = {
        'method', 'url', 'headers', 'json', 'body', 'timeout',
        'connection_id', 'auth_type', 'auth_header', 'credential_key',
        'retry_safety',
    }
    unknown = set(config) - allowed_keys
    if unknown:
        raise ExecutionConfigurationError(
            f'HTTP action contains unsupported keys: {", ".join(sorted(unknown))}.'
        )

    method = str(config.get('method', 'POST')).upper()
    retry_safety = _http_retry_safety(method, config)
    url = config.get('url')
    if not isinstance(url, str):
        raise ActionError('HTTP action URL is required.', code='invalid_action_config')

    headers = _validate_http_headers(config.get('headers'))
    json_body = config.get('json')
    text_body = config.get('body')
    if json_body is not None and text_body is not None:
        raise ActionError('Use either json or body, not both.', code='invalid_action_config')
    if isinstance(text_body, str):
        if len(text_body) > MAX_HTTP_BODY_BYTES:
            raise ActionError('HTTP body is too large.', code='invalid_action_config')
    elif text_body is not None:
        raise ActionError('HTTP body must be a string.', code='invalid_action_config')

    connection = _load_connection(context, config.get('connection_id'))
    auth_type = str(config.get('auth_type', 'bearer')).lower()
    if auth_type not in {'bearer', 'header'}:
        raise ActionError('auth_type must be bearer or header.', code='invalid_action_config')
    credential_key = str(config.get('credential_key', 'token'))
    try:
        credentials = connection.get_credentials()
    except Exception as exc:
        raise ActionError('Integration credentials could not be decrypted.', code='credential_error') from exc
    credential = _credential_value(credentials, credential_key)
    credential_headers = {'authorization'}
    if auth_type == 'bearer':
        headers['authorization'] = f'Bearer {credential}'
    else:
        auth_header = str(config.get('auth_header', 'x-api-key')).strip().lower()
        if auth_header in DISALLOWED_HTTP_HEADERS:
            raise ActionError('auth_header is a transport header.', code='invalid_action_config')
        if not auth_header or ':' in auth_header or '\n' in auth_header:
            raise ActionError('auth_header is invalid.', code='invalid_action_config')
        headers[auth_header] = credential
        credential_headers.add(auth_header)

    headers.setdefault('user-agent', 'OnWebApp-Automation/1.0')
    # The key belongs to this logical action, not the execution. It must not be
    # replaceable by workflow config or reused across different actions.
    idempotency_key = (
        str(context.action_idempotency_key or '').strip()
        or str(context.execution.execution_key)
    )
    headers['idempotency-key'] = idempotency_key
    request_metadata = {
        'http_method': method,
        'retry_safety': retry_safety,
        'idempotency_key': idempotency_key,
        'idempotency_scope': 'action',
        'provider_idempotency_support': retry_safety == 'provider_idempotency',
    }
    retry_permitted = _http_retry_permitted(retry_safety)

    try:
        response = safe_http_request(
            method,
            url,
            headers=headers,
            json_body=json_body,
            body=text_body,
            timeout=config.get('timeout'),
            sensitive_headers=credential_headers,
        )
    except OutboundRequestBlocked as exc:
        raise ActionError(
            'Outbound URL was blocked by network policy.',
            code='ssrf_blocked',
            failure_classification='pre_send',
            metadata=request_metadata,
        ) from exc
    except OutboundRequestError as exc:
        phase = getattr(exc, 'phase', 'post_send') or 'post_send'
        if phase == 'pre_send':
            raise ActionError(
                'Outbound HTTP request failed before the request was sent.',
                code='http_transport_error',
                retryable=bool(exc.retryable) and retry_permitted,
                failure_classification='pre_send',
                metadata={**request_metadata, 'failure_phase': 'pre_send'},
            ) from exc
        # The request may already be processing at the remote endpoint. A
        # stable key is only useful when the provider explicitly supports it.
        raise ActionError(
            'Outbound HTTP outcome is unknown; the request may have been processed.',
            code='http_outcome_unknown',
            retryable=False,
            failure_classification='post_send_unknown',
            metadata={**request_metadata, 'failure_phase': 'post_send'},
        ) from exc

    if response.status_code in {408, 425, 429} or response.status_code >= 500:
        if retry_permitted:
            raise ActionError(
                'Outbound endpoint returned a transient error.',
                code='http_retryable_status',
                retryable=True,
                failure_classification='post_send_confirmed',
                metadata={**request_metadata, 'failure_phase': 'post_send', 'status_code': response.status_code},
            )
        raise ActionError(
            'Outbound endpoint outcome is unknown after a transient response.',
            code='http_outcome_unknown',
            retryable=False,
            failure_classification='post_send_unknown',
            metadata={**request_metadata, 'failure_phase': 'post_send', 'status_code': response.status_code},
        )
    if not response.ok:
        raise ActionError(
            'Outbound endpoint rejected the request.',
            code='http_status_error',
            failure_classification='provider_rejected',
            metadata={**request_metadata, 'status_code': response.status_code},
        )

    result = dict(request_metadata)
    result.update({
        'status_code': response.status_code,
        'content_type': response.headers.get('Content-Type', ''),
        'response_bytes': len(response.body),
    })
    provider_request_id = response.headers.get('X-Request-Id')
    if provider_request_id:
        result['provider_request_id'] = str(provider_request_id)[:200]
    return result


# ===========================================================================
# Browser actions (dedicated worker only)
# ===========================================================================

CONNECTION_VARIABLE_RE = re.compile(
    r'^\{\{\s*connection\.(\d{1,12})\.([A-Za-z0-9_.-]{1,64})\s*\}\}$'
)
DEFAULT_BROWSER_NAVIGATION_TIMEOUT = 15.0
DEFAULT_BROWSER_ACTION_TIMEOUT = 10.0
DEFAULT_MAX_EXTRACT_FIELDS = 25
DEFAULT_MAX_RESULT_BYTES = 64 * 1024
BROWSER_WAIT_STATES = {'attached', 'visible', 'hidden', 'detached'}
BROWSER_WAIT_UNTIL = {'commit', 'domcontentloaded', 'load', 'networkidle'}


def _validate_action_config(config: Any, allowed_keys: set[str]) -> dict[str, Any]:
    if not isinstance(config, dict):
        raise ActionError('Browser action config must be an object.', code='invalid_action_config')
    unknown = set(config) - allowed_keys
    if unknown:
        raise ExecutionConfigurationError(
            f'Browser action contains unsupported keys: {", ".join(sorted(unknown))}.'
        )
    return config


def _browser_timeout(config: dict[str, Any], setting_name: str, default: float) -> float:
    try:
        maximum = float(getattr(settings, setting_name, default))
    except (TypeError, ValueError):
        maximum = float(default)
    value = config.get('timeout')
    if value is None:
        chosen = maximum
    else:
        try:
            chosen = min(float(value), maximum)
        except (TypeError, ValueError) as exc:
            raise ActionError('timeout must be a number.', code='invalid_action_config') from exc
    # The engine enforces the overall deadline and supplies the remaining time
    # on ActionContext; this helper only applies the per-action worker ceiling.
    return max(0.1, chosen)


def _context_timeout(config: dict[str, Any], context: ActionContext, *, navigation: bool) -> float:
    setting_name = (
        'AUTOMATION_BROWSER_NAVIGATION_TIMEOUT_SECONDS'
        if navigation
        else 'AUTOMATION_BROWSER_ACTION_TIMEOUT_SECONDS'
    )
    default = DEFAULT_BROWSER_NAVIGATION_TIMEOUT if navigation else DEFAULT_BROWSER_ACTION_TIMEOUT
    timeout = _browser_timeout(config, setting_name, default)
    deadline = getattr(context, 'deadline', None)
    if deadline is not None:
        timeout = min(timeout, max(0.1, float(deadline) - time.monotonic()))
    return timeout


def _browser_selector(value: Any) -> str:
    if not isinstance(value, str) or not value.strip():
        raise ActionError('A CSS selector is required.', code='invalid_action_config')
    if len(value) > 500:
        raise ActionError('CSS selector is too long.', code='invalid_action_config')
    if value.lstrip().startswith(('xpath=', 'xpath:', '//')):
        raise ActionError('Only CSS selectors are approved.', code='invalid_action_config')
    return value


def _browser_plain_text(value: Any, field: str, *, max_length: int) -> str:
    if not isinstance(value, str) or not value.strip():
        raise ActionError(f'{field} is required.', code='invalid_action_config')
    if len(value) > max_length:
        raise ActionError(f'{field} is too long.', code='invalid_action_config')
    return value


def _connection_credential(connection: IntegrationConnection, credential_key: str) -> str:
    try:
        credentials = connection.get_credentials()
    except Exception as exc:
        raise ActionError('Integration credentials could not be decrypted.', code='credential_error') from exc
    value = credentials.get(credential_key)
    if not isinstance(value, str) or not value:
        raise ActionError('Integration connection has no usable credential.', code='credential_missing')
    if len(value) > 4096:
        raise ActionError('Integration credential is too large.', code='credential_error')
    return value


def _resolve_fill_value(config: dict[str, Any], context: ActionContext) -> tuple[str, bool]:
    has_literal = 'value' in config
    has_connection = 'connection_id' in config
    has_variable = 'variable' in config
    if sum((has_literal, has_connection, has_variable)) != 1:
        raise ActionError(
            'Fill requires exactly one value source: value, variable, or connection_id.',
            code='invalid_action_config',
        )

    if has_literal:
        # Literal values are for non-secret text only. Credentials must come
        # from a client-scoped IntegrationConnection.
        if is_sensitive_key(config.get('name', '')) or is_sensitive_key(config.get('label', '')):
            raise ActionError(
                'Sensitive values must use an approved integration variable.',
                code='invalid_action_config',
            )
        return _browser_plain_text(config['value'], 'value', max_length=4000), False

    if has_variable:
        variable = _browser_plain_text(config['variable'], 'variable', max_length=200)
        match = CONNECTION_VARIABLE_RE.match(variable)
        if not match:
            raise ActionError(
                'variable must use {{connection.<id>.<key>}} syntax.',
                code='invalid_action_config',
            )
        connection = _load_connection(context, int(match.group(1)))
        return _connection_credential(connection, match.group(2)), True

    connection = _load_connection(context, config.get('connection_id'))
    credential_key = _browser_plain_text(
        config.get('credential_key'),
        'credential_key',
        max_length=64,
    )
    return _connection_credential(connection, credential_key), True


def execute_navigate_action(config: dict[str, Any], context: ActionContext) -> dict[str, Any]:
    clean = _validate_action_config(
        config,
        {'url', 'wait_for', 'wait_until', 'timeout'},
    )
    url = _browser_plain_text(clean.get('url'), 'url', max_length=2048)
    wait_until = str(clean.get('wait_until', 'domcontentloaded'))
    if wait_until not in BROWSER_WAIT_UNTIL:
        raise ActionError('wait_until is not supported.', code='invalid_action_config')

    session = get_browser_session(context)
    detail = session.goto(
        url,
        wait_until=wait_until,
        timeout=_context_timeout(clean, context, navigation=True),
    )

    wait_for = clean.get('wait_for')
    if wait_for is not None:
        if isinstance(wait_for, str):
            selector, state = wait_for, 'visible'
        elif isinstance(wait_for, dict):
            unknown = set(wait_for) - {'selector', 'state'}
            if unknown:
                raise ActionError('wait_for contains unsupported keys.', code='invalid_action_config')
            selector = _browser_selector(wait_for.get('selector'))
            state = str(wait_for.get('state', 'visible'))
        else:
            raise ActionError('wait_for must be a selector or object.', code='invalid_action_config')
        if state not in BROWSER_WAIT_STATES:
            raise ActionError('wait_for state is not supported.', code='invalid_action_config')
        detail['wait_for'] = session.wait_for(
            selector,
            state=state,
            timeout=_context_timeout({}, context, navigation=False),
        )
    return detail


def execute_wait_action(config: dict[str, Any], context: ActionContext) -> dict[str, Any]:
    clean = _validate_action_config(config, {'selector', 'state', 'timeout'})
    selector = _browser_selector(clean.get('selector'))
    state = str(clean.get('state', 'visible'))
    if state not in BROWSER_WAIT_STATES:
        raise ActionError('state is not supported.', code='invalid_action_config')
    session = get_browser_session(context)
    return session.wait_for(
        selector,
        state=state,
        timeout=_context_timeout(clean, context, navigation=False),
    )


def execute_click_action(config: dict[str, Any], context: ActionContext) -> dict[str, Any]:
    clean = _validate_action_config(config, {'selector', 'timeout'})
    selector = _browser_selector(clean.get('selector'))
    session = get_browser_session(context)
    return session.click(
        selector,
        timeout=_context_timeout(clean, context, navigation=False),
    )


def execute_fill_action(config: dict[str, Any], context: ActionContext) -> dict[str, Any]:
    clean = _validate_action_config(
        config,
        {'selector', 'value', 'variable', 'connection_id', 'credential_key', 'timeout', 'name', 'label'},
    )
    selector = _browser_selector(clean.get('selector'))
    value, sensitive = _resolve_fill_value(clean, context)
    session = get_browser_session(context)
    # The value is never included in the returned detail, logs or result.
    return session.fill(
        selector,
        value,
        timeout=_context_timeout(clean, context, navigation=False),
        sensitive=sensitive,
    )


def _validate_extract_fields(value: Any) -> list[dict[str, Any]]:
    if not isinstance(value, list) or not value:
        raise ActionError('extract requires a non-empty fields list.', code='invalid_action_config')
    max_fields = _setting_int_local(
        'AUTOMATION_BROWSER_MAX_EXTRACT_FIELDS',
        DEFAULT_MAX_EXTRACT_FIELDS,
    )
    if len(value) > max_fields:
        raise ActionError('Too many extraction fields.', code='invalid_action_config')

    clean_fields: list[dict[str, Any]] = []
    seen_names: set[str] = set()
    for item in value:
        if not isinstance(item, dict):
            raise ActionError('Each extraction field must be an object.', code='invalid_action_config')
        unknown = set(item) - {'name', 'selector', 'type', 'attribute', 'required', 'multiple'}
        if unknown:
            raise ExecutionConfigurationError(
                f'Extraction field contains unsupported keys: {", ".join(sorted(unknown))}.'
            )
        name = _browser_plain_text(item.get('name'), 'field name', max_length=100)
        if is_sensitive_key(name):
            raise ActionError(
                'Credential-like field names cannot be extracted.',
                code='invalid_action_config',
            )
        if name in seen_names:
            raise ActionError('Extraction field names must be unique.', code='invalid_action_config')
        seen_names.add(name)

        field_type = str(item.get('type', 'text'))
        if field_type not in {'text', 'attribute'}:
            raise ActionError('Extraction type must be text or attribute.', code='invalid_action_config')
        attribute = None
        if field_type == 'attribute':
            attribute = _browser_plain_text(item.get('attribute'), 'attribute', max_length=100)
        for flag in ('required', 'multiple'):
            if flag in item and not isinstance(item[flag], bool):
                raise ActionError(f'{flag} must be a boolean.', code='invalid_action_config')
        clean_fields.append({
            'name': name,
            'selector': _browser_selector(item.get('selector')),
            'type': field_type,
            'attribute': attribute,
            'required': bool(item.get('required', False)),
            'multiple': bool(item.get('multiple', False)),
        })
    return clean_fields


def _setting_int_local(name: str, default: int) -> int:
    try:
        return max(1, int(getattr(settings, name, default)))
    except (TypeError, ValueError):
        return default


def execute_extract_action(config: dict[str, Any], context: ActionContext) -> dict[str, Any]:
    clean = _validate_action_config(config, {'fields', 'timeout'})
    fields = _validate_extract_fields(clean.get('fields'))
    session = get_browser_session(context)
    extracted = session.extract(
        fields,
        timeout=_context_timeout(clean, context, navigation=False),
    )

    values = {item['name']: item.get('value') for item in extracted}
    context.runtime['extracted_values'] = values

    missing = [
        field['name']
        for field, item in zip(fields, extracted)
        if field['required'] and not item.get('found')
    ]
    if missing:
        raise ActionError(
            f'Required extraction field was not found: {", ".join(missing[:5])}.',
            code='browser_required_field_missing',
        )
    return {'fields': extracted, 'count': len(extracted)}


def execute_screenshot_action(config: dict[str, Any], context: ActionContext) -> dict[str, Any]:
    clean = _validate_action_config(config, {'full_page', 'name'})
    full_page = clean.get('full_page', False)
    if not isinstance(full_page, bool):
        raise ActionError('full_page must be a boolean.', code='invalid_action_config')
    name = clean.get('name') or 'screenshot.png'
    name = _browser_plain_text(name, 'name', max_length=200)
    if not str(name).lower().endswith('.png'):
        name = f'{name}.png'

    session = get_browser_session(context)
    try:
        payload = session.screenshot(
            full_page=full_page,
            timeout=_context_timeout({}, context, navigation=False),
        )
        artifact = save_screenshot(
            execution=context.execution,
            customer=context.customer,
            data=payload,
            display_name=name,
        )
    except ActionError:
        raise
    except (ValueError, OSError) as exc:
        raise ActionError('Screenshot artifact could not be stored.', code='browser_artifact_failed') from exc

    references = list(context.runtime.get('artifacts') or [])
    references.append(artifact.public_reference)
    context.runtime['artifacts'] = references
    return {
        'artifact': artifact.public_reference,
        'display_name': artifact.display_name,
        'content_type': artifact.content_type,
        'byte_size': artifact.byte_size,
        'full_page': full_page,
    }


def _assert_no_sensitive_keys(value: Any, *, path: str = '') -> None:
    if isinstance(value, dict):
        for key, item in value.items():
            key_text = str(key)
            if is_sensitive_key(key_text):
                raise ActionError(
                    'Sensitive keys cannot be stored in workflow results.',
                    code='invalid_action_config',
                )
            _assert_no_sensitive_keys(item, path=f'{path}.{key_text}' if path else key_text)
    elif isinstance(value, (list, tuple)):
        for item in value:
            _assert_no_sensitive_keys(item, path=path)


def _resolve_result_reference(reference: Any, context: ActionContext) -> Any:
    if isinstance(reference, str):
        match = re.fullmatch(r'extract\.([A-Za-z0-9_.-]{1,100})', reference.strip())
        if not match:
            raise ActionError(
                'Result references must use extract.<field_name>.',
                code='invalid_action_config',
            )
        name = match.group(1)
    elif isinstance(reference, dict):
        unknown = set(reference) - {'source', 'name', 'optional'}
        if unknown:
            raise ActionError('Result reference contains unsupported keys.', code='invalid_action_config')
        if str(reference.get('source', 'extract')) != 'extract':
            raise ActionError('Only extracted values can be referenced.', code='invalid_action_config')
        name = _browser_plain_text(reference.get('name'), 'reference name', max_length=100)
        optional = bool(reference.get('optional', False))
    else:
        raise ActionError('Result reference must be a string or object.', code='invalid_action_config')

    values = context.runtime.get('extracted_values') or {}
    if name not in values:
        if isinstance(reference, dict) and bool(reference.get('optional', False)):
            return None
        raise ActionError(
            f'Referenced extraction value is unavailable: {name}.',
            code='invalid_action_config',
        )
    return values[name]


def execute_save_result_action(config: dict[str, Any], context: ActionContext) -> dict[str, Any]:
    clean = _validate_action_config(config, {'data', 'refs'})
    data = clean.get('data') or {}
    refs = clean.get('refs') or {}
    if not isinstance(data, dict) or not isinstance(refs, dict):
        raise ActionError('data and refs must be objects.', code='invalid_action_config')
    _assert_no_sensitive_keys(data)
    _assert_no_sensitive_keys(refs)

    merged = dict(context.runtime.get('result_patch', {}).get('final_result') or {})
    for key, value in data.items():
        if is_sensitive_key(str(key)):
            raise ActionError('Sensitive keys cannot be stored in workflow results.', code='invalid_action_config')
        merged[str(key)] = value
    for key, reference in refs.items():
        if is_sensitive_key(str(key)):
            raise ActionError('Sensitive keys cannot be stored in workflow results.', code='invalid_action_config')
        merged[str(key)] = _resolve_result_reference(reference, context)

    encoded_size = len(repr(merged).encode('utf-8'))
    if encoded_size > DEFAULT_MAX_RESULT_BYTES:
        raise ActionError('Structured result is too large.', code='invalid_action_config')

    artifacts = context.runtime.get('artifacts') or []
    if artifacts:
        merged.setdefault('artifacts', list(artifacts))
    context.runtime['result_patch'] = {
        'final_result': merged,
        'summary': {
            'fields_saved': len(merged),
            'artifacts': len(artifacts),
            'status': 'collected',
        },
    }
    return {
        'saved_keys': sorted(str(key) for key in merged),
        'size_bytes': encoded_size,
        'reference': 'result.final_result',
    }


def safe_action_config_for_log(action_type: str, config: Any) -> Any:
    """Return only non-sensitive metadata for step start logs."""
    if action_type not in BROWSER_ACTION_TYPES or not isinstance(config, dict):
        return config
    allowed: dict[str, set[str]] = {
        'navigate': {'wait_until', 'timeout'},
        'wait': {'state', 'timeout'},
        'click': {'timeout'},
        'fill': {'selector', 'timeout', 'name', 'label'},
        'extract': {'timeout'},
        'screenshot': {'full_page'},
        'save_result': set(),
    }
    safe = {key: config[key] for key in allowed.get(action_type, set()) if key in config}
    if action_type == 'extract' and isinstance(config.get('fields'), list):
        safe['fields'] = [
            {
                key: item[key]
                for key in ('name', 'type', 'required', 'multiple')
                if isinstance(item, dict) and key in item
            }
            for item in config['fields']
            if isinstance(item, dict)
        ]
    return safe


REGISTRY: dict[str, ActionHandler] = {
    'email': ActionHandler(type='email', execute=execute_email_action),
    'http_request': ActionHandler(type='http_request', execute=execute_http_action),
    'navigate': ActionHandler(type='navigate', execute=execute_navigate_action),
    'wait': ActionHandler(type='wait', execute=execute_wait_action),
    'click': ActionHandler(type='click', execute=execute_click_action),
    'fill': ActionHandler(type='fill', execute=execute_fill_action),
    'extract': ActionHandler(type='extract', execute=execute_extract_action),
    'screenshot': ActionHandler(type='screenshot', execute=execute_screenshot_action),
    'save_result': ActionHandler(type='save_result', execute=execute_save_result_action),
}


def get_action(action_type: str) -> ActionHandler:
    if not isinstance(action_type, str) or action_type not in REGISTRY:
        raise ExecutionConfigurationError('Workflow references an action type that is not approved.')
    return REGISTRY[action_type]


def approved_action_types() -> list[str]:
    return sorted(REGISTRY)
