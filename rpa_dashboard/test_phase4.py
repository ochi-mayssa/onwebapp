"""Phase 4 tests: real internal RPA operations console.

These tests deliberately build real ``AutomationExecution`` rows and keep the
legacy simulated rows in a separate section at the end.
"""
from __future__ import annotations

from unittest.mock import patch

from django.contrib.auth import get_user_model
from django.contrib.auth.models import Group
from django.test import Client, TestCase, override_settings
from django.urls import reverse
from django.utils import timezone

from automation.execution.engine import enqueue_workflow_execution
from automation.models import (
    AutomationArtifact,
    AutomationExecution,
    WorkflowVersion,
)
from automation.services import SIDE_EFFECT_CONFIRMATION
from automation.testing import (
    make_customer,
    make_plan,
    make_subscription,
    make_user,
    make_workflow,
)
from automation.access import GROUP_OPERATORS
from workload.permissions import GROUP_ADMINISTRATORS, GROUP_MANAGERS

from .models import RPAWorkflow, WorkflowRun

User = get_user_model()

EMAIL_CONFIG = {
    'steps': [{
        'type': 'email',
        'config': {
            'to': 'recipient@example.test',
            'subject': 'Phase 4',
            'body': 'Approved version only',
        },
    }],
}
BROWSER_CONFIG = {
    'steps': [{
        'type': 'navigate',
        'config': {'url': 'https://portal.example.test/login'},
    }],
}


@override_settings(
    AUTOMATION_EXECUTION_MODE='inline',
    AUTOMATION_RETRY_BACKOFF_SECONDS=0,
)
class Phase4OperationsTests(TestCase):
    def setUp(self):
        self.staff = make_user('p4-staff')
        self.staff.is_staff = True
        self.staff.save(update_fields=['is_staff'])
        operator_group, _ = Group.objects.get_or_create(name=GROUP_OPERATORS)
        self.staff.groups.add(operator_group)

        self.owner = make_user('p4-owner')
        self.customer = make_customer(self.owner, name='Acme Operations')
        self.other_owner = make_user('p4-other-owner')
        self.other_customer = make_customer(self.other_owner, name='Other Operations')

        plan = make_plan('phase4-plan', limit=100)
        make_subscription(self.customer, plan)
        make_subscription(self.other_customer, plan)

        self.internal_workflow = self._internal_workflow(
            self.customer, 'Nightly internal report',
        )
        self.other_internal_workflow = self._internal_workflow(
            self.other_customer, 'Other internal report',
        )
        self.customer_workflow = make_workflow(self.customer, user=self.staff)
        self.customer_workflow.title = 'Customer facing workflow'
        self.customer_workflow.save(update_fields=['title'])

    def _internal_workflow(self, customer, title, config=None):
        workflow = make_workflow(
            customer,
            config=config or EMAIL_CONFIG,
            user=self.staff,
        )
        workflow.title = title
        workflow.managed_internally = True
        workflow.save(update_fields=['title', 'managed_internally'])
        return workflow

    def _execution(self, workflow, key, *, status='queued', **updates):
        execution, _ = enqueue_workflow_execution(
            workflow,
            context=AutomationExecution.CONTEXT_INTERNAL,
            client=workflow.customer,
            requested_by=self.staff,
            operator=self.staff,
            execution_key=key,
            dispatch=False,
        )
        if status != 'queued':
            values = dict(updates)
            values['status'] = status
            AutomationExecution.objects.filter(pk=execution.pk).update(**values)
            execution.refresh_from_db()
        return execution

    def _customer_execution(self, key):
        execution, _ = enqueue_workflow_execution(
            self.customer_workflow,
            execution_key=key,
            dispatch=False,
        )
        return execution

    # -- KPI calculation ----------------------------------------------------

    def test_dashboard_kpis_use_real_internal_records_only(self):
        for index in range(3):
            self._execution(self.internal_workflow, f'ok-{index}', status='succeeded')
        for index in range(2):
            self._execution(self.internal_workflow, f'bad-{index}', status='failed')
        self._execution(self.internal_workflow, 'queued-1')
        self._execution(self.internal_workflow, 'running-1', status='running')
        self._execution(self.internal_workflow, 'timeout-1', status='timed_out')
        self._customer_execution('customer-exec-1')
        self._customer_execution('customer-exec-2')

        self.client.force_login(self.staff)
        response = self.client.get(reverse('rpa_dashboard:rpa_dashboard'))

        self.assertEqual(response.status_code, 200)
        metrics = response.context['metrics']
        self.assertEqual(response.context['internal_workflow_count'], 2)
        self.assertEqual(metrics['total_executions'], 8)
        self.assertEqual(metrics['successful_executions'], 3)
        self.assertEqual(metrics['failed_executions'], 2)
        self.assertEqual(metrics['running_executions'], 1)
        self.assertEqual(metrics['pending_executions'], 1)
        self.assertEqual(metrics['timed_out_executions'], 1)
        self.assertEqual(metrics['success_rate'], 50.0)

    def test_customer_executions_and_customer_workflows_are_excluded(self):
        self._customer_execution('customer-only')
        external_workflow = make_workflow(self.other_customer, user=self.staff)
        external_workflow.title = 'External customer workflow'
        external_workflow.save(update_fields=['title'])
        self._execution(self.internal_workflow, 'internal-only', status='succeeded')

        self.client.force_login(self.staff)
        dashboard = self.client.get(reverse('rpa_dashboard:rpa_dashboard'))
        self.assertEqual(dashboard.context['metrics']['total_executions'], 1)
        self.assertEqual(dashboard.context['internal_workflow_count'], 2)

        listing = self.client.get(reverse('rpa_dashboard:internal_execution_list'))
        self.assertContains(listing, 'Nightly internal report')
        self.assertNotContains(listing, 'Customer facing workflow')
        self.assertNotContains(listing, 'External customer workflow')

    # -- authorization ------------------------------------------------------

    def test_staff_only_pages_and_actions(self):
        execution = self._execution(self.internal_workflow, 'auth-exec', status='failed')
        urls = [
            reverse('rpa_dashboard:rpa_dashboard'),
            reverse('rpa_dashboard:internal_workflow_list'),
            reverse('rpa_dashboard:internal_workflow_detail', args=[self.internal_workflow.pk]),
            reverse('rpa_dashboard:internal_execution_list'),
            reverse('rpa_dashboard:internal_execution_detail', args=[execution.pk]),
            reverse('rpa_dashboard:internal_execution_start'),
            reverse('rpa_dashboard:export_executions_csv'),
            reverse('rpa_dashboard:legacy_dashboard'),
        ]
        post_urls = [
            reverse('rpa_dashboard:internal_execution_retry', args=[execution.pk]),
        ]

        # Anonymous users are redirected to login.
        for url in urls:
            with self.subTest(url=url):
                self.assertEqual(self.client.get(url).status_code, 302)

        # Authenticated customers get a hard 403, not a marketing redirect.
        self.client.force_login(self.owner)
        for url in urls:
            with self.subTest(url=url):
                self.assertEqual(self.client.get(url).status_code, 403)
        for url in post_urls:
            with self.subTest(url=url):
                self.assertEqual(self.client.post(url).status_code, 403)

        # Django staff / workload roles confer no RPA authority by themselves.
        manager_group, _ = Group.objects.get_or_create(name=GROUP_MANAGERS)
        workspace_manager = make_user('p4-workspace-manager')
        workspace_manager.is_staff = True
        workspace_manager.save(update_fields=['is_staff'])
        workspace_manager.groups.add(manager_group)
        self.client.force_login(workspace_manager)
        for url in urls:
            with self.subTest(url=url):
                self.assertEqual(self.client.get(url).status_code, 403)

        admin_group, _ = Group.objects.get_or_create(name=GROUP_ADMINISTRATORS)
        staff_without_rpa = make_user('p4-admin-group')
        staff_without_rpa.is_staff = True
        staff_without_rpa.save(update_fields=['is_staff'])
        staff_without_rpa.groups.add(admin_group)
        self.client.force_login(staff_without_rpa)
        for url in urls:
            with self.subTest(url=url):
                self.assertEqual(self.client.get(url).status_code, 403)

        # An explicit RPA role grants read access.
        operator_group, _ = Group.objects.get_or_create(name=GROUP_OPERATORS)
        operator = make_user('p4-rpa-operator')
        operator.groups.add(operator_group)
        self.client.force_login(operator)
        for url in urls:
            with self.subTest(url=url):
                self.assertEqual(self.client.get(url).status_code, 200)

    # -- filters and detail visibility --------------------------------------

    def test_workflow_customer_status_and_date_filters(self):
        first = self._execution(self.internal_workflow, 'filter-1', status='succeeded')
        second = self._execution(self.other_internal_workflow, 'filter-2', status='failed')
        self.client.force_login(self.staff)
        list_url = reverse('rpa_dashboard:internal_execution_list')

        first_link = reverse('rpa_dashboard:internal_execution_detail', args=[first.pk])
        second_link = reverse('rpa_dashboard:internal_execution_detail', args=[second.pk])

        response = self.client.get(list_url, {'workflow': self.internal_workflow.pk})
        self.assertContains(response, first_link)
        self.assertNotContains(response, second_link)

        response = self.client.get(list_url, {'customer': self.other_customer.pk})
        self.assertContains(response, second_link)
        self.assertNotContains(response, first_link)

        response = self.client.get(list_url, {'status': 'failed'})
        self.assertContains(response, second_link)
        self.assertNotContains(response, first_link)

        today = timezone.localdate().isoformat()
        response = self.client.get(list_url, {'date_from': today, 'date_to': today})
        self.assertContains(response, first_link)
        self.assertContains(response, second_link)

        response = self.client.get(list_url, {'date_from': 'not-a-date'})
        self.assertTrue(response.context['active_filters']['invalid_dates'])

    def test_execution_detail_is_staff_only_and_hides_customer_context(self):
        internal = self._execution(self.internal_workflow, 'detail-internal')
        customer_execution = self._customer_execution('detail-customer')
        detail_url = reverse('rpa_dashboard:internal_execution_detail', args=[internal.pk])

        self.client.force_login(self.staff)
        self.assertEqual(self.client.get(detail_url).status_code, 200)
        self.assertEqual(
            self.client.get(
                reverse('rpa_dashboard:internal_execution_detail', args=[customer_execution.pk])
            ).status_code,
            404,
        )

        self.client.force_login(self.owner)
        self.assertEqual(self.client.get(detail_url).status_code, 403)

    def test_secret_storage_key_and_stack_trace_are_redacted(self):
        execution = self._execution(
            self.internal_workflow,
            'redact-exec',
            status='failed',
            failure_code='http_transport_error',
            error_message='Authorization: Bearer abc123def456 stack trace at /private/app/secret',
            result={
                'completed_steps': [0],
                'steps': [{'step': 0, 'type': 'email', 'status': 'succeeded'}],
                'storage_key': 'private/tenant/screenshot.png',
                'api_token': 'super-secret-token',
                'traceback': 'Traceback (most recent call last): /srv/app/secrets.py',
            },
        )
        execution.logs.create(
            level='error',
            message='token=super-secret-token \
                     Authorization: Bearer abc123def456',
            payload={'api_key': 'another-secret', 'stack_trace': '/srv/app/secrets.py'},
        )
        execution.logs.create(level='info', message='Safe progress message.')

        self.client.force_login(self.staff)
        response = self.client.get(
            reverse('rpa_dashboard:internal_execution_detail', args=[execution.pk])
        )
        self.assertEqual(response.status_code, 200)
        content = response.content.decode()
        self.assertNotIn('super-secret-token', content)
        self.assertNotIn('another-secret', content)
        self.assertNotIn('abc123def456', content)
        self.assertNotIn('private/tenant/screenshot.png', content)
        self.assertNotIn('/srv/app/secrets.py', content)
        self.assertNotIn('Traceback', content)
        self.assertIn('Safe progress message.', content)
        self.assertIn('Step 1', content)

    def test_artifacts_are_isolated_by_tenant_and_show_only_opaque_refs(self):
        execution = self._execution(self.internal_workflow, 'artifact-exec')
        own = AutomationArtifact.objects.create(
            execution=execution,
            customer=self.customer,
            kind='screenshot',
            display_name='Landing page',
            storage_key='private/acme/shot.png',
            content_type='image/png',
            byte_size=1024,
            sha256='a' * 64,
        )
        foreign = AutomationArtifact.objects.create(
            execution=execution,
            customer=self.other_customer,
            kind='screenshot',
            display_name='Other tenant shot',
            storage_key='private/other/shot.png',
            content_type='image/png',
            byte_size=2048,
            sha256='b' * 64,
        )

        self.client.force_login(self.staff)
        response = self.client.get(
            reverse('rpa_dashboard:internal_execution_detail', args=[execution.pk])
        )
        self.assertEqual(response.status_code, 200)
        content = response.content.decode()
        self.assertIn(own.public_reference, content)
        self.assertNotIn(foreign.public_reference, content)
        self.assertNotIn('private/acme/shot.png', content)
        self.assertNotIn('private/other/shot.png', content)

    # -- execution operations -----------------------------------------------

    @patch('automation.execution.actions._send_email')
    def test_start_internal_execution_creates_real_record(self, _send_email):
        start_url = reverse('rpa_dashboard:internal_execution_start')
        self.client.force_login(self.staff)
        self.assertEqual(self.client.get(start_url).status_code, 200)

        payload = {
            'workflow': self.internal_workflow.pk,
            'client': self.customer.pk,
            'operator': self.staff.pk,
            'payload': '{}',
            'idempotency_key': 'phase4-start-key',
        }
        before = AutomationExecution.objects.count()
        response = self.client.post(start_url, payload)
        self.assertEqual(response.status_code, 302)
        execution = AutomationExecution.objects.get(execution_key='phase4-start-key')
        self.assertEqual(AutomationExecution.objects.count(), before + 1)
        self.assertEqual(execution.execution_context, AutomationExecution.CONTEXT_INTERNAL)
        self.assertEqual(execution.requested_by, self.staff)
        self.assertEqual(execution.operator, self.staff)
        self.assertRedirects(
            response,
            reverse('rpa_dashboard:internal_execution_detail', args=[execution.pk]),
        )

    def test_start_rejects_customer_workflow(self):
        self.client.force_login(self.staff)
        response = self.client.post(reverse('rpa_dashboard:internal_execution_start'), {
            'workflow': self.customer_workflow.pk,
            'client': self.customer.pk,
            'operator': self.staff.pk,
            'payload': '{}',
        })
        self.assertEqual(response.status_code, 200)
        self.assertIn('Only internal RPA workflows', response.content.decode())
        self.assertFalse(AutomationExecution.objects.exists())

    @patch('automation.services.dispatch_execution')
    def test_retry_is_eligible_only_for_transient_non_browser_failures(self, dispatch):
        eligible = self._execution(
            self.internal_workflow,
            'retry-eligible',
            status='failed',
            failure_code='http_transport_error',
            attempt_count=2,
            result={
                'completed_steps': [0],
                'steps': [{'step': 0, 'type': 'email', 'status': 'succeeded'}],
            },
        )
        url = reverse('rpa_dashboard:internal_execution_retry', args=[eligible.pk])
        self.client.force_login(self.staff)
        response = self.client.post(url, {
            'side_effect_confirmation': SIDE_EFFECT_CONFIRMATION,
        })
        self.assertEqual(response.status_code, 302)
        eligible.refresh_from_db()
        self.assertEqual(eligible.status, 'queued')
        self.assertEqual(eligible.attempt_count, 0)
        self.assertEqual(eligible.result['completed_steps'], [0])
        self.assertTrue(eligible.logs.filter(message__icontains='Operator retry').exists())
        dispatch.assert_called_once_with(eligible.pk)

        # A queued execution cannot be retried a second time: no duplicate work.
        count_before = AutomationExecution.objects.count()
        self.client.post(url)
        self.assertEqual(AutomationExecution.objects.count(), count_before)
        self.assertEqual(dispatch.call_count, 1)

    @patch('automation.services.dispatch_execution')
    def test_retry_rejects_browser_and_non_transient_failures(self, dispatch):
        # Create the email-config execution first: the browser case mutates the
        # shared approved version and would otherwise block normal enqueueing.
        config_exec = self._execution(
            self.internal_workflow,
            'retry-config',
            status='failed',
            failure_code='invalid_action_config',
        )
        browser_exec = self._execution(
            self.other_internal_workflow,
            'retry-browser',
            status='failed',
            failure_code='http_transport_error',
        )
        WorkflowVersion.objects.filter(pk=browser_exec.workflow_version_id).update(
            config=BROWSER_CONFIG,
        )
        self.client.force_login(self.staff)

        for execution in (browser_exec, config_exec):
            response = self.client.post(
                reverse('rpa_dashboard:internal_execution_retry', args=[execution.pk])
            )
            self.assertEqual(response.status_code, 302)
            execution.refresh_from_db()
            self.assertEqual(execution.status, 'failed')
        dispatch.assert_not_called()

    def test_customer_execution_cannot_be_retried_from_internal_console(self):
        execution = self._customer_execution('retry-customer')
        self.client.force_login(self.staff)
        response = self.client.post(
            reverse('rpa_dashboard:internal_execution_retry', args=[execution.pk])
        )
        self.assertEqual(response.status_code, 404)
        execution.refresh_from_db()
        self.assertEqual(execution.status, 'queued')

    def test_csrf_is_required_for_state_changing_endpoints(self):
        execution = self._execution(self.internal_workflow, 'csrf-exec', status='failed')
        csrf_client = Client(enforce_csrf_checks=True)
        csrf_client.force_login(self.staff)

        start_response = csrf_client.post(
            reverse('rpa_dashboard:internal_execution_start'),
            {
                'workflow': self.internal_workflow.pk,
                'client': self.customer.pk,
                'operator': self.staff.pk,
                'payload': '{}',
            },
        )
        self.assertEqual(start_response.status_code, 403)

        retry_response = csrf_client.post(
            reverse('rpa_dashboard:internal_execution_retry', args=[execution.pk])
        )
        self.assertEqual(retry_response.status_code, 403)
        execution.refresh_from_db()
        self.assertEqual(execution.status, 'failed')

    # -- historical separation and exports ----------------------------------

    def test_legacy_simulated_records_are_preserved_and_labelled(self):
        legacy_workflow = RPAWorkflow.objects.create(
            wf_id='WF-LEGACY',
            title='Simulated invoice workflow',
            step_definitions=['Init'],
        )
        WorkflowRun.objects.create(workflow=legacy_workflow, status='SUCCESS')

        self.client.force_login(self.staff)
        dashboard = self.client.get(reverse('rpa_dashboard:rpa_dashboard'))
        self.assertEqual(dashboard.context['metrics']['total_executions'], 0)
        self.assertEqual(dashboard.context['legacy_workflow_count'], 1)
        self.assertEqual(dashboard.context['legacy_run_count'], 1)

        legacy = self.client.get(reverse('rpa_dashboard:legacy_dashboard'))
        self.assertContains(legacy, 'Simulated invoice workflow')
        self.assertContains(legacy, 'Historical simulation data')

        detail = self.client.get(
            reverse('rpa_dashboard:workflow_detail', args=[legacy_workflow.wf_id])
        )
        self.assertEqual(detail.status_code, 200)
        self.assertContains(detail, 'SIMULATED HISTORICAL RECORD')

        self.client.force_login(self.owner)
        self.assertEqual(
            self.client.get(
                reverse('rpa_dashboard:workflow_detail', args=[legacy_workflow.wf_id])
            ).status_code,
            403,
        )

    def test_export_is_staff_only_and_redacts_failure_reason(self):
        self._execution(
            self.internal_workflow,
            'export-exec',
            status='failed',
            failure_code='http_transport_error',
            error_message='token=export-secret',
        )
        export_url = reverse('rpa_dashboard:export_executions_csv')

        self.client.force_login(self.owner)
        self.assertEqual(self.client.get(export_url).status_code, 403)

        self.client.force_login(self.staff)
        response = self.client.get(export_url)
        self.assertEqual(response.status_code, 200)
        self.assertIn('text/csv', response['Content-Type'])
        content = response.content.decode()
        self.assertIn('Nightly internal report', content)
        self.assertNotIn('export-secret', content)
