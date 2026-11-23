"""Recover automation executions abandoned by a crashed worker or broker.

Celery's ``acks_late`` redelivers a message when a worker dies, but a broker or
worker restart can still leave a row stuck in ``running``. A queue publish can
also fail *after* the queued row commits. This command repairs all three cases:

* stale ``running`` rows, using ``last_heartbeat_at`` when available and
  falling back to ``started_at`` for legacy rows;
* ``queued`` rows with ``dispatch_failed=True``;
* ``queued`` rows whose ``next_retry_at`` is due but whose task was lost.

Every reset is a single conditional ``UPDATE ... WHERE`` so it works on SQLite
where ``select_for_update()`` is a no-op. The worker token is cleared, which
prevents a superseded worker from checkpointing or finishing the row after a
takeover. Run it from cron/systemd if Celery beat is unavailable.
"""

from __future__ import annotations

from datetime import timedelta

from django.core.management.base import BaseCommand
from django.db.models import Q
from django.utils import timezone

from automation.execution.action_state import unresolved_actions
from automation.execution.engine import (
    _failure_entry,
    _mark_unresolved_for_review,
    _max_attempts,
    _stale_execution_seconds,
    dispatch_execution,
    write_execution_log,
)
from automation.models import AutomationExecution


class Command(BaseCommand):
    help = 'Recover stale, undelivered, and due-for-retry automation executions.'

    def add_arguments(self, parser):
        parser.add_argument(
            '--dry-run',
            action='store_true',
            help='List recoverable executions without changing or dispatching them.',
        )
        parser.add_argument(
            '--limit',
            type=int,
            default=100,
            help='Maximum number of executions to process in one run (default: 100).',
        )

    def _candidates(self, now, cutoff):
        """Return ids across all recovery categories, oldest first."""
        running = Q(
            status='running',
        ) & (
            Q(last_heartbeat_at__lt=cutoff)
            | Q(last_heartbeat_at__isnull=True, started_at__lt=cutoff)
        )
        undelivered = Q(status='queued', dispatch_failed=True)
        due_retry = Q(status='queued', next_retry_at__isnull=False, next_retry_at__lte=now)
        return list(
            AutomationExecution.objects.filter(
                Q(pk__isnull=False) & (running | undelivered | due_retry),
                attempt_count__lt=_max_attempts(),
            )
            .order_by('created_at', 'pk')
            .values_list('pk', flat=True)[: max(1, int(self._limit))]
        )

    def handle(self, *args, **options):
        dry_run = options['dry_run']
        self._limit = options['limit']
        now = timezone.now()
        cutoff = now - timedelta(seconds=_stale_execution_seconds())

        candidates = self._candidates(now, cutoff)
        if not candidates:
            self.stdout.write('No stale, undelivered, or due-for-retry executions found.')
            return

        if dry_run:
            self.stdout.write(f'{len(candidates)} execution(s) would be requeued.')
            self.stdout.write('Execution ids: ' + ', '.join(str(pk) for pk in candidates))
            return

        recovered: list[int] = []
        failed: list[tuple[int, str]] = []
        reviewed: list[int] = []
        for execution_id in candidates:
            execution = AutomationExecution.objects.filter(pk=execution_id).first()
            if execution is None:
                continue

            reason = self._reason(execution, now, cutoff)
            if reason is None:
                continue

            # Phase 5.1: a running/unknown action may already have reached an
            # external system. Never dispatch it as a normal retry; preserve the
            # action history and hand the execution to an operator instead.
            if list(unresolved_actions(execution_id)):
                code = 'worker_lost' if reason == 'stale_running' else 'dispatch_abandoned'
                escalated = _mark_unresolved_for_review(
                    execution_id,
                    code='action_outcome_unknown',
                    reason=f'Recovery found an unresolved action ({code}).',
                )
                history = execution.failure_history if isinstance(execution.failure_history, list) else []
                history.append(_failure_entry(
                    'recovery_review',
                    'action_outcome_unknown',
                    'Execution stopped for manual review because an external action outcome is unknown.',
                    attempt=execution.attempt_count,
                    reason=reason,
                    actions=str(len(escalated)),
                ))
                changed = AutomationExecution.objects.filter(
                    pk=execution_id,
                    status=execution.status,
                    worker_token=execution.worker_token,
                ).update(
                    status='failed',
                    worker_token='',
                    completed_at=now,
                    next_retry_at=None,
                    dispatch_failed=False,
                    failure_code='action_outcome_unknown',
                    error_message=(
                        'An external action has an unknown outcome and needs manual review.'
                    ),
                    failure_history=history[-20:],
                )
                if changed:
                    write_execution_log(
                        execution,
                        'warning',
                        'Execution marked needs-review by recovery; external action was not replayed.',
                        {'event': 'recovery_review', 'reason': reason, 'actions': escalated},
                    )
                    reviewed.append(execution_id)
                continue

            # CAS on the exact values we inspected. This both claims the row and
            # invalidates the previous worker's ownership token.
            query = AutomationExecution.objects.filter(
                pk=execution_id,
                status=execution.status,
                worker_token=execution.worker_token,
                attempt_count=execution.attempt_count,
            )
            if reason == 'stale_running':
                query = query.filter(
                    Q(last_heartbeat_at=execution.last_heartbeat_at)
                    if execution.last_heartbeat_at is not None
                    else Q(last_heartbeat_at__isnull=True, started_at=execution.started_at)
                )
            elif reason == 'due_retry':
                query = query.filter(next_retry_at=execution.next_retry_at)

            history = execution.failure_history if isinstance(execution.failure_history, list) else []
            history.append(_failure_entry(
                'recovery_requeue',
                'worker_abandoned' if reason == 'stale_running' else 'dispatch_abandoned',
                'Execution was recovered after a worker, heartbeat, or dispatch was lost.',
                attempt=execution.attempt_count,
                reason=reason,
            ))

            changed = query.update(
                status='queued',
                worker_token='',
                started_at=None,
                last_heartbeat_at=None,
                next_retry_at=None,
                dispatch_failed=False,
                failure_history=history[-20:],
            )
            if not changed:
                continue

            write_execution_log(
                execution,
                'warning',
                f'Execution requeued by recovery command ({reason}).',
                {'event': 'recovery_requeue', 'reason': reason},
            )
            try:
                dispatch_execution(execution_id)
            except Exception as exc:  # noqa: BLE001 - operator command must continue
                # Leave the row queued and marked so the next run tries again.
                AutomationExecution.objects.filter(
                    pk=execution_id, status='queued',
                ).update(dispatch_failed=True)
                failed.append((execution_id, exc.__class__.__name__))
                continue
            recovered.append(execution_id)

        if recovered:
            self.stdout.write(self.style.SUCCESS(f'Requeued {len(recovered)} execution(s).'))
            self.stdout.write('Execution ids: ' + ', '.join(str(pk) for pk in recovered))
        if reviewed:
            self.stdout.write(self.style.WARNING(f'Marked {len(reviewed)} execution(s) as needs-review.'))
            self.stdout.write('Execution ids: ' + ', '.join(str(pk) for pk in reviewed))
        if failed:
            self.stdout.write(self.style.ERROR(f'{len(failed)} execution(s) could not be dispatched.'))
            for execution_id, error in failed:
                self.stdout.write(f'  {execution_id}: {error}')

    @staticmethod
    def _reason(execution, now, cutoff) -> str | None:
        if execution.status == 'running':
            anchor = execution.last_heartbeat_at or execution.started_at
            return 'stale_running' if anchor and anchor < cutoff else None
        if execution.status != 'queued':
            return None
        if execution.dispatch_failed:
            return 'undelivered'
        if execution.next_retry_at and execution.next_retry_at <= now:
            return 'due_retry'
        return None
