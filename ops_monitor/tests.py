from pathlib import Path
from types import SimpleNamespace

from django.test import TestCase

from automation.models import AutomationExecution, AutomationWorkflow
from crm.models import Customer
from operations.models import Incident
from ops_monitor.models import ExecutionObservation, IncidentLink, OutcomeRecord
from ops_monitor.services import (
    LegacyExecutionSource,
    link_incident,
    observe_execution,
    record_outcome,
)


def make_execution(customer, key, status='succeeded'):
    workflow = AutomationWorkflow.objects.create(
        customer=customer, title=f'Workflow {key}', managed_internally=True
    )
    return AutomationExecution.objects.create(
        workflow=workflow,
        client=customer,
        status=status,
        execution_key=key,
        execution_context=AutomationExecution.CONTEXT_INTERNAL,
        attempt_count=2,
        failure_code='' if status == 'succeeded' else 'provider_error',
    )


class ExecutionMonitoringTests(TestCase):
    def setUp(self):
        self.customer = Customer.objects.create(name='Tenant A', email='a@example.com')

    def test_observe_canonical_execution(self):
        execution = make_execution(self.customer, 'exec-1')
        observation = observe_execution(execution)
        self.assertEqual(observation.execution_id, execution.pk)
        self.assertEqual(observation.tenant_id, self.customer.pk)
        self.assertEqual(observation.status, 'succeeded')
        self.assertEqual(observation.execution_context, 'internal')

        execution.status = 'failed'
        execution.save(update_fields=['status'])
        refreshed = observe_execution(execution)
        self.assertEqual(refreshed.status, 'failed')
        self.assertEqual(ExecutionObservation.objects.count(), 1)

    def test_legacy_simulated_runs_are_rejected(self):
        legacy = SimpleNamespace(_meta=SimpleNamespace(app_label='rpa_dashboard'), pk=1)
        with self.assertRaises(LegacyExecutionSource):
            observe_execution(legacy)
        with self.assertRaises(LegacyExecutionSource):
            record_outcome(execution=legacy, outcome='succeeded')

    def test_outcome_and_incident_link(self):
        execution = make_execution(self.customer, 'exec-2')
        outcome = record_outcome(
            execution=execution, outcome='succeeded', metrics={'duration_seconds': 1.2}
        )
        self.assertEqual(outcome.execution_id, execution.pk)
        self.assertEqual(OutcomeRecord.objects.count(), 1)

        incident = Incident.objects.create(title='Flaky run', description='Investigate')
        link = link_incident(execution=execution, incident=incident, reason='repeat failure')
        self.assertEqual(link.execution_id, execution.pk)
        self.assertEqual(IncidentLink.objects.count(), 1)

    def test_monitor_source_does_not_import_the_legacy_simulator(self):
        source = Path(__file__).resolve().parent.joinpath('services.py').read_text(encoding='utf-8')
        self.assertNotIn('import rpa_dashboard', source)
        self.assertNotIn('from rpa_dashboard', source)
