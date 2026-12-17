"""Authorization matrix for the dedicated internal-RPA roles.

These tests pin the P0 boundary: Django's ``is_staff`` flag and unrelated
workload groups must never grant RPA access. Anonymous requests are redirected;
authenticated users without an RPA role receive a 403.
"""
from __future__ import annotations

from django.contrib.auth import get_user_model
from django.contrib.auth.models import Group
from django.test import TestCase
from django.urls import reverse

from .access import (
    GROUP_APPROVERS,
    GROUP_MANAGERS,
    GROUP_OPERATORS,
)

User = get_user_model()


class RpaRoleMatrixTests(TestCase):
    VIEW_URLS = (
        'automation:internal_dashboard',
        'automation:internal_execution_list',
        'rpa_dashboard:rpa_dashboard',
        'rpa_dashboard:internal_execution_list',
        'rpa_dashboard:export_executions_csv',
    )

    def setUp(self):
        operator_group, _ = Group.objects.get_or_create(name=GROUP_OPERATORS)
        approver_group, _ = Group.objects.get_or_create(name=GROUP_APPROVERS)
        manager_group, _ = Group.objects.get_or_create(name=GROUP_MANAGERS)

        self.regular = self._user('rpa-regular')
        self.staff_no_role = self._user('rpa-staff-no-role', is_staff=True)
        self.operator = self._user('rpa-operator')
        self.operator.groups.add(operator_group)
        self.approver = self._user('rpa-approver')
        self.approver.groups.add(approver_group)
        self.manager = self._user('rpa-manager')
        self.manager.groups.add(manager_group)
        self.superuser = self._user('rpa-superuser', is_staff=True, is_superuser=True)

    def _user(self, username, **flags):
        return User.objects.create_user(
            username=username,
            email=f'{username}@example.test',
            password='secret123',
            **flags,
        )

    def _status(self, user, url, *, method='get', data=None):
        self.client.force_login(user)
        response = getattr(self.client, method)(url, data or {})
        self.client.logout()
        return response.status_code

    def test_view_endpoints_require_an_rpa_role(self):
        url = reverse('automation:internal_dashboard')
        self.assertEqual(self.client.get(url).status_code, 302)
        self.assertEqual(self._status(self.regular, url), 403)
        self.assertEqual(self._status(self.staff_no_role, url), 403)
        for user in (self.operator, self.approver, self.manager, self.superuser):
            with self.subTest(user=user.username):
                self.assertEqual(self._status(user, url), 200)

    def test_operator_endpoints(self):
        url = reverse('rpa_dashboard:internal_execution_start')
        self.assertEqual(self._status(self.staff_no_role, url), 403)
        self.assertEqual(self._status(self.approver, url), 403)
        self.assertEqual(self._status(self.operator, url), 200)
        self.assertEqual(self._status(self.manager, url), 200)
        self.assertEqual(self._status(self.superuser, url), 200)

        retry_url = reverse('rpa_dashboard:internal_execution_retry', args=[999999])
        self.assertEqual(self._status(self.approver, retry_url, method='post'), 403)
        # Allowed roles pass the guard and then fail object lookup with a 404.
        self.assertEqual(self._status(self.operator, retry_url, method='post'), 404)
        self.assertEqual(self._status(self.manager, retry_url, method='post'), 404)
        self.assertEqual(self._status(self.superuser, retry_url, method='post'), 404)

    def test_approval_endpoints(self):
        queue_url = reverse('automation:admin_queue')
        self.assertEqual(self._status(self.operator, queue_url), 403)
        self.assertEqual(self._status(self.approver, queue_url), 200)
        self.assertEqual(self._status(self.manager, queue_url), 200)
        self.assertEqual(self._status(self.superuser, queue_url), 200)

        approve_url = reverse('automation:approve_request', args=[999999])
        self.assertEqual(self._status(self.operator, approve_url, method='post'), 403)
        self.assertEqual(self._status(self.approver, approve_url, method='post'), 404)
        self.assertEqual(self._status(self.manager, approve_url, method='post'), 404)

    def test_management_endpoints(self):
        url = reverse('automation:internal_workflow_create')
        self.assertEqual(self._status(self.operator, url), 403)
        self.assertEqual(self._status(self.approver, url), 403)
        self.assertEqual(self._status(self.manager, url), 200)
        self.assertEqual(self._status(self.superuser, url), 200)

        workflow_url = reverse('automation:request_create_workflow', args=[999999])
        self.assertEqual(self._status(self.operator, workflow_url, method='post'), 403)
        self.assertEqual(self._status(self.approver, workflow_url, method='post'), 403)
        self.assertEqual(self._status(self.manager, workflow_url, method='post'), 404)
        self.assertEqual(self._status(self.superuser, workflow_url, method='post'), 404)
