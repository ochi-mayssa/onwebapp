from __future__ import annotations

from django.contrib.auth import get_user_model
from django.contrib.auth.models import Group
from django.test import TestCase
from django.urls import reverse

from automation.access import GROUP_OPERATORS
from workload.permissions import GROUP_ADMINISTRATORS

from .models import RPAWorkflow, WorkflowRun, WorkflowStep

User = get_user_model()


class RpaDashboardAuthorizationTests(TestCase):
    def setUp(self):
        self.customer_user = User.objects.create_user(
            username='rpa-customer',
            email='rpa-customer@example.test',
            password='secret123',
        )
        self.staff = User.objects.create_user(
            username='rpa-staff',
            email='rpa-staff@example.test',
            password='secret123',
            is_staff=True,
        )
        operator_group, _ = Group.objects.get_or_create(name=GROUP_OPERATORS)
        self.staff.groups.add(operator_group)
        self.workflow = RPAWorkflow.objects.create(
            wf_id='WF-PHASE2',
            title='Historical simulation',
            step_definitions=['Init'],
        )
        self.run = WorkflowRun.objects.create(workflow=self.workflow, status='PENDING')
        self.step = WorkflowStep.objects.create(
            run=self.run,
            step_id='01',
            name='Init',
            status='PENDING',
        )

    def test_customer_cannot_access_dashboard_or_exports(self):
        self.client.force_login(self.customer_user)

        self.assertEqual(
            self.client.get(reverse('rpa_dashboard:rpa_dashboard')).status_code,
            403,
        )
        self.assertEqual(
            self.client.get(reverse('rpa_dashboard:workflow_detail', args=[self.workflow.wf_id])).status_code,
            403,
        )
        self.assertEqual(
            self.client.get(reverse('rpa_dashboard:export_run_csv', args=[self.run.pk])).status_code,
            403,
        )
        self.assertEqual(
            self.client.get(reverse('rpa_dashboard:export_run_pdf', args=[self.run.pk])).status_code,
            403,
        )
        self.assertEqual(
            self.client.post(reverse('rpa_dashboard:run_step_api', args=[self.step.pk])).status_code,
            403,
        )
        self.step.refresh_from_db()
        self.assertEqual(self.step.status, 'PENDING')

    def test_staff_can_mutate_pending_step_and_export_run(self):
        self.client.force_login(self.staff)

        response = self.client.post(reverse('rpa_dashboard:run_step_api', args=[self.step.pk]))
        self.assertEqual(response.status_code, 200)
        self.step.refresh_from_db()
        self.assertIn(self.step.status, ('PASS', 'FAIL'))

        csv_response = self.client.get(reverse('rpa_dashboard:export_run_csv', args=[self.run.pk]))
        self.assertEqual(csv_response.status_code, 200)
        self.assertIn('text/csv', csv_response['Content-Type'])

    def test_completed_step_history_cannot_be_mutated(self):
        self.step.status = 'PASS'
        self.step.save(update_fields=['status'])
        self.client.force_login(self.staff)

        response = self.client.post(reverse('rpa_dashboard:run_step_api', args=[self.step.pk]))
        self.assertEqual(response.status_code, 409)
        self.step.refresh_from_db()
        self.assertEqual(self.step.status, 'PASS')

    def test_workload_administrators_group_does_not_grant_rpa_access(self):
        operator = User.objects.create_user(
            username='rpa-admin',
            email='rpa-admin@example.test',
            password='secret123',
            is_staff=True,
        )
        group, _ = Group.objects.get_or_create(name=GROUP_ADMINISTRATORS)
        operator.groups.add(group)
        self.client.force_login(operator)
        self.assertEqual(
            self.client.get(reverse('rpa_dashboard:rpa_dashboard')).status_code,
            403,
        )

    def test_anonymous_visitor_is_redirected_to_login(self):
        response = self.client.get(reverse('rpa_dashboard:rpa_dashboard'))
        self.assertEqual(response.status_code, 302)
        self.assertIn('/users/login/', response['Location'])
