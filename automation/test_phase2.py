from __future__ import annotations

import json
from unittest.mock import patch

from cryptography.fernet import Fernet
from django.contrib.auth import get_user_model
from django.contrib.auth.models import Group
from django.test import TestCase, override_settings
from django.urls import reverse
from rest_framework.test import APIRequestFactory

from crm.models import Customer

from .access import GROUP_MANAGERS
from .execution.engine import enqueue_workflow_execution, run_execution
from .execution.errors import BillingRequired, ExecutionRejected
from .forms import AutomationRequestForm
from .models import (
    AutomationExecution,
    AutomationWorkflow,
    IntegrationConnection,
    WorkflowVersion,
)
from .services import create_internal_execution
from .testing import make_customer, make_plan, make_subscription, make_user, make_workflow

from workload.api import WorkItemSerializer
from workload.forms import WorkItemForm
from workload.models import WorkItem


User = get_user_model()
TEST_FERNET_KEY = Fernet.generate_key().decode()


def make_staff(username: str):
    user = make_user(username)
    user.is_staff = True
    user.save(update_fields=['is_staff'])
    return user


def email_config(recipient: str) -> dict:
    return {
        'steps': [{
            'type': 'email',
            'config': {
                'to': recipient,
                'subject': 'Phase 2',
                'body': 'Approved version only',
            },
        }],
    }


@override_settings(
    AUTOMATION_EXECUTION_MODE='inline',
    AUTOMATION_RETRY_BACKOFF_SECONDS=0,
    AUTOMATION_CREDENTIAL_ENCRYPTION_KEY=TEST_FERNET_KEY,
)
class InternalRpaSecurityTests(TestCase):
    def setUp(self):
        self.staff = make_staff('phase2-staff')
        manager_group, _ = Group.objects.get_or_create(name=GROUP_MANAGERS)
        self.staff.groups.add(manager_group)
        self.owner = make_user('phase2-owner')
        self.customer = make_customer(self.owner, name='Acme Corp')
        self.other_owner = make_user('phase2-other-owner')
        self.other_customer = make_customer(self.other_owner, name='Other Corp')
        self.plan = make_plan('phase2-plan', limit=10)
        self.subscription = make_subscription(self.customer, self.plan)
        self.workflow = make_workflow(self.customer, user=self.staff)
        self.workflow.title = 'Acme customer workflow'
        self.workflow.save(update_fields=['title'])

    def _internal_workflow(
        self,
        customer,
        *,
        config=None,
        created_by=None,
        approved=True,
        title='Internal nightly cleanup',
    ):
        workflow = make_workflow(
            customer,
            config=config or email_config('approved@example.test'),
            user=created_by or self.staff,
        )
        workflow.title = title
        workflow.managed_internally = True
        workflow.save(update_fields=['title', 'managed_internally'])
        if not approved:
            workflow.versions.update(approved=False, approved_by=None)
        return workflow

    # -- staff/customer separation -----------------------------------------

    def test_customer_cannot_access_internal_rpa_management(self):
        internal_workflow = self._internal_workflow(self.customer, approved=False)
        version = internal_workflow.versions.get(version_number=1)
        self.client.force_login(self.owner)

        urls = [
            reverse('automation:internal_dashboard'),
            reverse('automation:internal_workflow_create'),
            reverse('automation:internal_workflow_detail', args=[internal_workflow.pk]),
            reverse('automation:internal_workflow_edit', args=[internal_workflow.pk]),
            reverse('automation:internal_version_create', args=[internal_workflow.pk]),
            reverse('automation:internal_execution_list'),
            reverse('automation:internal_execution_create'),
        ]
        for url in urls:
            with self.subTest(url=url):
                self.assertEqual(self.client.get(url).status_code, 403)

        approve_url = reverse('automation:internal_version_approve', args=[version.pk])
        self.assertEqual(self.client.post(approve_url).status_code, 403)
        version.refresh_from_db()
        self.assertFalse(version.approved)

    def test_staff_flag_without_rpa_role_is_denied(self):
        staff_without_role = make_staff('phase2-staff-no-role')
        self.client.force_login(staff_without_role)

        self.assertEqual(
            self.client.get(reverse('automation:internal_dashboard')).status_code,
            403,
        )
        self.assertEqual(
            self.client.get(reverse('automation:admin_queue')).status_code,
            403,
        )
        self.assertFalse(Customer.objects.filter(user=staff_without_role).exists())

    def test_anonymous_visitor_is_redirected_to_login(self):
        response = self.client.get(reverse('automation:internal_dashboard'))
        self.assertEqual(response.status_code, 302)
        self.assertIn('/users/login/', response['Location'])

    def test_staff_can_create_approve_and_run_internal_workflow(self):
        self.client.force_login(self.staff)
        create_url = reverse('automation:internal_workflow_create')
        response = self.client.post(create_url, {
            'customer': self.customer.pk,
            'title': 'Internal nightly cleanup',
            'description': 'Staff-managed cleanup',
            'status': 'active',
            'trigger': 'manual',
            'managed_internally': 'on',
            'initial_config': json.dumps(email_config('approved@example.test')),
        })
        self.assertEqual(response.status_code, 302)

        workflow = AutomationWorkflow.objects.get(title='Internal nightly cleanup')
        version = workflow.versions.get(version_number=1)
        self.assertFalse(version.approved)

        with self.assertRaises(ExecutionRejected) as caught:
            enqueue_workflow_execution(
                workflow,
                context=AutomationExecution.CONTEXT_INTERNAL,
                requested_by=self.staff,
                dispatch=False,
            )
        self.assertEqual(caught.exception.code, 'approved_version_required')

        response = self.client.post(
            reverse('automation:internal_version_approve', args=[version.pk]),
        )
        self.assertEqual(response.status_code, 302)
        version.refresh_from_db()
        self.assertTrue(version.approved)
        self.assertEqual(version.approved_by, self.staff)

        execution, created = enqueue_workflow_execution(
            workflow,
            context=AutomationExecution.CONTEXT_INTERNAL,
            requested_by=self.staff,
            dispatch=False,
        )
        self.assertTrue(created)
        self.assertEqual(execution.execution_context, 'internal')
        self.assertEqual(execution.workflow_version, version)
        self.assertIsNone(execution.subscription)

    def test_customer_cannot_see_or_trigger_internal_workflow(self):
        internal_workflow = self._internal_workflow(self.customer)
        self.client.force_login(self.owner)

        response = self.client.get(reverse('automation:my_automations'))
        self.assertNotContains(response, internal_workflow.title)

        detail_url = reverse('automation:automation_detail', args=[internal_workflow.pk])
        self.assertEqual(self.client.get(detail_url).status_code, 404)
        trigger_url = reverse('automation:workflow_trigger', args=[internal_workflow.pk])
        self.assertEqual(self.client.post(trigger_url).status_code, 404)

    # -- customer reports ---------------------------------------------------

    def test_customer_a_cannot_access_customer_b_execution_or_report(self):
        execution, _ = enqueue_workflow_execution(
            self.workflow,
            execution_key='cross-tenant-exec',
            dispatch=False,
        )
        other_workflow = make_workflow(self.other_customer, user=self.other_owner)
        self.client.force_login(self.other_owner)

        status_url = reverse('automation:execution_status', args=[execution.pk])
        self.assertEqual(self.client.get(status_url).status_code, 404)

        history_url = reverse('automation:execution_history', args=[other_workflow.pk])
        response = self.client.get(history_url)
        self.assertEqual(response.status_code, 200)
        self.assertNotContains(response, 'Acme customer workflow')

    @override_settings(AUTOMATION_CLIENT_REPORTS_ENABLED=False)
    def test_internal_execution_report_hidden_from_customer_by_default(self):
        internal_workflow = self._internal_workflow(self.customer)
        execution, _ = enqueue_workflow_execution(
            internal_workflow,
            context=AutomationExecution.CONTEXT_INTERNAL,
            client=self.customer,
            requested_by=self.staff,
            execution_key='internal-hidden-exec',
            dispatch=False,
        )
        self.client.force_login(self.owner)
        url = reverse('automation:execution_status', args=[execution.pk])
        self.assertEqual(self.client.get(url).status_code, 404)

    # -- config/credential exposure ----------------------------------------

    def test_customer_cannot_retrieve_config_or_credentials(self):
        marker = 'secret-config-recipient@example.test'
        workflow = make_workflow(
            self.customer,
            config=email_config(marker),
            user=self.staff,
        )
        connection = IntegrationConnection.objects.create(
            customer=self.customer,
            name='Customer API',
            provider='custom',
            status='active',
        )
        connection.set_credentials({'token': 'secret-token-value'})
        connection.save()

        self.client.force_login(self.owner)
        response = self.client.get(reverse('automation:automation_detail', args=[workflow.pk]))
        self.assertEqual(response.status_code, 200)
        self.assertNotContains(response, marker)
        self.assertNotContains(response, 'secret-token-value')
        self.assertNotIn('config', AutomationRequestForm().fields)

    # -- approved version enforcement --------------------------------------

    def test_unapproved_version_cannot_execute(self):
        unapproved = WorkflowVersion.objects.create(
            workflow=self.workflow,
            version_number=2,
            config=email_config('unapproved@example.test'),
            approved=False,
        )
        with self.assertRaises(ExecutionRejected) as caught:
            enqueue_workflow_execution(
                self.workflow,
                workflow_version=unapproved,
                dispatch=False,
            )
        self.assertEqual(caught.exception.code, 'version_not_approved')

    def test_approved_version_executes_and_ignores_mutable_workflow_config(self):
        self.workflow.config = email_config('mutated@example.test')
        self.workflow.save(update_fields=['config'])

        with patch('automation.execution.actions._send_email') as send_email:
            execution, _ = enqueue_workflow_execution(
                self.workflow,
                execution_key='approved-version-exec',
            )
            run_execution(execution.pk)

        execution.refresh_from_db()
        self.assertEqual(execution.status, 'succeeded')
        self.assertEqual(execution.workflow_version.version_number, 1)
        self.assertEqual(send_email.call_args.kwargs['to'], ['recipient@example.test'])
        self.assertNotEqual(
            execution.workflow_version.config,
            self.workflow.config,
        )

    def test_run_execution_rejects_unapproved_version_recorded_on_execution(self):
        execution, _ = enqueue_workflow_execution(
            self.workflow,
            execution_key='version-downgrade-exec',
            dispatch=False,
        )
        unapproved = WorkflowVersion.objects.create(
            workflow=self.workflow,
            version_number=2,
            config=email_config('unapproved@example.test'),
            approved=False,
        )
        AutomationExecution.objects.filter(pk=execution.pk).update(workflow_version=unapproved)

        result = run_execution(execution.pk)
        execution.refresh_from_db()
        self.assertEqual(result['failure_code'], 'approved_version_required')
        self.assertEqual(execution.status, 'failed')

    # -- billing separation -------------------------------------------------

    def test_internal_policy_does_not_disable_customer_billing(self):
        no_subscription_customer = make_customer(
            make_user('no-subscription-owner'),
            name='No Subscription Corp',
        )
        customer_workflow = make_workflow(no_subscription_customer, user=self.staff)
        with self.assertRaises(BillingRequired):
            enqueue_workflow_execution(
                customer_workflow,
                context=AutomationExecution.CONTEXT_CUSTOMER,
                execution_key='customer-billing-exec',
                dispatch=False,
            )

        internal_workflow = self._internal_workflow(no_subscription_customer)
        execution, _ = enqueue_workflow_execution(
            internal_workflow,
            context=AutomationExecution.CONTEXT_INTERNAL,
            client=no_subscription_customer,
            requested_by=self.staff,
            execution_key='internal-no-subscription-exec',
            dispatch=False,
        )
        self.assertIsNone(execution.subscription)
        self.assertEqual(execution.usage_count, 0)

        with override_settings(AUTOMATION_INTERNAL_REQUIRE_SUBSCRIPTION=True):
            with self.assertRaises(BillingRequired):
                enqueue_workflow_execution(
                    internal_workflow,
                    context=AutomationExecution.CONTEXT_INTERNAL,
                    client=no_subscription_customer,
                    requested_by=self.staff,
                    execution_key='internal-subscription-required-exec',
                    dispatch=False,
                )

    def test_internal_execution_requires_staff_operator(self):
        internal_workflow = self._internal_workflow(self.customer)
        with self.assertRaises(ExecutionRejected) as caught:
            enqueue_workflow_execution(
                internal_workflow,
                context=AutomationExecution.CONTEXT_INTERNAL,
                requested_by=self.owner,
                dispatch=False,
            )
        self.assertEqual(caught.exception.code, 'staff_required')

    # -- workload bridge ----------------------------------------------------

    def _work_item_payload(self, *, client, workflow):
        return {
            'title': 'Route invoice exception',
            'description': 'Repeatable work',
            'category': 'AUTOMATED',
            'priority': 'MEDIUM',
            'status': 'NEW',
            'client': client.pk,
            'automation_workflow': workflow.pk,
            'source_module': 'MANUAL',
            'estimated_hours': '0',
            'actual_hours': '0',
        }

    def test_workitem_form_rejects_another_clients_workflow(self):
        form = WorkItemForm(
            data=self._work_item_payload(
                client=self.other_customer,
                workflow=self.workflow,
            ),
            actor=self.staff,
        )
        self.assertFalse(form.is_valid())
        self.assertIn('automation_workflow', form.errors)

        valid_form = WorkItemForm(
            data=self._work_item_payload(
                client=self.customer,
                workflow=self.workflow,
            ),
            actor=self.staff,
        )
        self.assertTrue(valid_form.is_valid(), valid_form.errors)

    def test_workitem_api_rejects_another_clients_workflow(self):
        request = APIRequestFactory().post('/api/workload/work-items/')
        request.user = self.staff
        serializer = WorkItemSerializer(
            data=self._work_item_payload(
                client=self.other_customer,
                workflow=self.workflow,
            ),
            context={'request': request},
        )
        self.assertFalse(serializer.is_valid())
        self.assertIn('automation_workflow', serializer.errors)

        valid_serializer = WorkItemSerializer(
            data=self._work_item_payload(
                client=self.customer,
                workflow=self.workflow,
            ),
            context={'request': request},
        )
        self.assertTrue(valid_serializer.is_valid(), valid_serializer.errors)

    def test_internal_bridge_validates_client_and_is_idempotent(self):
        internal_workflow = self._internal_workflow(self.customer)
        work_item = WorkItem.objects.create(
            title='Automated customer report',
            client=self.customer,
            automation_workflow=internal_workflow,
            automation_eligible=True,
            created_by=self.staff,
        )

        execution, created = create_internal_execution(
            work_item=work_item,
            requested_by=self.staff,
            dispatch=False,
        )
        self.assertTrue(created)
        self.assertEqual(execution.execution_context, 'internal')
        self.assertEqual(execution.client, self.customer)
        self.assertEqual(execution.work_item, work_item)
        self.assertEqual(execution.operator, self.staff)

        duplicate, created_again = create_internal_execution(
            work_item=work_item,
            requested_by=self.staff,
            dispatch=False,
        )
        self.assertFalse(created_again)
        self.assertEqual(duplicate.pk, execution.pk)
        self.assertEqual(
            AutomationExecution.objects.filter(work_item=work_item).count(),
            1,
        )

    def test_internal_bridge_rejects_cross_client_work_item(self):
        internal_workflow = self._internal_workflow(self.customer)
        work_item = WorkItem.objects.create(
            title='Other client work',
            client=self.other_customer,
            automation_workflow=internal_workflow,
            automation_eligible=True,
            created_by=self.staff,
        )
        with self.assertRaises(ExecutionRejected) as caught:
            create_internal_execution(
                work_item=work_item,
                requested_by=self.staff,
                dispatch=False,
            )
        self.assertEqual(caught.exception.code, 'tenant_mismatch')

    def test_internal_bridge_rejects_ineligible_work_item(self):
        internal_workflow = self._internal_workflow(self.customer)
        work_item = WorkItem.objects.create(
            title='Manual-only work',
            client=self.customer,
            automation_workflow=internal_workflow,
            automation_eligible=False,
            created_by=self.staff,
        )
        with self.assertRaises(ExecutionRejected) as caught:
            create_internal_execution(
                work_item=work_item,
                requested_by=self.staff,
                dispatch=False,
            )
        self.assertEqual(caught.exception.code, 'work_item_not_eligible')
