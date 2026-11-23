"""Staff-only internal RPA operations console.

The main dashboard and the ``internal_*`` pages are powered exclusively by real
``automation.AutomationExecution`` records with ``execution_context='internal'``.

The original simulated ``WorkflowRun`` pages remain available under the
``legacy_*`` views/URLs and are labelled as historical simulation data. They
never contribute to operational KPIs.
"""
from __future__ import annotations

import csv
import time
import random

from django.contrib import messages
from django.contrib.auth.decorators import login_required, user_passes_test
from django.core.paginator import Paginator
from django.http import HttpResponse, JsonResponse
from django.shortcuts import get_object_or_404, redirect, render
from django.views.decorators.cache import never_cache
from django.views.decorators.http import require_POST

from automation.execution.engine import BillingRequired, QuotaExceeded
from automation.execution.errors import ExecutionRejected
from automation.forms import InternalExecutionForm
from automation.models import AutomationExecution
from automation.operations import (
    action_state_history,
    apply_execution_filters,
    browser_allowlist_for,
    compute_dashboard_metrics,
    execution_duration,
    filter_choices,
    internal_execution_queryset,
    internal_workflow_queryset,
    recent_activity,
    recent_failures,
    recent_needs_review,
    recent_stuck,
    safe_failure_reason,
    safe_logs,
    safe_result,
    step_history,
    version_uses_browser_actions,
    visible_artifacts,
    workflow_work_items,
)
from automation.services import (
    RETRYABLE_FAILURE_CODES,
    SIDE_EFFECT_CONFIRMATION,
    retry_blockers,
    retry_internal_execution,
    retry_risk,
)
from workload.permissions import is_global_manager

from .models import RPAWorkflow, WorkflowRun, WorkflowStep


# Historical simulation data is internal-only. Reuse the platform's global
# operator convention instead of a separate role system.
internal_rpa_required = user_passes_test(
    is_global_manager,
    login_url='home:home',
)

PAGE_SIZE = 25


def _safe_csv_cell(value) -> str:
    """Avoid spreadsheet formula execution from operator-visible data."""
    text = '' if value is None else str(value)
    if text[:1] in ('=', '+', '-', '@'):
        return "'" + text
    return text


# ===========================================================================
# REAL INTERNAL RPA OPERATIONS CONSOLE
# ===========================================================================

@login_required
@internal_rpa_required
@never_cache
def dashboard(request):
    """Operations overview calculated from real internal execution records."""
    executions = internal_execution_queryset()
    filtered, active_filters = apply_execution_filters(executions, request.GET)
    metrics = compute_dashboard_metrics(filtered)

    context = {
        'internal_workflow_count': internal_workflow_queryset().count(),
        'metrics': metrics,
        'recent_executions': recent_activity(filtered),
        'recent_failures': recent_failures(filtered),
        'recent_needs_review': recent_needs_review(filtered),
        'recent_stuck': recent_stuck(filtered),
        'active_filters': active_filters,
        'filter_choices': filter_choices(),
        'legacy_workflow_count': RPAWorkflow.objects.count(),
        'legacy_run_count': WorkflowRun.objects.count(),
    }
    return render(request, 'rpa_dashboard/dashboard.html', context)


@login_required
@internal_rpa_required
@never_cache
def internal_workflow_list(request):
    workflows = list(internal_workflow_queryset())
    return render(request, 'rpa_dashboard/internal_workflow_list.html', {
        'workflows': workflows,
    })


@login_required
@internal_rpa_required
@never_cache
def internal_workflow_detail(request, pk):
    workflow = get_object_or_404(internal_workflow_queryset(), pk=pk)
    versions = workflow.versions.select_related('created_by', 'approved_by').order_by('-version_number')
    executions = (
        internal_execution_queryset()
        .filter(workflow=workflow)
        .order_by('-created_at')[:20]
    )
    return render(request, 'rpa_dashboard/internal_workflow_detail.html', {
        'workflow': workflow,
        'versions': versions,
        'executions': executions,
        'browser_allowlist': browser_allowlist_for(workflow.customer),
        'work_items': workflow_work_items(workflow),
        'browser_actions': any(version_uses_browser_actions(v) for v in versions),
    })


@login_required
@internal_rpa_required
@never_cache
def internal_execution_list(request):
    executions, active_filters = apply_execution_filters(
        internal_execution_queryset(),
        request.GET,
    )
    executions = executions.order_by('-created_at')
    page = Paginator(executions, PAGE_SIZE).get_page(request.GET.get('page'))
    return render(request, 'rpa_dashboard/internal_execution_list.html', {
        'page_obj': page,
        'executions': page.object_list,
        'active_filters': active_filters,
        'filter_choices': filter_choices(),
    })


@login_required
@internal_rpa_required
@never_cache
def internal_execution_detail(request, pk):
    execution = get_object_or_404(internal_execution_queryset(), pk=pk)
    return render(request, 'rpa_dashboard/internal_execution_detail.html', {
        'execution': execution,
        'result': safe_result(execution),
        'steps': step_history(execution),
        'logs': safe_logs(execution),
        'artifacts': visible_artifacts(execution),
        'failure_reason': safe_failure_reason(execution),
        'duration': execution_duration(execution),
        'action_states': action_state_history(execution),
        'retry_blocked_reason': retry_blockers(execution),
        'retry_risk': retry_risk(execution),
        'retry_confirmation_text': SIDE_EFFECT_CONFIRMATION,
        'retry_codes': sorted(RETRYABLE_FAILURE_CODES),
    })


@login_required
@internal_rpa_required
@never_cache
def internal_execution_start(request):
    """Create a real internal execution. All mutations are POST + CSRF."""
    if request.method == 'POST':
        form = InternalExecutionForm(request.POST)
        if form.is_valid():
            workflow = form.cleaned_data['workflow']
            if not workflow.managed_internally:
                form.add_error('workflow', 'Only internal RPA workflows can be run here.')
            else:
                client = form.cleaned_data.get('client') or workflow.customer
                if client.pk != workflow.customer_id:
                    form.add_error('client', 'Client must match the selected workflow.')
                else:
                    try:
                        execution, created = _enqueue_internal(
                            request,
                            workflow,
                            client,
                            form,
                        )
                    except (BillingRequired, QuotaExceeded, ExecutionRejected) as exc:
                        form.add_error(None, str(exc))
                    else:
                        messages.success(
                            request,
                            f'Execution #{execution.pk} queued.' if created
                            else f'Execution #{execution.pk} already exists.',
                        )
                        return redirect('rpa_dashboard:internal_execution_detail', pk=execution.pk)
    else:
        form = InternalExecutionForm()

    form.fields['workflow'].queryset = internal_workflow_queryset().filter(status='active')
    return render(request, 'rpa_dashboard/internal_execution_form.html', {'form': form})


def _enqueue_internal(request, workflow, client, form):
    from automation.execution.engine import enqueue_workflow_execution

    return enqueue_workflow_execution(
        workflow,
        context=AutomationExecution.CONTEXT_INTERNAL,
        client=client,
        requested_by=request.user,
        operator=form.cleaned_data['operator'],
        payload=form.cleaned_data.get('payload') or {},
        execution_key=(request.POST.get('idempotency_key') or '').strip() or None,
    )


@login_required
@internal_rpa_required
@require_POST
@never_cache
def internal_execution_retry(request, pk):
    """Resume an eligible failed execution using the existing engine."""
    execution = get_object_or_404(internal_execution_queryset(), pk=pk)
    try:
        retry_internal_execution(
            execution=execution,
            requested_by=request.user,
            confirmation=request.POST.get('side_effect_confirmation', ''),
        )
        messages.success(request, f'Execution #{execution.pk} was queued for retry.')
    except ExecutionRejected as exc:
        messages.error(request, str(exc))
    return redirect('rpa_dashboard:internal_execution_detail', pk=pk)


@login_required
@internal_rpa_required
@never_cache
def export_executions_csv(request):
    """Redacted CSV export of internal executions (read-only, staff-only)."""
    executions, _ = apply_execution_filters(internal_execution_queryset(), request.GET)
    response = HttpResponse(content_type='text/csv; charset=utf-8')
    response['Content-Disposition'] = 'attachment; filename="internal_executions.csv"'
    writer = csv.writer(response)
    writer.writerow([
        'Execution ID', 'Workflow', 'Client', 'Operator', 'Work Item',
        'Status', 'Created', 'Started', 'Finished', 'Duration (s)',
        'Attempts', 'Failure code', 'Failure reason',
    ])
    for execution in executions.order_by('-created_at').iterator():
        writer.writerow([
            _safe_csv_cell(execution.pk),
            _safe_csv_cell(execution.workflow.title),
            _safe_csv_cell(execution.client.name if execution.client_id else ''),
            _safe_csv_cell(execution.operator.get_username() if execution.operator_id else ''),
            _safe_csv_cell(execution.work_item.title if execution.work_item_id else ''),
            _safe_csv_cell(execution.status),
            _safe_csv_cell(execution.created_at),
            _safe_csv_cell(execution.started_at),
            _safe_csv_cell(execution.completed_at),
            _safe_csv_cell(execution_duration(execution)),
            _safe_csv_cell(execution.attempt_count),
            _safe_csv_cell(execution.failure_code),
            _safe_csv_cell(safe_failure_reason(execution)),
        ])
    return response


# ===========================================================================
# LEGACY SIMULATED RECORDS (preserved URLs, clearly separated)
# ===========================================================================

@login_required
@internal_rpa_required
@never_cache
def legacy_dashboard(request):
    workflows = RPAWorkflow.objects.order_by('wf_id')
    return render(request, 'rpa_dashboard/legacy_dashboard.html', {
        'legacy_workflows': workflows,
        'legacy_run_count': WorkflowRun.objects.count(),
    })


@login_required
@internal_rpa_required
@never_cache
def workflow_detail(request, wf_id):
    """Historical simulated workflow detail (never a real execution)."""
    workflow = get_object_or_404(RPAWorkflow, wf_id=wf_id)
    runs = WorkflowRun.objects.filter(workflow=workflow).order_by('-started_at')
    return render(request, 'rpa_dashboard/workflow_detail.html', {
        'workflow': workflow,
        'runs': runs,
        'recent_runs': runs[:10],
    })


@login_required
@internal_rpa_required
@never_cache
def start_workflow_run(request, wf_id):
    """Legacy simulation runner. Kept for backward compatibility only."""
    if request.method != 'POST':
        return JsonResponse({'status': 'invalid_method', 'message': 'POST request required.'}, status=405)

    workflow = get_object_or_404(RPAWorkflow, wf_id=wf_id)
    run = WorkflowRun.objects.create(
        workflow=workflow,
        status='PENDING',
        triggered_by=request.user,
        progress=0,
    )
    for index, step_name in enumerate(workflow.step_definitions or []):
        WorkflowStep.objects.create(
            run=run,
            step_id=f'{index + 1:02d}',
            name=step_name,
            status='PENDING',
        )

    try:
        from .tasks import execute_workflow_task

        execute_workflow_task(run.id)
    except Exception as exc:
        run.status = 'FAILURE'
        run.save(update_fields=['status'])
        return JsonResponse({
            'simulation': True,
            'status': 'error',
            'run_id': run.id,
            'message': 'Legacy simulation failed.',
            'error_type': type(exc).__name__,
        }, status=500)

    run.refresh_from_db()
    return JsonResponse({
        'simulation': True,
        'status': 'success',
        'run_id': run.id,
        'run_status': run.status,
        'message': 'Legacy simulated workflow executed. This is NOT a real automation execution.',
        'steps': [
            {
                'id': step.pk,
                'step_id': step.step_id,
                'name': step.name,
                'status': step.status,
                'duration_ms': getattr(step, 'duration_ms', None),
            }
            for step in run.steps.all()
        ],
    })


@login_required
@internal_rpa_required
@never_cache
def run_step_api(request, step_id):
    """Legacy simulated step runner. Historical PASS/FAIL rows are immutable."""
    if request.method != 'POST':
        return JsonResponse({'status': 'error', 'message': 'Invalid method'}, status=405)

    step = get_object_or_404(WorkflowStep, id=step_id)
    if step.status != 'PENDING':
        return JsonResponse(
            {'status': 'error', 'message': 'Only pending steps can be mutated.'},
            status=409,
        )

    started = time.perf_counter()
    time.sleep(random.uniform(0.5, 1.5))
    step.status = 'PASS' if random.random() > 0.1 else 'FAIL'
    duration_ms = round((time.perf_counter() - started) * 1000)
    step.duration_ms = duration_ms
    step.save(update_fields=['status', 'duration_ms'])

    return JsonResponse({
        'simulation': True,
        'status': 'success',
        'step_status': step.status,
        'duration_ms': duration_ms,
    })


@login_required
@internal_rpa_required
@never_cache
def export_run_csv(request, run_id):
    """Legacy simulated-run CSV export, labelled as simulation."""
    run = get_object_or_404(WorkflowRun, id=run_id)
    response = HttpResponse(content_type='text/csv; charset=utf-8')
    response['Content-Disposition'] = f'attachment; filename="legacy_run_{run.id}.csv"'
    writer = csv.writer(response)
    writer.writerow(['HISTORICAL SIMULATED RPA RUN - NOT A REAL EXECUTION'])
    writer.writerow([])
    for label, value in (
        ('Run ID', run.id),
        ('Workflow', str(run.workflow)),
        ('Status', run.status),
        ('Triggered By', str(run.triggered_by) if run.triggered_by else 'N/A'),
        ('Duration (ms)', run.duration_ms),
    ):
        writer.writerow([label, _safe_csv_cell(value)])
    writer.writerow([])
    writer.writerow(['Step ID', 'Name', 'Status', 'Duration (ms)'])
    for step in run.steps.all():
        writer.writerow([
            _safe_csv_cell(step.step_id),
            _safe_csv_cell(step.name),
            _safe_csv_cell(step.status),
            _safe_csv_cell(step.duration_ms),
        ])
    return response


@login_required
@internal_rpa_required
@never_cache
def export_run_pdf(request, run_id):
    """Legacy simulated-run PDF export, labelled as simulation."""
    try:
        from reportlab.lib import colors
        from reportlab.lib.pagesizes import A4
        from reportlab.lib.styles import getSampleStyleSheet
        from reportlab.platypus import Paragraph, SimpleDocTemplate, Spacer, Table, TableStyle
    except ImportError as exc:
        return HttpResponse(f'PDF generation not available: {exc}', status=501)

    run = get_object_or_404(WorkflowRun, id=run_id)
    from io import BytesIO

    buffer = BytesIO()
    doc = SimpleDocTemplate(buffer, pagesize=A4)
    styles = getSampleStyleSheet()
    elements = [
        Paragraph('Historical Simulated RPA Run (NOT a real execution)', styles['Title']),
        Spacer(1, 12),
        Table(
            [
                ['Run ID', str(run.id)],
                ['Workflow', str(run.workflow)],
                ['Status', str(run.status)],
                ['Triggered By', str(run.triggered_by) if run.triggered_by else 'N/A'],
            ],
            colWidths=[120, 360],
        ),
        Spacer(1, 18),
        Paragraph('Simulated steps', styles['Heading2']),
        Table(
            [['Step', 'Name', 'Status']] + [
                [str(step.step_id), str(step.name), str(step.status)]
                for step in run.steps.all()
            ],
            colWidths=[80, 280, 120],
        ),
    ]
    elements[2].setStyle(TableStyle([
        ('GRID', (0, 0), (-1, -1), 0.4, colors.HexColor('#CBD5E1')),
    ]))
    elements[5].setStyle(TableStyle([
        ('GRID', (0, 0), (-1, -1), 0.4, colors.HexColor('#CBD5E1')),
    ]))
    try:
        doc.build(elements)
        pdf = buffer.getvalue()
    finally:
        buffer.close()

    response = HttpResponse(pdf, content_type='application/pdf')
    response['Content-Disposition'] = f'attachment; filename="legacy_rpa_run_{run.id}.pdf"'
    return response
