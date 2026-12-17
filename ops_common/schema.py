"""A small, strict JSON-schema subset.

We deliberately do not add a third-party dependency for this phase.  The
validator supports only the keywords the operations platform uses, rejects
unknown structure by default, and never includes input values in error
messages (so a validation error cannot leak a secret into logs).

Supported keywords:
    type, enum, const, required, properties, additionalProperties,
    minProperties, maxProperties, items, minItems, maxItems, uniqueItems,
    minLength, maxLength, pattern, minimum, maximum

``additionalProperties`` defaults to ``False`` whenever ``properties`` is
declared.  This is stricter than JSON Schema on purpose: an adapter must opt
in to returning extra fields.
"""
from __future__ import annotations

import re
from typing import Any

from .exceptions import SchemaValidationError

_TYPES = {'object', 'array', 'string', 'integer', 'number', 'boolean', 'null'}


def _type_matches(value: Any, expected: str) -> bool:
    if expected == 'object':
        return isinstance(value, dict)
    if expected == 'array':
        return isinstance(value, list)
    if expected == 'string':
        return isinstance(value, str)
    if expected == 'integer':
        return isinstance(value, int) and not isinstance(value, bool)
    if expected == 'number':
        return isinstance(value, (int, float)) and not isinstance(value, bool)
    if expected == 'boolean':
        return isinstance(value, bool)
    if expected == 'null':
        return value is None
    return False


def _add(errors: list[str], path: str, rule: str) -> None:
    # Do not include the offending value: it may be a secret.
    errors.append(f'{path}: {rule}')


def _validate(value: Any, schema: dict[str, Any], path: str, errors: list[str]) -> None:
    if not isinstance(schema, dict):
        _add(errors, path, 'invalid schema')
        return

    if 'const' in schema and value != schema['const']:
        _add(errors, path, 'must equal const')

    if 'enum' in schema and value not in schema['enum']:
        _add(errors, path, 'not in allowed values')

    expected = schema.get('type')
    if expected is not None:
        expected_types = expected if isinstance(expected, list) else [expected]
        if any(item not in _TYPES for item in expected_types):
            _add(errors, path, 'invalid schema type')
            return
        if not any(_type_matches(value, item) for item in expected_types):
            _add(errors, path, f'expected type {expected}')
            return

    if isinstance(value, dict):
        _validate_object(value, schema, path, errors)
    elif isinstance(value, list):
        _validate_array(value, schema, path, errors)
    elif isinstance(value, str):
        _validate_string(value, schema, path, errors)
    elif isinstance(value, (int, float)) and not isinstance(value, bool):
        _validate_number(value, schema, path, errors)


def _validate_object(value: dict[str, Any], schema: dict[str, Any], path: str, errors: list[str]) -> None:
    properties = schema.get('properties') or {}
    required = schema.get('required') or []
    for key in required:
        if key not in value:
            _add(errors, path, f'missing required property {key!r}')

    min_properties = schema.get('minProperties')
    max_properties = schema.get('maxProperties')
    if min_properties is not None and len(value) < int(min_properties):
        _add(errors, path, f'expected at least {min_properties} properties')
    if max_properties is not None and len(value) > int(max_properties):
        _add(errors, path, f'expected at most {max_properties} properties')

    if not properties:
        additional = schema.get('additionalProperties', True)
    else:
        additional = schema.get('additionalProperties', False)

    for key, item in value.items():
        if key in properties:
            _validate(item, properties[key], f'{path}.{key}', errors)
        elif additional is False:
            _add(errors, path, f'unexpected property {key!r}')
        elif isinstance(additional, dict):
            _validate(item, additional, f'{path}.{key}', errors)


def _validate_array(value: list[Any], schema: dict[str, Any], path: str, errors: list[str]) -> None:
    min_items = schema.get('minItems')
    max_items = schema.get('maxItems')
    if min_items is not None and len(value) < int(min_items):
        _add(errors, path, f'expected at least {min_items} items')
    if max_items is not None and len(value) > int(max_items):
        _add(errors, path, f'expected at most {max_items} items')

    if schema.get('uniqueItems') is True:
        seen: list[Any] = []
        for item in value:
            if item in seen:
                _add(errors, path, 'items must be unique')
                break
            seen.append(item)

    items = schema.get('items')
    if isinstance(items, dict):
        for index, item in enumerate(value):
            _validate(item, items, f'{path}[{index}]', errors)


def _validate_string(value: str, schema: dict[str, Any], path: str, errors: list[str]) -> None:
    min_length = schema.get('minLength')
    max_length = schema.get('maxLength')
    if min_length is not None and len(value) < int(min_length):
        _add(errors, path, f'expected at least {min_length} characters')
    if max_length is not None and len(value) > int(max_length):
        _add(errors, path, f'expected at most {max_length} characters')
    pattern = schema.get('pattern')
    if pattern is not None:
        try:
            if re.search(pattern, value) is None:
                _add(errors, path, 'does not match required pattern')
        except re.error:
            _add(errors, path, 'invalid schema pattern')


def _validate_number(value: int | float, schema: dict[str, Any], path: str, errors: list[str]) -> None:
    minimum = schema.get('minimum')
    maximum = schema.get('maximum')
    if minimum is not None and value < minimum:
        _add(errors, path, f'expected >= {minimum}')
    if maximum is not None and value > maximum:
        _add(errors, path, f'expected <= {maximum}')


def validate(value: Any, schema: dict[str, Any], *, path: str = '$') -> Any:
    """Validate ``value`` against ``schema`` and return it unchanged.

    Raises :class:`SchemaValidationError` with value-free messages.
    """
    errors: list[str] = []
    _validate(value, schema, path, errors)
    if errors:
        raise SchemaValidationError(errors)
    return value
