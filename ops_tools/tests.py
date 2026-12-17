from django.test import TestCase

from ops_common.exceptions import (
    ToolAccessDenied,
    ToolExecutionError,
    ToolNotFound,
    ToolRegistrationError,
    ToolValidationError,
)
from ops_tools.builtin import builtin_specs
from ops_tools.contracts import ToolContext, ToolPrincipal, ToolSpec
from ops_tools.registry import ToolRegistry, build_default_registry

from crm.models import Customer


def principal(*scopes, active=True):
    return ToolPrincipal(principal_id=1, name='test-ai', scopes=frozenset(scopes), is_active=active)


def context(*scopes, tenant_id=None, active=True):
    return ToolContext(principal=principal(*scopes, active=active), tenant_id=tenant_id, correlation_id='test-corr')


class RegistryRulesTests(TestCase):
    def test_all_builtin_tools_are_read_only(self):
        for spec in builtin_specs():
            self.assertEqual(spec.access, 'read_only')
            self.assertTrue(spec.scopes, 'every tool must declare at least one scope')

    def test_write_tool_cannot_be_constructed_or_registered(self):
        with self.assertRaises(ToolRegistrationError):
            ToolSpec(
                name='crm.delete_customer',
                description='nope',
                version='1',
                scopes=('crm.write',),
                input_schema={'type': 'object'},
                output_schema={'type': 'object'},
                handler=lambda ctx, payload: {},
                access='write',
            )

    def test_duplicate_registration_is_rejected(self):
        registry = ToolRegistry()
        spec = builtin_specs()[0]
        registry.register(spec)
        with self.assertRaises(ToolRegistrationError):
            registry.register(spec)

    def test_unknown_tool_is_denied(self):
        with self.assertRaises(ToolNotFound):
            build_default_registry().invoke('crm.unknown', {}, context('crm.read', tenant_id=1))

    def test_scope_is_required(self):
        registry = build_default_registry()
        with self.assertRaises(ToolAccessDenied):
            registry.invoke('crm.customer_summary', {}, context('automation.read', tenant_id=1))

    def test_inactive_principal_is_denied(self):
        registry = build_default_registry()
        with self.assertRaises(ToolAccessDenied):
            registry.invoke(
                'crm.customer_summary', {}, context('crm.read', tenant_id=1, active=False)
            )

    def test_tenant_is_required(self):
        registry = build_default_registry()
        with self.assertRaises(ToolAccessDenied):
            registry.invoke('crm.customer_summary', {}, context('crm.read'))

    def test_input_validation_rejects_unknown_fields(self):
        registry = build_default_registry()
        client = Customer.objects.create(name='A', email='a@example.com')
        with self.assertRaises(ToolValidationError):
            registry.invoke(
                'crm.customer_summary', {'tenant_id': 2}, context('crm.read', tenant_id=client.pk)
            )

    def test_output_validation_rejects_invalid_handler_result(self):
        registry = ToolRegistry()
        registry.register(
            ToolSpec(
                name='test.bad_output',
                description='returns bad output',
                version='1',
                scopes=(),
                input_schema={'type': 'object', 'properties': {}, 'additionalProperties': False},
                output_schema={
                    'type': 'object',
                    'properties': {'ok': {'type': 'boolean'}},
                    'required': ['ok'],
                    'additionalProperties': False,
                },
                handler=lambda ctx, payload: {'nope': True},
            )
        )
        with self.assertRaises(ToolValidationError):
            registry.invoke('test.bad_output', {}, context())

    def test_output_is_redacted_before_return(self):
        registry = ToolRegistry()
        registry.register(
            ToolSpec(
                name='test.secret_output',
                description='returns a secret',
                version='1',
                scopes=(),
                input_schema={'type': 'object', 'properties': {}, 'additionalProperties': False},
                output_schema={
                    'type': 'object',
                    'properties': {'api_key': {'type': 'string'}},
                    'required': ['api_key'],
                    'additionalProperties': False,
                },
                handler=lambda ctx, payload: {'api_key': 'sk_live_should_not_escape'},
            )
        )
        result = registry.invoke('test.secret_output', {}, context())
        self.assertNotIn('sk_live_should_not_escape', result['api_key'])

    def test_output_is_size_capped(self):
        registry = ToolRegistry()
        registry.register(
            ToolSpec(
                name='test.big_output',
                description='returns too much',
                version='1',
                scopes=(),
                input_schema={'type': 'object', 'properties': {}, 'additionalProperties': False},
                output_schema={'type': 'object'},
                handler=lambda ctx, payload: {'blob': 'x' * 2000},
                max_output_bytes=200,
            )
        )
        with self.assertRaises(ToolExecutionError):
            registry.invoke('test.big_output', {}, context())


class TenantIsolationTests(TestCase):
    def test_customer_summary_reads_only_context_tenant(self):
        a = Customer.objects.create(name='Tenant A', email='a@example.com')
        b = Customer.objects.create(name='Tenant B', email='b@example.com')
        registry = build_default_registry()

        result = registry.invoke('crm.customer_summary', {}, context('crm.read', tenant_id=a.pk))
        self.assertEqual(result['tenant_id'], a.pk)
        self.assertEqual(result['name'], 'Tenant A')

        result = registry.invoke('crm.customer_summary', {}, context('crm.read', tenant_id=b.pk))
        self.assertEqual(result['tenant_id'], b.pk)
        self.assertNotEqual(result['name'], 'Tenant A')

    def test_missing_tenant_record_does_not_leak_existence(self):
        registry = build_default_registry()
        with self.assertRaises(ToolAccessDenied):
            registry.invoke('crm.customer_summary', {}, context('crm.read', tenant_id=999999))
