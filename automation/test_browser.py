from __future__ import annotations

import base64
import importlib.util
import shutil
import socket
import tempfile
import time
from pathlib import Path
from unittest.mock import Mock, patch
from unittest import skipUnless

from cryptography.fernet import Fernet
from django.test import TestCase, override_settings
from django.utils import timezone

from .execution.actions import ActionContext, execute_save_result_action
from .execution.browser import (
    BrowserSession,
    PlaywrightTimeoutError,
    cleanup_action_runtime,
)
from .execution.engine import enqueue_workflow_execution, run_execution
from .execution.errors import ActionError, ExecutionRejected, ExecutionTimeout
from .models import (
    AutomationArtifact,
    AutomationExecution,
    BrowserDomainAllowlist,
    IntegrationConnection,
)
from .security.ssrf import OutboundRequestBlocked, validate_browser_url
from .testing import make_customer, make_user, make_workflow

TEST_FERNET_KEY = Fernet.generate_key().decode()
FIXTURE_HOST = 'rpa-fixture.onwebapp.test'
FIXTURE_URL = f'https://{FIXTURE_HOST}/demo'
PNG_BYTES = base64.b64decode(
    'iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAADUlEQVR42mNk'
    '+M9QDwADhgGAWjR9awAAAABJRU5ErkJggg=='
)
FIXTURE_HTML = """
<html><body>
  <h1 id="page-title">Website Data Collection Bot</h1>
  <ul id="records"><li class="data-row">Alpha</li><li class="data-row">Beta</li></ul>
  <input id="username" type="text"><input id="password" type="password">
</body></html>
"""


def _address(ip: str, port: int = 443):
    family = socket.AF_INET6 if ':' in ip else socket.AF_INET
    return (family, socket.SOCK_STREAM, 6, '', (ip, port))


def _public_dns(host, port, *args, **kwargs):
    return [_address('93.184.216.34', port)]


def _real_browser_available() -> bool:
    if importlib.util.find_spec('playwright') is None:
        return False
    try:
        from playwright.sync_api import sync_playwright

        with sync_playwright() as playwright:
            return Path(playwright.chromium.executable_path).exists()
    except Exception:
        return False


class BrowserPolicyTests(TestCase):
    def test_exact_and_subdomain_allowlist_matching(self):
        allowed = [('example.test', True), ('other.test', False)]
        with patch('automation.security.ssrf.socket.getaddrinfo', side_effect=_public_dns):
            self.assertEqual(
                validate_browser_url('https://portal.example.test/page', allowed),
                'https://portal.example.test/page',
            )
            with self.assertRaises(OutboundRequestBlocked):
                validate_browser_url('https://example.test.evil.test/', allowed)
            with self.assertRaises(OutboundRequestBlocked):
                validate_browser_url('https://unauthorized.test/', allowed)

    def test_private_ip_localhost_and_metadata_are_rejected(self):
        allowed = [
            ('portal.test', False),
            ('localhost', False),
            ('metadata.google.internal', False),
        ]
        with patch('automation.security.ssrf.socket.getaddrinfo', return_value=[_address('10.0.0.5')]):
            with self.assertRaises(OutboundRequestBlocked):
                validate_browser_url('https://portal.test/', allowed)
        with patch('automation.security.ssrf.socket.getaddrinfo', side_effect=_public_dns):
            with self.assertRaises(OutboundRequestBlocked):
                validate_browser_url('http://localhost:8000/', allowed)
            with self.assertRaises(OutboundRequestBlocked):
                validate_browser_url('http://metadata.google.internal/latest/meta-data', allowed)
            with self.assertRaises(OutboundRequestBlocked):
                validate_browser_url('file:///etc/passwd', allowed)

    def test_allowlist_rejects_ip_literals(self):
        with self.assertRaises(OutboundRequestBlocked):
            validate_browser_url('https://example.test/', [('127.0.0.1', False)])


@override_settings(
    AUTOMATION_EXECUTION_MODE='celery',
    AUTOMATION_BROWSER_WORKER=True,
    AUTOMATION_CREDENTIAL_ENCRYPTION_KEY=TEST_FERNET_KEY,
    AUTOMATION_RETRY_BACKOFF_SECONDS=0,
    AUTOMATION_ALLOW_PRIVATE_OUTBOUND=False,
)
class BrowserExecutionTests(TestCase):
    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls._artifact_dir = tempfile.TemporaryDirectory()
        cls.artifact_root = cls._artifact_dir.name

    @classmethod
    def tearDownClass(cls):
        cls._artifact_dir.cleanup()
        super().tearDownClass()

    def setUp(self):
        override = override_settings(AUTOMATION_ARTIFACT_ROOT=self.artifact_root)
        override.enable()
        self.addCleanup(override.disable)

        self.staff = make_user('browser-staff')
        self.staff.is_staff = True
        self.staff.save(update_fields=['is_staff'])
        self.owner = make_user('browser-owner')
        self.customer = make_customer(self.owner, name='Browser Client')
        self.workflow = make_workflow(self.customer, user=self.staff)
        self.workflow.managed_internally = True
        self.workflow.save(update_fields=['managed_internally'])

    def _allow(self, hostname: str = 'allowed.example.test', *, include_subdomains: bool = False):
        return BrowserDomainAllowlist.objects.create(
            customer=self.customer,
            hostname=hostname,
            include_subdomains=include_subdomains,
            is_active=True,
            created_by=self.staff,
        )

    def _set_config(self, config: dict):
        version = self.workflow.versions.get(version_number=1)
        version.config = config
        version.save(update_fields=['config'])
        return version

    def _execute(self, config: dict, *, key: str = 'browser-exec'):
        self._set_config(config)
        execution, _ = enqueue_workflow_execution(
            self.workflow,
            context=AutomationExecution.CONTEXT_INTERNAL,
            client=self.customer,
            requested_by=self.staff,
            operator=self.staff,
            execution_key=key,
            dispatch=False,
        )
        return execution, run_execution(execution.pk)

    def _session(self, context: ActionContext, *, page=None) -> BrowserSession:
        allowed = BrowserDomainAllowlist.policy_for_customer(context.customer)
        session = BrowserSession(context, allowed)
        session._closed = False
        session._page = page or Mock()
        return session

    def _patch_session(self, session):
        def getter(context):
            context.runtime['browser_session'] = session
            return session

        return patch('automation.execution.actions.get_browser_session', side_effect=getter)

    # -- navigation and URL policy ----------------------------------------

    @patch('automation.security.ssrf.socket.getaddrinfo', side_effect=_public_dns)
    def test_successful_navigation(self, _dns_mock):
        self._allow('allowed.example.test')
        page = Mock()
        page.goto.return_value = Mock(status=200)
        page.url = 'https://allowed.example.test/page'
        page.title.return_value = 'Allowed Page'
        session = self._session(ActionContext(Mock(pk=1), self.workflow, self.customer), page=page)
        session.goto = Mock(return_value={
            'url': 'https://allowed.example.test/page',
            'http_status': 200,
            'title': 'Allowed Page',
        })

        with self._patch_session(session):
            execution, result = self._execute({
                'steps': [{'type': 'navigate', 'config': {'url': 'https://allowed.example.test/page'}}],
            })

        self.assertEqual(result['status'], 'succeeded')
        session.goto.assert_called_once()
        execution.refresh_from_db()
        self.assertEqual(execution.status, 'succeeded')
        self.assertEqual(execution.result['steps'][0]['detail']['http_status'], 200)

    @patch('automation.security.ssrf.socket.getaddrinfo', side_effect=_public_dns)
    def test_unauthorized_domain_is_rejected_before_navigation(self, _dns_mock):
        self._allow('allowed.example.test')
        page = Mock()
        page.goto.return_value = Mock(status=200)
        page.url = 'https://evil.example.test/'
        session = self._session(ActionContext(Mock(pk=1), self.workflow, self.customer), page=page)

        with self._patch_session(session):
            execution, result = self._execute({
                'steps': [{'type': 'navigate', 'config': {'url': 'https://evil.example.test/'}}],
            })

        self.assertEqual(result['status'], 'failed')
        self.assertEqual(result['failure_code'], 'browser_url_blocked')
        page.goto.assert_not_called()
        execution.refresh_from_db()
        self.assertNotIn('evil.example.test', str(list(execution.logs.values_list('message', flat=True))))

    @patch('automation.security.ssrf.socket.getaddrinfo', side_effect=_public_dns)
    def test_redirect_to_unauthorized_domain_is_rejected(self, _dns_mock):
        self._allow('allowed.example.test')
        page = Mock()
        page.goto.return_value = Mock(status=200)
        page.url = 'https://evil.example.test/landing'
        session = self._session(ActionContext(Mock(pk=1), self.workflow, self.customer), page=page)

        with self._patch_session(session):
            execution, result = self._execute({
                'steps': [{'type': 'navigate', 'config': {'url': 'https://allowed.example.test/start'}}],
            })

        self.assertEqual(result['failure_code'], 'browser_url_blocked')
        execution.refresh_from_db()
        self.assertEqual(execution.status, 'failed')

    def test_private_destination_is_rejected_by_browser_policy(self):
        self._allow('portal.test')
        page = Mock()
        session = self._session(ActionContext(Mock(pk=1), self.workflow, self.customer), page=page)

        with patch('automation.security.ssrf.socket.getaddrinfo', return_value=[_address('127.0.0.1')]):
            with self._patch_session(session):
                execution, result = self._execute({
                    'steps': [{'type': 'navigate', 'config': {'url': 'https://portal.test/'}}],
                })
        self.assertEqual(result['failure_code'], 'browser_url_blocked')
        page.goto.assert_not_called()
        execution.refresh_from_db()
        self.assertEqual(execution.status, 'failed')

    def test_customer_workflow_cannot_use_browser_actions(self):
        self._set_config({
            'steps': [{'type': 'navigate', 'config': {'url': 'https://allowed.example.test/'}}],
        })
        self.workflow.managed_internally = False
        self.workflow.save(update_fields=['managed_internally'])
        with self.assertRaises(ExecutionRejected) as caught:
            enqueue_workflow_execution(
                self.workflow,
                context=AutomationExecution.CONTEXT_CUSTOMER,
                requested_by=self.owner,
                execution_key='browser-customer-reject',
                dispatch=False,
            )
        self.assertEqual(caught.exception.code, 'browser_internal_only')

    @override_settings(AUTOMATION_EXECUTION_MODE='inline', AUTOMATION_ALLOW_INLINE_BROWSER=False)
    def test_inline_browser_execution_is_rejected(self):
        self._set_config({
            'steps': [{'type': 'navigate', 'config': {'url': 'https://allowed.example.test/'}}],
        })
        with self.assertRaises(ExecutionRejected) as caught:
            enqueue_workflow_execution(
                self.workflow,
                context=AutomationExecution.CONTEXT_INTERNAL,
                requested_by=self.staff,
                execution_key='browser-inline-reject',
                dispatch=False,
            )
        self.assertEqual(caught.exception.code, 'browser_worker_required')

    @patch('automation.tasks.execute_workflow_task.apply_async')
    def test_browser_workflow_is_routed_to_browser_queue(self, apply_async):
        self._set_config({
            'steps': [{'type': 'navigate', 'config': {'url': 'https://allowed.example.test/'}}],
        })
        enqueue_workflow_execution(
            self.workflow,
            context=AutomationExecution.CONTEXT_INTERNAL,
            requested_by=self.staff,
            execution_key='browser-queue-check',
            dispatch=True,
        )
        apply_async.assert_called_once()
        self.assertEqual(apply_async.call_args.kwargs['queue'], 'browser')

    # -- selectors, extraction and result ---------------------------------

    def test_missing_selector_returns_stable_error(self):
        self._allow()
        page = Mock()
        page.locator.return_value.first.wait_for.side_effect = PlaywrightTimeoutError('timeout')
        session = self._session(ActionContext(Mock(pk=1), self.workflow, self.customer), page=page)

        with self._patch_session(session):
            execution, result = self._execute({
                'steps': [{'type': 'wait', 'config': {'selector': '#missing', 'timeout': 0.2}}],
            })

        self.assertEqual(result['failure_code'], 'browser_selector_not_found')
        execution.refresh_from_db()
        self.assertEqual(execution.status, 'failed')

    def test_fill_uses_client_connection_and_never_logs_value(self):
        self._allow()
        connection = IntegrationConnection.objects.create(
            customer=self.customer,
            name='Client portal',
            provider='custom',
            status='active',
        )
        connection.set_credentials({'username': 'client-user-123'})
        connection.save()

        page = Mock()
        session = self._session(ActionContext(Mock(pk=1), self.workflow, self.customer), page=page)
        with self._patch_session(session):
            execution, result = self._execute({
                'steps': [{
                    'type': 'fill',
                    'config': {
                        'selector': '#username',
                        'connection_id': connection.pk,
                        'credential_key': 'username',
                    },
                }],
            })

        self.assertEqual(result['status'], 'succeeded')
        page.locator.return_value.first.fill.assert_called_once_with('client-user-123', timeout=10000)
        self.assertIn('#username', session.sensitive_selectors)
        execution.refresh_from_db()
        logged = str(list(execution.logs.values_list('message', 'payload')))
        self.assertNotIn('client-user-123', logged)
        self.assertNotIn('client-user-123', str(execution.result))

    def test_fill_rejects_another_clients_connection(self):
        self._allow()
        other_owner = make_user('other-browser-owner')
        other_customer = make_customer(other_owner, name='Other Client')
        connection = IntegrationConnection.objects.create(
            customer=other_customer,
            name='Other portal',
            provider='custom',
            status='active',
        )
        connection.set_credentials({'username': 'other-client-secret'})
        connection.save()

        execution, result = self._execute({
            'steps': [{
                'type': 'fill',
                'config': {
                    'selector': '#username',
                    'connection_id': connection.pk,
                    'credential_key': 'username',
                },
            }],
        })

        self.assertEqual(result['failure_code'], 'connection_not_found')
        execution.refresh_from_db()
        self.assertNotIn('other-client-secret', str(list(execution.logs.values_list('message', 'payload'))))

    def test_structured_extraction_and_save_result(self):
        self._allow()
        session = self._session(ActionContext(Mock(pk=1), self.workflow, self.customer))
        session.extract = Mock(return_value=[
            {'name': 'title', 'selector': 'h1', 'type': 'text', 'found': True, 'value': 'Demo'},
            {
                'name': 'records',
                'selector': '.row',
                'type': 'text',
                'found': True,
                'value': ['Alpha', 'Beta'],
            },
        ])
        with self._patch_session(session):
            execution, result = self._execute({
                'steps': [
                    {
                        'type': 'extract',
                        'config': {'fields': [
                            {'name': 'title', 'selector': 'h1', 'type': 'text', 'required': True},
                            {'name': 'records', 'selector': '.row', 'type': 'text', 'multiple': True},
                        ]},
                    },
                    {
                        'type': 'save_result',
                        'config': {
                            'data': {'source': 'authorized-page'},
                            'refs': {'page_title': 'extract.title', 'rows': 'extract.records'},
                        },
                    },
                ],
            })

        self.assertEqual(result['status'], 'succeeded')
        execution.refresh_from_db()
        final_result = execution.result['final_result']
        self.assertEqual(final_result['page_title'], 'Demo')
        self.assertEqual(final_result['rows'], ['Alpha', 'Beta'])
        self.assertEqual(execution.result['summary']['status'], 'collected')

    def test_required_extraction_failure_propagates(self):
        self._allow()
        session = self._session(ActionContext(Mock(pk=1), self.workflow, self.customer))
        session.extract = Mock(return_value=[
            {'name': 'title', 'selector': 'h1', 'found': False, 'value': None, 'error': 'selector_not_found'},
        ])
        with self._patch_session(session):
            execution, result = self._execute({
                'steps': [{
                    'type': 'extract',
                    'config': {'fields': [
                        {'name': 'title', 'selector': 'h1', 'type': 'text', 'required': True},
                    ]},
                }],
            })

        self.assertEqual(result['failure_code'], 'browser_required_field_missing')
        execution.refresh_from_db()
        self.assertEqual(execution.status, 'failed')
        self.assertNotIn('final_result', execution.result)

    def test_screenshot_is_stored_privately_with_opaque_reference(self):
        self._allow()
        session = self._session(ActionContext(Mock(pk=1), self.workflow, self.customer))
        session.screenshot = Mock(return_value=PNG_BYTES)

        with self._patch_session(session):
            execution, result = self._execute({
                'steps': [{
                    'type': 'screenshot',
                    'config': {'full_page': True, 'name': 'evidence'},
                }],
            })

        self.assertEqual(result['status'], 'succeeded')
        artifact = AutomationArtifact.objects.get()
        self.assertEqual(artifact.execution_id, execution.pk)
        self.assertEqual(artifact.customer_id, self.customer.pk)
        self.assertTrue((Path(self.artifact_root) / artifact.storage_key).exists())
        execution.refresh_from_db()
        detail = execution.result['steps'][0]['detail']
        self.assertEqual(detail['artifact'], f'artifact:{artifact.pk}')
        self.assertNotIn(artifact.storage_key, str(execution.result))
        self.assertNotIn(self.artifact_root, str(execution.result))

    def test_execution_timeout_closes_browser_runtime(self):
        self._allow()
        session = Mock()
        session.close = Mock()
        # The navigation handler obtains the session, then the deadline fires
        # inside the step; the engine must still close browser resources.
        session.goto.side_effect = ExecutionTimeout('Execution exceeded its time limit.')
        with self._patch_session(session):
            execution, result = self._execute({
                'steps': [{'type': 'navigate', 'config': {'url': 'https://allowed.example.test/'}}],
            })
        self.assertEqual(result['status'], 'timed_out')
        session.close.assert_called_once()

    def test_browser_cleanup_after_action_failure(self):
        self._allow()
        session = Mock()
        session.close = Mock()
        session.goto.return_value = {
            'url': 'https://allowed.example.test/',
            'http_status': 200,
            'title': 'Allowed',
        }
        session.wait_for.side_effect = ActionError(
            'simulated browser crash', code='browser_action_failed'
        )
        with self._patch_session(session):
            execution, result = self._execute({
                'steps': [
                    {
                        'type': 'navigate',
                        'config': {'url': 'https://allowed.example.test/'},
                    },
                    {'type': 'wait', 'config': {'selector': '#ready'}},
                ],
            })
        self.assertEqual(result['status'], 'failed')
        session.close.assert_called_once()

    def test_mutable_workflow_config_is_ignored(self):
        self.workflow.config = {
            'steps': [{'type': 'navigate', 'config': {'url': 'https://evil.example.test/'}}],
        }
        self.workflow.save(update_fields=['config'])
        with patch('automation.execution.actions._send_email') as send_email:
            execution, result = self._execute({
                'steps': [{
                    'type': 'email',
                    'config': {
                        'to': 'approved@example.test',
                        'subject': 'Approved version',
                        'body': 'Only this version runs.',
                    },
                }],
            })
        self.assertEqual(result['status'], 'succeeded')
        self.assertEqual(send_email.call_count, 1)
        execution.refresh_from_db()
        self.assertEqual(execution.workflow_version.version_number, 1)


@skipUnless(_real_browser_available(), 'Playwright Chromium is not installed in this environment')
@override_settings(
    AUTOMATION_EXECUTION_MODE='celery',
    AUTOMATION_BROWSER_WORKER=True,
    AUTOMATION_CREDENTIAL_ENCRYPTION_KEY=TEST_FERNET_KEY,
    AUTOMATION_ALLOW_PRIVATE_OUTBOUND=False,
)
class RealPlaywrightFixtureTests(TestCase):
    """Real Chromium test against an intercepted, controlled local HTML fixture.

    The URL uses a reserved `.test` hostname and is intercepted by Playwright
    before any network request. No production website or credential is used.
    """

    def setUp(self):
        self._artifact_dir = tempfile.TemporaryDirectory()
        self.addCleanup(self._artifact_dir.cleanup)
        override = override_settings(AUTOMATION_ARTIFACT_ROOT=self._artifact_dir.name)
        override.enable()
        self.addCleanup(override.disable)

        self.staff = make_user('playwright-staff')
        self.staff.is_staff = True
        self.staff.save(update_fields=['is_staff'])
        self.owner = make_user('playwright-owner')
        self.customer = make_customer(self.owner)
        self.workflow = make_workflow(self.customer, user=self.staff)
        self.workflow.managed_internally = True
        self.workflow.save(update_fields=['managed_internally'])
        BrowserDomainAllowlist.objects.create(
            customer=self.customer,
            hostname=FIXTURE_HOST,
            is_active=True,
        )
        self.execution = AutomationExecution.objects.create(
            workflow=self.workflow,
            workflow_version=self.workflow.versions.get(version_number=1),
            client=self.customer,
            requested_by=self.staff,
            operator=self.staff,
            execution_context=AutomationExecution.CONTEXT_INTERNAL,
            status='running',
            started_at=timezone.now(),
            execution_key='real-playwright-fixture',
        )

    def test_real_chromium_collects_fixture_and_captures_screenshot(self):
        from .execution.actions import (
            execute_click_action,
            execute_extract_action,
            execute_fill_action,
            execute_navigate_action,
            execute_screenshot_action,
            execute_wait_action,
        )

        context = ActionContext(
            execution=self.execution,
            workflow=self.workflow,
            customer=self.customer,
            deadline=time.monotonic() + 60,
        )
        session = None
        with patch('automation.security.ssrf.socket.getaddrinfo', side_effect=_public_dns):
            try:
                session = __import__(
                    'automation.execution.browser', fromlist=['get_browser_session']
                ).get_browser_session(context)
                context.runtime['browser_session'] = session

                def fixture_route(route):
                    session.validate_url(route.request.url)
                    route.fulfill(
                        status=200,
                        content_type='text/html; charset=utf-8',
                        body=FIXTURE_HTML,
                    )

                session.page.route('**/*', fixture_route)

                navigation = execute_navigate_action(
                    {'url': FIXTURE_URL, 'wait_for': {'selector': 'h1', 'state': 'visible'}},
                    context,
                )
                self.assertEqual(navigation['title'], '')

                wait_detail = execute_wait_action(
                    {'selector': '#records .data-row', 'state': 'visible'},
                    context,
                )
                self.assertTrue(wait_detail['matched'])

                click_detail = execute_click_action({'selector': '#page-title'})
                self.assertTrue(click_detail['clicked'])

                fill_detail = execute_fill_action({
                    'selector': '#username',
                    'value': 'fixture-user',
                })
                self.assertTrue(fill_detail['filled'])
                self.assertNotIn('fixture-user', str(context.runtime['result_patch']))

                extraction = execute_extract_action({
                    'fields': [
                        {'name': 'title', 'selector': '#page-title', 'type': 'text', 'required': True},
                        {
                            'name': 'records',
                            'selector': '#records .data-row',
                            'type': 'text',
                            'multiple': True,
                            'required': True,
                        },
                    ],
                }, context)
                self.assertEqual(extraction['fields'][0]['value'], 'Website Data Collection Bot')
                self.assertEqual(extraction['fields'][1]['value'], ['Alpha', 'Beta'])

                execute_save_result_action(
                    {'data': {'source': 'controlled-fixture'}, 'refs': {'title': 'extract.title'}},
                    context,
                )
                screenshot = execute_screenshot_action({'full_page': True}, context)
                artifact = AutomationArtifact.objects.get(pk=int(screenshot['artifact'].split(':')[1]))
                self.assertTrue((Path(self._artifact_dir.name) / artifact.storage_key).exists())
                self.assertEqual(
                    context.runtime['result_patch']['final_result']['title'],
                    'Website Data Collection Bot',
                )
            finally:
                if session is not None:
                    cleanup_action_runtime(context)
