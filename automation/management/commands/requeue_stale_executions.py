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
takeover. Celery Beat runs this every five minutes via
``automation.recover_stale_executions``; it can also be run manually, and
``--dry-run`` remains available for inspection.
"""

from __future__ import annotations

import logging
from datetime import timedelta

from django.core.management.base import BaseCommand
from django.db import transaction
from django.db.models import Q
from django.utils import timezone

from automation.execution.action_state import (
    invalidate_failed_action_leases,
    unresolved_actions,
)
from automation.execution.engine import (
    _failure_entry,
    _mark_unresolved_for_review,
    _max_attempts,
    _stale_execution_seconds,
    dispatch_execution,
    write_execution_log,
)
from automation.models import AutomationExecution

logger = logging.getLogger('automation')


def _candidates(now, cutoff, limit):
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
        .values_list('pk', flat=True)[: max(1, int(limit))]
    )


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


def run_recovery(*, dry_run=False, limit=100, now=None, stdout=None, style=None) -> dict:
    """Run one recovery pass and return a structured summary.

    This is the single implementation used by both the management command and
    the scheduled Celery task. Callers that want no human-readable output may
    omit ``stdout``. The summary is safe for structured logging and tests; the
    command itself returns ``None`` because Django writes a command handler's
    return value to stdout.
    """
    limit = max(1, int(limit))
    now = now or timezone.now()
    cutoff = now - timedelta(seconds=_stale_execution_seconds())

    def _write(message, color=None):
        if stdout is None:
            return
        stdout.write((color(message) if color else message) + '\n')

    candidates = _candidates(now, cutoff, limit)
    if not candidates:
        _write('No stale, undelivered, or due-for-retry executions found.')
        logger.info('Stale execution recovery found no candidates.')
        return {'candidates': 0, 'requeued': [], 'reviewed': [], 'dispatch_failed': []}

    if dry_run:
        _write(f'{len(candidates)} execution(s) would be requeued.')
        _write('Execution ids: ' + ', '.join(str(pk) for pk in candidates))
        logger.info(
            'Stale execution recovery dry-run found %s candidate(s).',
            len(candidates),
        )
        return {
            'dry_run': True,
            'candidates': len(candidates),
            'requeued': [],
            'reviewed': [],
            'dispatch_failed': [],
        }

    recovered: list[int] = []
    failed: list[tuple[int, str]] = []
    reviewed: list[int] = []
    for execution_id in candidates:
        execution = AutomationExecution.objects.filter(pk=execution_id).first()
        if execution is None:
            continue

        reason = _reason(execution, now, cutoff)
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
            with transaction.atomic():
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
                    invalidate_failed_action_leases(
                        execution_id,
                        expected_worker_token=execution.worker_token,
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
        elif reason == 'undelivered':
            # Include the flag in the CAS so two overlapping recovery runs
            # cannot both claim and dispatch the same undelivered row.
            query = query.filter(dispatch_failed=True)

        history = execution.failure_history if isinstance(execution.failure_history, list) else []
        history.append(_failure_entry(
            'recovery_requeue',
            'worker_abandoned' if reason == 'stale_running' else 'dispatch_abandoned',
            'Execution was recovered after a worker, heartbeat, or dispatch was lost.',
            attempt=execution.attempt_count,
            reason=reason,
        ))

        with transaction.atomic():
            changed = query.update(
                status='queued',
                worker_token='',
                started_at=None,
                last_heartbeat_at=None,
                next_retry_at=None,
                dispatch_failed=False,
                failure_history=history[-20:],
            )
            if changed:
                invalidate_failed_action_leases(
                    execution_id,
                    expected_worker_token=execution.worker_token,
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
        _write(
            f'Requeued {len(recovered)} execution(s).',
            getattr(style, 'SUCCESS', None),
        )
        _write('Execution ids: ' + ', '.join(str(pk) for pk in recovered))
    if reviewed:
        _write(
            f'Marked {len(reviewed)} execution(s) as needs-review.',
            getattr(style, 'WARNING', None),
        )
        _write('Execution ids: ' + ', '.join(str(pk) for pk in reviewed))
        logger.warning(
            'Stale execution recovery marked %s execution(s) for review: %s',
            len(reviewed), reviewed,
        )
    if failed:
        _write(
            f'{len(failed)} execution(s) could not be dispatched.',
            getattr(style, 'ERROR', None),
        )
        for execution_id, error in failed:
            _write(f'  {execution_id}: {error}')
        logger.error(
            'Stale execution recovery could not dispatch %s execution(s): %s',
            len(failed), failed,
        )

    summary = {
        'dry_run': False,
        'candidates': len(candidates),
        'requeued': recovered,
        'reviewed': reviewed,
        'dispatch_failed': failed,
    }
    logger.info(
        'Stale execution recovery completed: candidates=%s requeued=%s reviewed=%s dispatch_failed=%s.',
        len(candidates), len(recovered), len(reviewed), len(failed),
    )
    return summary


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

    def handle(self, *args, **options):
        # Django's BaseCommand.execute writes a handler's return value to stdout,
        # so this must stay None. The scheduled task calls run_recovery() directly
        # when it needs the structured summary.
        run_recovery(
            dry_run=options['dry_run'],
            limit=options['limit'],
            stdout=self.stdout,
            style=self.style,
        )
