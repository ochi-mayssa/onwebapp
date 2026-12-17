"""P0-4 regression tests: customer responses never expose raw errors."""
from __future__ import annotations

from django.test import TestCase
from django.urls import reverse

from .models import AutomationExecution, AutomationWorkflow
from .security.redaction import customer_safe_mapping, customer_safe_text
from .testing import make_customer, make_user

RAW_ERROR = (
    'Authorization: Bearer abc123def456\n'
    'Traceback (most recent call last):\n'
    '  File "/srv/onwebapp/automation/secret.py", line 12, in run\n'
    '    api_key = "sk_live_verysecretvalue"\n'
    'http://127.0.0.1:8000/internal/debug?token=abc123\n'
    'https://internal.corp.local/private/report'
)


class CustomerSafeTextTests(TestCase):
    def test_secrets_tracebacks_paths_and_private_urls_are_removed(self):
        result = customer_safe_text(RAW_ERROR)

        for leaked in (
            'abc123def456',
            'sk_live_verysecretvalue',
            'Traceback',
            '/srv/onwebapp',
            '127.0.0.1',
            'internal.corp.local',
            'secret.py',
        ):
            with self.subTest(leaked=leaked):
                self.assertNotIn(leaked, result)

    def test_empty_or_opaque_failure_gets_a_generic_message(self):
        self.assertEqual(customer_safe_text(''), '')
        only_traceback = (
            'Traceback (most recent call last):\n'
            '  File "/srv/app/x.py", line 1, in <module>\n'
            'ValueError: boom'
        )
        self.assertEqual(
            customer_safe_text(only_traceback),
            'The automation step failed. Please contact support with the execution ID.',
        )

    def test_long_text_is_truncated(self):
        result = customer_safe_text('x' * 2000, limit=120)
        self.assertLessEqual(len(result), 120)
        self.assertTrue(result.endswith('…'))

    def test_mapping_redacts_sensitive_keys_and_values(self):
        result = customer_safe_mapping({
            'api_token': 'super-secret',
            'note': 'see /srv/app/secret and http://127.0.0.1/x',
            'items': [{'password': 'hunter2'}],
        })
        self.assertEqual(result['api_token'], '***REDACTED***')
        self.assertNotIn('/srv/app', result['note'])
        self.assertNotIn('127.0.0.1', result['note'])
        self.assertEqual(result['items'][0]['password'], '***REDACTED***')


class CustomerErrorViewTests(TestCase):
    def setUp(self):
        self.owner = make_user('p0-owner', email='owner@example.test')
        self.other = make_user('p0-other', email='other@example.test')
        self.customer = make_customer(self.owner, name='Owner Co', email='owner@example.test')
        self.other_customer = make_customer(self.other, name='Other Co', email='other@example.test')
        self.workflow = AutomationWorkflow.objects.create(
            customer=self.customer,
            title='Invoice cleanup',
            status='active',
            managed_internally=False,
            created_by=self.owner,
        )
        self.other_workflow = AutomationWorkflow.objects.create(
            customer=self.other_customer,
            title='Other tenant workflow',
            status='active',
            managed_internally=False,
            created_by=self.other,
        )
        self.execution = AutomationExecution.objects.create(
            workflow=self.workflow,
            client=self.customer,
            status='failed',
            failure_code='http_transport_error',
            error_message=RAW_ERROR,
            execution_key='p0-error-exec',
        )
        self.execution.logs.create(
            level='error',
            message=RAW_ERROR,
            payload={
                'api_token': 'log-secret-token',
                'detail': 'failed at /srv/app/worker.py',
                'private': 'http://127.0.0.1:9000/status',
            },
        )
        self.other_execution = AutomationExecution.objects.create(
            workflow=self.other_workflow,
            client=self.other_customer,
            status='failed',
            error_message=RAW_ERROR,
            execution_key='p0-other-error-exec',
        )

    def test_detail_page_renders_only_the_customer_safe_error(self):
        self.client.force_login(self.owner)
        response = self.client.get(
            reverse('automation:automation_detail', args=[self.workflow.pk]),
        )
        self.assertEqual(response.status_code, 200)
        body = response.content.decode()
        for leaked in ('abc123def456', 'sk_live_verysecretvalue', '/srv/onwebapp',
                       '127.0.0.1', 'internal.corp.local', 'Traceback'):
            with self.subTest(leaked=leaked):
                self.assertNotIn(leaked, body)

    def test_execution_status_json_is_customer_safe(self):
        self.client.force_login(self.owner)
        response = self.client.get(
            reverse('automation:execution_status', args=[self.execution.pk]),
        )
        self.assertEqual(response.status_code, 200)
        payload = response.json()
        for leaked in ('abc123def456', 'sk_live_verysecretvalue', '/srv/onwebapp',
                       '127.0.0.1', 'internal.corp.local', 'Traceback'):
            with self.subTest(leaked=leaked):
                self.assertNotIn(leaked, str(payload))
        self.assertNotIn('log-secret-token', str(payload))

    def test_cross_tenant_access_is_a_404(self):
        self.client.force_login(self.owner)
        self.assertEqual(
            self.client.get(
                reverse('automation:automation_detail', args=[self.other_workflow.pk]),
            ).status_code,
            404,
        )
        self.assertEqual(
            self.client.get(
                reverse('automation:execution_status', args=[self.other_execution.pk]),
            ).status_code,
            404,
        )
