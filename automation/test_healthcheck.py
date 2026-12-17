"""Tests for the four-state, non-mutating automation health check."""

from __future__ import annotations

import json
import os
import stat
import tempfile
from types import SimpleNamespace
from unittest.mock import Mock, patch

from django.test import TestCase, override_settings

from automation.execution.action_state import idempotency_key_for
from automation.management.commands.automation_healthcheck import (
    AUTOMATION_TASK_NAME,
    DEGRADED,
    HEALTHY,
    NOT_VERIFIABLE,
    UNAVAILABLE,
    Command,
    _writable_directory_for_browser_worker,
)
from automation.models import ActionExecution
from automation.testing import make_customer, make_user, make_workflow

ENV = {
    'SECRET_KEY': 'unit-test-only-secret',
    'DEBUG': 'False',
    'ALLOWED_HOSTS': 'app.example.test',
    'DATABASE_URL': 'postgresql://unit-test-only-host/db',
    'USE_CELERY': 'True',
    'CELERY_BROKER_URL': 'redis://unit-test-only-host:6379/0',
    'AUTOMATION_CREDENTIAL_ENCRYPTION_KEY': 'unit-test-only-key',
}


class HealthcheckTests(TestCase):
    def setUp(self):
        self.temp_dir = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp_dir.cleanup)
        # Report-shape tests use a temp dir owned by the test process. The
        # permission rule itself is exercised separately below.
        artifact_perms = patch(
            'automation.management.commands.automation_healthcheck.'
            '_writable_directory_for_browser_worker',
            return_value=True,
        )
        artifact_perms.start()
        self.addCleanup(artifact_perms.stop)
        owner = make_user('healthcheck-owner')
        customer = make_customer(owner, name='Healthcheck Corp')
        self.workflow = make_workflow(customer, user=owner)

    def _settings(self):
        return override_settings(
            AUTOMATION_ARTIFACT_ROOT=self.temp_dir.name,
            AUTOMATION_CREDENTIAL_ENCRYPTION_KEY=ENV['AUTOMATION_CREDENTIAL_ENCRYPTION_KEY'],
            AUTOMATION_EXECUTION_MODE='celery',
            USE_CELERY=True,
            DEBUG=False,
            ALLOWED_HOSTS=['app.example.test'],
            SECURE_SSL_REDIRECT=True,
            SECURE_HSTS_SECONDS=31536000,
        )

    def _report(self, *, check_broker=False):
        with self._settings(), patch.dict(os.environ, ENV, clear=False):
            return Command()._build_report(check_broker)

    def test_all_checks_use_explicit_four_state_vocabulary(self):
        allowed = {HEALTHY, DEGRADED, UNAVAILABLE, NOT_VERIFIABLE}
        report = self._report()
        self.assertIn(report['status'], allowed)
        for detail in report['checks'].values():
            self.assertIn(detail['status'], allowed)

    def test_healthy_report_requires_real_worker_inspection(self):
        inspection = {
            'verifiable': True,
            'pings': ['worker@web', 'browser@worker'],
            'queues': {'celery', 'browser'},
            'tasks': {AUTOMATION_TASK_NAME},
            'queue_metadata_available': True,
        }
        with patch.object(Command, '_broker_check', return_value={
            'status': HEALTHY, 'detail': 'ok',
        }), patch.object(Command, '_redis_check', return_value={
            'status': HEALTHY, 'detail': 'ok',
        }), patch.object(Command, '_inspect_celery', return_value=inspection):
            report = self._report(check_broker=True)
        self.assertEqual(report['status'], HEALTHY, report['checks'])
        self.assertEqual(report['checks']['workers']['status'], HEALTHY)
        self.assertEqual(report['checks']['browser_worker_readiness']['status'], HEALTHY)

    def test_redis_reachability_alone_does_not_report_healthy_workers(self):
        inspection = {
            'verifiable': True,
            'pings': [],
            'queues': set(),
            'tasks': set(),
            'queue_metadata_available': False,
        }
        with patch.object(Command, '_broker_check', return_value={
            'status': HEALTHY, 'detail': 'ok',
        }), patch.object(Command, '_redis_check', return_value={
            'status': HEALTHY, 'detail': 'ok',
        }), patch.object(Command, '_inspect_celery', return_value=inspection):
            report = self._report(check_broker=True)
        self.assertEqual(report['checks']['redis']['status'], HEALTHY)
        self.assertEqual(report['checks']['workers']['status'], UNAVAILABLE)
        self.assertEqual(report['checks']['browser_worker_readiness']['status'], UNAVAILABLE)
        self.assertNotEqual(report['status'], HEALTHY)

    def test_broker_not_checked_is_not_verifiable(self):
        report = self._report(check_broker=False)
        for name in ('broker', 'redis', 'workers', 'browser_worker_readiness'):
            self.assertEqual(report['checks'][name]['status'], NOT_VERIFIABLE)

    def test_pending_automation_migration_is_degraded(self):
        executor = Mock()
        executor.migration_plan.return_value = [
            (SimpleNamespace(app_label='automation', name='9999_future'), None),
        ]
        with patch(
            'automation.management.commands.automation_healthcheck.MigrationExecutor',
            return_value=executor,
        ):
            report = self._report()
        self.assertEqual(report['checks']['migrations']['status'], DEGRADED)
        self.assertIn('automation.9999_future', report['checks']['migrations']['detail'])

    def test_needs_review_actions_are_reported(self):
        owner = make_user('healthcheck-review-owner')
        customer = make_customer(owner, name='Healthcheck Review Corp')
        workflow = make_workflow(customer, user=owner)
        execution = workflow.executions.create(
            workflow_version=workflow.versions.get(),
            execution_key='healthcheck-review-execution',
            status='failed',
            execution_context='internal',
        )
        step = {'index': 0, 'type': 'http_request'}
        ActionExecution.objects.create(
            execution=execution,
            action_index=0,
            action_key='v1:0:http_request',
            action_type='http_request',
            idempotency_key=idempotency_key_for(execution, step),
            state='needs_review',
        )
        report = self._report()
        self.assertEqual(report['checks']['needs_review_actions']['status'], DEGRADED)
        self.assertIn('1 action', report['checks']['needs_review_actions']['detail'])

    def test_report_never_contains_secret_values(self):
        sentinel = 'TOP-SECRET-UNIT-TEST-VALUE'
        with patch.dict(os.environ, {**ENV, 'SECRET_KEY': sentinel,
                                     'CELERY_BROKER_URL': f'redis://:{sentinel}@host:6379/0'},
                        clear=False):
            with self._settings():
                report = Command()._build_report(False)
        serialized = json.dumps(report)
        self.assertNotIn(sentinel, serialized)

    def test_building_report_does_not_mutate_execution_data(self):
        first = self._report()
        second = self._report()
        self.assertEqual(first['checks']['stuck_executions'],
                         second['checks']['stuck_executions'])
        self.assertEqual(first['checks']['needs_review_actions'],
                         second['checks']['needs_review_actions'])


class ArtifactPermissionTests(TestCase):
    """Validate the browser-worker permission rule without root privileges."""

    @staticmethod
    def _info(uid, gid, perms, *, is_dir=True):
        kind = stat.S_IFDIR if is_dir else stat.S_IFREG
        return SimpleNamespace(st_uid=uid, st_gid=gid, st_mode=kind | perms)

    def test_owner_uid_10001_with_owner_write_and_execute(self):
        with patch('automation.management.commands.automation_healthcheck.os.stat',
                   return_value=self._info(10001, 10001, 0o750)):
            self.assertTrue(_writable_directory_for_browser_worker('/artifacts'))

    def test_group_gid_10001_with_group_write_and_execute(self):
        with patch('automation.management.commands.automation_healthcheck.os.stat',
                   return_value=self._info(0, 10001, 0o770)):
            self.assertTrue(_writable_directory_for_browser_worker('/artifacts'))

    def test_root_owned_0755_is_not_browser_writable(self):
        with patch('automation.management.commands.automation_healthcheck.os.stat',
                   return_value=self._info(0, 0, 0o755)):
            self.assertFalse(_writable_directory_for_browser_worker('/artifacts'))

    def test_world_writable_is_deliberately_rejected(self):
        with patch('automation.management.commands.automation_healthcheck.os.stat',
                   return_value=self._info(0, 0, 0o777)):
            self.assertFalse(_writable_directory_for_browser_worker('/artifacts'))

    def test_owner_without_write_is_rejected(self):
        with patch('automation.management.commands.automation_healthcheck.os.stat',
                   return_value=self._info(10001, 10001, 0o550)):
            self.assertFalse(_writable_directory_for_browser_worker('/artifacts'))

    def test_non_directory_and_missing_path_are_rejected(self):
        with patch('automation.management.commands.automation_healthcheck.os.stat',
                   return_value=self._info(10001, 10001, 0o750, is_dir=False)):
            self.assertFalse(_writable_directory_for_browser_worker('/artifacts'))
        with patch('automation.management.commands.automation_healthcheck.os.stat',
                   side_effect=OSError('missing')):
            self.assertFalse(_writable_directory_for_browser_worker('/artifacts'))

    @override_settings(AUTOMATION_ARTIFACT_ROOT='/artifacts')
    def test_artifact_check_reports_unavailable_when_browser_cannot_write(self):
        with patch('automation.management.commands.automation_healthcheck.os.stat',
                   return_value=self._info(0, 0, 0o755)):
            result = Command._artifact_check()
        self.assertEqual(result['status'], UNAVAILABLE)
        self.assertIn('10001', result['detail'])
