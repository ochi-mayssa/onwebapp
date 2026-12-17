"""Deterministic HTTP tests for the local Ollama provider.

No network calls are made here.  Every HTTP interaction is mocked so the suite
is repeatable on any machine, including CI without Ollama installed.
"""
from __future__ import annotations

import json
from unittest import mock

import requests
from django.contrib.auth import get_user_model
from django.test import TestCase, override_settings

from ops_common.exceptions import ProviderNotConfigured
from ops_common.schema import validate
from ops_governance.audit import verify_chain
from ops_governance.identity import create_principal
from ops_governance.kill_switch import set_kill_switch
from ops_governance.models import AuditEvent
from ops_intelligence.providers.base import ProviderRequest
from ops_intelligence.providers.factory import get_provider
from ops_intelligence.providers.mock import MockProvider
from ops_intelligence.providers.ollama import OllamaProvider, OllamaProviderError
from ops_intelligence.services import analyze_request

User = get_user_model()

SIMPLE_SCHEMA = {
    'type': 'object',
    'properties': {
        'status': {'type': 'string', 'enum': ['ok']},
        'message': {'type': 'string', 'maxLength': 200},
    },
    'required': ['status', 'message'],
    'additionalProperties': False,
}

SIMPLE_OUTPUT = {'status': 'ok', 'message': 'Ollama is working'}


def fake_response(data=None, *, json_error=None):
    response = mock.Mock()
    response.raise_for_status.return_value = None
    if json_error is not None:
        response.json.side_effect = json_error
    else:
        response.json.return_value = data
    return response


def ollama_payload(structured_output: dict, *, model='llama3.2:latest') -> dict:
    return {
        'model': model,
        'message': {'role': 'assistant', 'content': json.dumps(structured_output)},
        'prompt_eval_count': 12,
        'eval_count': 8,
        'done': True,
    }


def simple_request() -> ProviderRequest:
    return ProviderRequest(
        system_prompt='System prompt',
        user_prompt='User prompt',
        output_schema=SIMPLE_SCHEMA,
        max_output_tokens=128,
    )


@override_settings(
    OLLAMA_BASE_URL='http://localhost:11434',
    OLLAMA_MODEL='llama3.2:latest',
    OLLAMA_CONNECT_TIMEOUT_SECONDS=5.0,
    OLLAMA_READ_TIMEOUT_SECONDS=120.0,
)
class OllamaProviderTests(TestCase):
    def test_first_integration_test_schema_constrained_chat(self):
        """Equivalent to a real /api/chat call returning status/message JSON."""
        response = fake_response(ollama_payload(SIMPLE_OUTPUT))
        with mock.patch(
            'ops_intelligence.providers.ollama.requests.post', return_value=response
        ) as post:
            result = OllamaProvider().generate(simple_request())

        self.assertEqual(result.structured_output, SIMPLE_OUTPUT)
        self.assertEqual(result.model_name, 'llama3.2:latest')
        validate(result.structured_output, SIMPLE_SCHEMA)

        args, kwargs = post.call_args
        self.assertTrue(args[0].endswith('/api/chat'))
        self.assertEqual(kwargs['json']['model'], 'llama3.2:latest')
        self.assertEqual(kwargs['json']['messages'][0]['role'], 'system')
        self.assertEqual(kwargs['json']['messages'][1]['role'], 'user')
        self.assertEqual(kwargs['json']['format'], SIMPLE_SCHEMA)
        self.assertFalse(kwargs['json']['stream'])
        self.assertEqual(kwargs['timeout'], (5.0, 120.0))

    def test_factory_registers_ollama_without_dropping_mock(self):
        self.assertEqual(get_provider('mock').name, 'mock')
        self.assertEqual(get_provider('ollama').name, 'ollama')
        with self.assertRaises(ProviderNotConfigured):
            get_provider('openai')

    def test_non_loopback_base_url_is_rejected(self):
        for url in ('http://api.openai.com', 'http://192.168.1.10:11434', 'https://ollama.example.com'):
            with self.assertRaises(ProviderNotConfigured):
                OllamaProvider(base_url=url)

    def test_credentials_in_base_url_are_rejected(self):
        with self.assertRaises(ProviderNotConfigured):
            OllamaProvider(base_url='http://user:pass@localhost:11434')

    def test_explicit_custom_timeouts_are_used(self):
        response = fake_response(ollama_payload(SIMPLE_OUTPUT))
        provider = OllamaProvider(connect_timeout=1.5, read_timeout=30.0)
        with mock.patch('ops_intelligence.providers.ollama.requests.post', return_value=response) as post:
            provider.generate(simple_request())
        self.assertEqual(post.call_args.kwargs['timeout'], (1.5, 30.0))

    def test_timeout_is_handled_with_a_safe_code(self):
        with mock.patch(
            'ops_intelligence.providers.ollama.requests.post',
            side_effect=requests.exceptions.Timeout('secret URL details'),
        ):
            with self.assertRaises(OllamaProviderError) as ctx:
                OllamaProvider().generate(simple_request())
        self.assertEqual(ctx.exception.code, 'ollama_timeout')
        self.assertNotIn('secret URL details', str(ctx.exception))

    def test_connection_error_is_handled(self):
        with mock.patch(
            'ops_intelligence.providers.ollama.requests.post',
            side_effect=requests.exceptions.ConnectionError(),
        ):
            with self.assertRaises(OllamaProviderError) as ctx:
                OllamaProvider().generate(simple_request())
        self.assertEqual(ctx.exception.code, 'ollama_connection_error')

    def test_missing_model_returns_unavailable_code(self):
        http_error = requests.exceptions.HTTPError()
        http_error.response = mock.Mock(status_code=404)
        response = mock.Mock()
        response.raise_for_status.side_effect = http_error
        with mock.patch('ops_intelligence.providers.ollama.requests.post', return_value=response):
            with self.assertRaises(OllamaProviderError) as ctx:
                OllamaProvider().generate(simple_request())
        self.assertEqual(ctx.exception.code, 'ollama_model_unavailable')

    def test_invalid_json_response_is_handled(self):
        response = fake_response(json_error=ValueError('raw response body with secret'))
        with mock.patch('ops_intelligence.providers.ollama.requests.post', return_value=response):
            with self.assertRaises(OllamaProviderError) as ctx:
                OllamaProvider().generate(simple_request())
        self.assertEqual(ctx.exception.code, 'ollama_invalid_json')
        self.assertNotIn('secret', str(ctx.exception))

    def test_malformed_response_without_message_is_handled(self):
        with mock.patch(
            'ops_intelligence.providers.ollama.requests.post',
            return_value=fake_response({'model': 'llama3.2:latest'}),
        ):
            with self.assertRaises(OllamaProviderError) as ctx:
                OllamaProvider().generate(simple_request())
        self.assertEqual(ctx.exception.code, 'ollama_malformed_response')

    def test_invalid_structured_json_string_is_handled(self):
        data = ollama_payload(SIMPLE_OUTPUT)
        data['message']['content'] = '{not-json'
        with mock.patch(
            'ops_intelligence.providers.ollama.requests.post', return_value=fake_response(data)
        ):
            with self.assertRaises(OllamaProviderError) as ctx:
                OllamaProvider().generate(simple_request())
        self.assertEqual(ctx.exception.code, 'ollama_invalid_json')

    def test_non_object_structured_output_is_handled(self):
        data = ollama_payload(SIMPLE_OUTPUT)
        data['message']['content'] = json.dumps(['not', 'an', 'object'])
        with mock.patch(
            'ops_intelligence.providers.ollama.requests.post', return_value=fake_response(data)
        ):
            with self.assertRaises(OllamaProviderError) as ctx:
                OllamaProvider().generate(simple_request())
        self.assertEqual(ctx.exception.code, 'ollama_malformed_response')

    def test_mock_provider_still_works(self):
        result = MockProvider().generate(simple_request())
        self.assertEqual(result.structured_output['risk_class'], 'medium')


@override_settings(
    OPS_INTELLIGENCE_ENABLED=True,
    OPS_LLM_PROVIDER='ollama',
    OLLAMA_BASE_URL='http://localhost:11434',
    OLLAMA_MODEL='llama3.2:latest',
)
class OllamaGovernedServiceTests(TestCase):
    def setUp(self):
        self.manager = User.objects.create_superuser('manager', 'm@example.com', 'secret123')
        set_kill_switch(enabled=True, reason='local ollama test', actor_user=self.manager)
        self.principal, _ = create_principal('ops-ai', is_active=True, scopes=['ops.propose'])

    def _valid_proposal_output(self) -> dict:
        prompt_request = ProviderRequest(
            system_prompt='s', user_prompt='u', output_schema={}, max_output_tokens=128
        )
        return MockProvider().generate(prompt_request).structured_output

    def test_service_call_keeps_redaction_budget_audit_and_no_raw_prompt(self):
        secret = 'sk_live_should_not_reach_ollama'
        response = fake_response(ollama_payload(self._valid_proposal_output()))
        with mock.patch(
            'ops_intelligence.providers.ollama.requests.post', return_value=response
        ) as post:
            result = analyze_request(
                principal=self.principal,
                variables={
                    'tenant_label': 'Tenant',
                    'request_text': f'api_key={secret} review failures',
                    'context_text': 'none',
                },
                correlation_id='ollama-corr',
            )

        posted_payload = json.dumps(post.call_args.kwargs['json'])
        self.assertNotIn(secret, posted_payload)
        self.assertEqual(result['invocation'].provider, 'ollama')
        self.assertEqual(result['invocation'].model_name, 'llama3.2:latest')
        self.assertEqual(result['invocation'].status, 'success')
        self.assertNotIn(secret, result['invocation'].prompt_sha256)
        self.assertTrue(
            AuditEvent.objects.filter(event_type='intelligence.invoked').exists()
        )
        ok, reason = verify_chain()
        self.assertTrue(ok, reason)

    def test_kill_switch_still_blocks_ollama(self):
        from ops_common.exceptions import KillSwitchBlocked
        from ops_governance.kill_switch import set_kill_switch as toggle

        toggle(enabled=False, reason='stop local tests', actor_user=self.manager)
        with mock.patch('ops_intelligence.providers.ollama.requests.post') as post:
            with self.assertRaises(KillSwitchBlocked):
                analyze_request(principal=self.principal, variables={})
        post.assert_not_called()

    def test_provider_failure_is_audited_without_raw_details(self):
        err = requests.exceptions.ConnectionError('http://localhost:11434?token=raw-secret')
        with mock.patch('ops_intelligence.providers.ollama.requests.post', side_effect=err):
            with self.assertRaises(Exception):
                analyze_request(
                    principal=self.principal,
                    variables={'tenant_label': 'Tenant', 'request_text': 'review', 'context_text': 'none'},
                )
        failed = AuditEvent.objects.filter(event_type='intelligence.failed').first()
        self.assertIsNotNone(failed)
        self.assertNotIn('raw-secret', str(failed.payload))
        self.assertEqual(failed.payload['error'], 'ollama_connection_error')
