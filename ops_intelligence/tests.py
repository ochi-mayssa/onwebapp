from django.contrib.auth import get_user_model
from django.test import TestCase, override_settings

from ops_common.exceptions import (
    BudgetExceeded,
    KillSwitchBlocked,
    PrincipalAuthenticationError,
    ProviderNotConfigured,
)
from ops_governance.identity import create_principal
from ops_governance.kill_switch import set_kill_switch
from ops_intelligence.budgets import Budget, estimate_tokens
from ops_intelligence.providers.factory import get_provider
from ops_intelligence.redaction import render_variables
from ops_intelligence.services import analyze_request

User = get_user_model()


@override_settings(OPS_INTELLIGENCE_ENABLED=True)
class IntelligenceServiceTests(TestCase):
    def setUp(self):
        self.manager = User.objects.create_superuser('manager', 'm@example.com', 'secret123')
        set_kill_switch(enabled=True, reason='test window', actor_user=self.manager)
        self.principal, _ = create_principal(
            'ops-ai', is_active=True, scopes=['ops.propose']
        )

    def test_supported_providers_are_explicit(self):
        self.assertEqual(get_provider().name, 'mock')
        self.assertEqual(get_provider('ollama').name, 'ollama')
        for external in ('openai', 'anthropic', 'azure'):
            with self.assertRaises(ProviderNotConfigured):
                get_provider(external)

    def test_mock_output_is_deterministic_and_low_confidence(self):
        first = analyze_request(
            principal=self.principal,
            variables={'tenant_label': 'Tenant', 'request_text': 'Review stalled runs', 'context_text': 'none'},
            correlation_id='c1',
        )
        second = analyze_request(
            principal=self.principal,
            variables={'tenant_label': 'Tenant', 'request_text': 'Review stalled runs', 'context_text': 'none'},
            correlation_id='c2',
        )
        self.assertEqual(first['output'], second['output'])
        self.assertEqual(first['output']['confidence'], 0.0)
        self.assertEqual(first['invocation'].provider, 'mock')
        self.assertEqual(first['invocation'].status, 'success')

    def test_raw_prompt_is_not_persisted(self):
        result = analyze_request(
            principal=self.principal,
            variables={'tenant_label': 'Tenant', 'request_text': 'Hello', 'context_text': 'none'},
        )
        invocation = result['invocation']
        self.assertEqual(len(invocation.prompt_sha256), 64)
        self.assertFalse(hasattr(invocation, 'raw_prompt'))
        self.assertNotIn('Hello', invocation.prompt_sha256)

    def test_inactive_principal_is_rejected(self):
        principal, _ = create_principal('inactive-ai', is_active=False, scopes=['ops.propose'])
        with self.assertRaises(PrincipalAuthenticationError):
            analyze_request(principal=principal, variables={})

    def test_principal_without_propose_scope_is_rejected(self):
        principal, _ = create_principal('reader-ai', is_active=True, scopes=['crm.read'])
        with self.assertRaises(PrincipalAuthenticationError):
            analyze_request(principal=principal, variables={})

    def test_input_budget_is_enforced(self):
        budget = Budget(max_input_tokens=1, max_output_tokens=1024, max_cost=0)
        with self.assertRaises(BudgetExceeded):
            analyze_request(
                principal=self.principal,
                variables={'tenant_label': 'Tenant', 'request_text': 'x' * 100, 'context_text': 'none'},
                budget=budget,
            )

    def test_token_estimate_is_positive(self):
        self.assertGreaterEqual(estimate_tokens('hello world'), 1)

    def test_prompt_variables_are_redacted(self):
        rendered = render_variables({'request_text': 'api_key=sk_live_abcdef123456'})
        self.assertNotIn('sk_live_abcdef123456', rendered['request_text'])


class KillSwitchGateTests(TestCase):
    @override_settings(OPS_INTELLIGENCE_ENABLED=True)
    def test_default_disabled_switch_blocks_intelligence(self):
        principal, _ = create_principal('ops-ai', is_active=True, scopes=['ops.propose'])
        with self.assertRaises(KillSwitchBlocked):
            analyze_request(principal=principal, variables={})

    @override_settings(OPS_INTELLIGENCE_ENABLED=False)
    def test_setting_disabled_blocks_intelligence(self):
        manager = User.objects.create_superuser('manager2', 'm2@example.com', 'secret123')
        set_kill_switch(enabled=True, reason='test window', actor_user=manager)
        principal, _ = create_principal('ops-ai-2', is_active=True, scopes=['ops.propose'])
        with self.assertRaises(KillSwitchBlocked):
            analyze_request(principal=principal, variables={})
