from __future__ import annotations

import json
import logging

from django.conf import settings
from django.contrib import messages
from django.contrib.auth.decorators import login_required
from django.core.exceptions import PermissionDenied
from django.db.models import Q
from django.http import HttpResponse, JsonResponse
from django.shortcuts import get_object_or_404, redirect, render
from django.urls import reverse
from django.views.decorators.csrf import csrf_exempt
from django.views.decorators.http import require_GET, require_POST

from crm.models import Customer

from .access import (
    can_approve,
    can_manage,
    rpa_approve_required,
    rpa_manage_required,
    rpa_operate_required,
    rpa_view_required,
)
from .billing.base import BillingError, WebhookVerificationError
from .billing.service import process_webhook, start_checkout
from .execution.engine import (
    BillingRequired,
    QuotaExceeded,
    enqueue_workflow_execution,
    quota_status,
)
from .execution.errors import ExecutionRejected
from .forms import (
    AutomationRequestForm,
    InternalExecutionForm,
    InternalWorkflowCreateForm,
    InternalWorkflowForm,
    WorkflowVersionForm,
)
from .intake import (
    IntakeError,
    convert_chat_lead,
    convert_consultation,
    ensure_draft_workflow,
    pending_chat_leads,
    pending_consultations,
)
from .models import (
    AutomationExecution,
    AutomationRequest,
    AutomationWorkflow,
    BillingEvent,
    Plan,
    Subscription,
    WorkflowVersion,
)
from .operations import (
    apply_execution_filters,
    execution_duration,
    filter_choices,
    safe_failure_reason,
    safe_logs,
    safe_result,
    step_history,
    visible_artifacts,
)
from .security.redaction import customer_safe_mapping, customer_safe_text
from .services import (
    SIDE_EFFECT_CONFIRMATION,
    retry_blockers,
    retry_risk,
)

logger = logging.getLogger('automation')


def _customer_for_user(user):
    return Customer.objects.filter(user=user).first()


def _customer_qs_for_user(user):
    return Customer.objects.filter(user=user)


def _customer_workflows(user):
    """Workflow queryset exposed to customers (never internal RPA workflows)."""
    return AutomationWorkflow.objects.filter(
        customer__user=user,
        managed_internally=False,
    )


def _client_report_enabled() -> bool:
    return bool(getattr(settings, 'AUTOMATION_CLIENT_REPORTS_ENABLED', False))


def _client_execution_qs(user):
    """Execution reports a customer may see.

    Ownership is enforced in the queryset via both the workflow's customer and
    the explicit execution client. Internal RPA reports are hidden unless client
    reporting is explicitly enabled.
    """
    queryset = AutomationExecution.objects.select_related(
        'workflow', 'client', 'workflow_version',
    ).filter(
        Q(workflow__customer__user=user) | Q(client__user=user)
    )
    if not _client_report_enabled():
        queryset = queryset.exclude(
            execution_context=AutomationExecution.CONTEXT_INTERNAL,
        )
    return queryset


def _wants_json(request) -> bool:
    return 'application/json' in (request.headers.get('Accept') or '') or (
        request.content_type or ''
    ).startswith('application/json')


def _json_error(message: str, *, status: int, code: str):
    return JsonResponse({'ok': False, 'error': message, 'code': code}, status=status)


def _execution_response(execution: AutomationExecution, *, created: bool):
    return JsonResponse({
        'ok': True,
        'created': created,
        'execution': {
            'id': execution.pk,
            'status': execution.status,
            'execution_key': execution.execution_key,
            'attempt_count': execution.attempt_count,
            'usage_count': execution.usage_count,
        },
    }, status=202 if created else 200)


@login_required
def automation_overview(request):
    customer = _customer_for_user(request.user)
    plans = [
        {'name': 'Essential', 'price': '$29/mo', 'limit': '3 workflows / 1k actions'},
        {'name': 'Business', 'price': '$79/mo', 'limit': '10 workflows / 10k actions'},
        {'name': 'Pro', 'price': '$199/mo', 'limit': '25 workflows / 30k actions'},
    ]
    subscription = (
        Subscription.objects.filter(customer=customer).order_by('-created_at').first()
        if customer else None
    )
    context = {
        'customer': customer,
        'plans': plans,
        'subscription': subscription,
        'quota': quota_status(subscription) if subscription else None,
        'request_count': AutomationRequest.objects.filter(customer__user=request.user).count(),
        'workflow_count': _customer_workflows(request.user).count(),
    }
    return render(request, 'automation/overview.html', context)


@login_required
def automation_request_form(request):
    customer = get_object_or_404(_customer_qs_for_user(request.user), user=request.user)
    if request.method == 'POST':
        form = AutomationRequestForm(request.POST)
        if form.is_valid():
            obj = form.save(customer=customer, requested_by=request.user)
            messages.success(request, 'Your automation request has been submitted for review.')
            return redirect('automation:request_detail', pk=obj.pk)
    else:
        form = AutomationRequestForm()
    return render(request, 'automation/request_form.html', {'form': form, 'customer': customer})


@login_required
def request_detail(request, pk):
    obj = get_object_or_404(AutomationRequest, pk=pk, customer__user=request.user)
    return render(request, 'automation/request_detail.html', {'request': obj})


@login_required
def my_automations(request):
    workflows = _customer_workflows(request.user).select_related('request')
    return render(request, 'automation/my_automations.html', {'workflows': workflows})


@login_required
def automation_detail(request, pk):
    workflow = get_object_or_404(_customer_workflows(request.user), pk=pk)
    executions = list(
        _client_execution_qs(request.user)
        .filter(workflow=workflow)
        .order_by('-created_at')[:10]
    )
    # Never render a raw engine/driver error to a customer: strip secrets,
    # tracebacks, server paths and private hosts first.
    for execution in executions:
        execution.customer_error = customer_safe_text(execution.error_message)
    subscription = (
        Subscription.objects.filter(customer=workflow.customer).order_by('-created_at').first()
    )
    return render(request, 'automation/automation_detail.html', {
        'workflow': workflow,
        'executions': executions,
        'subscription': subscription,
        'quota': quota_status(subscription) if subscription else None,
    })


@login_required
@require_POST
def workflow_trigger(request, pk):
    """Trigger an owned, active workflow.

    The customer scope is applied in the queryset, not after loading the object,
    so another tenant's workflow is indistinguishable from a missing one.
    """
    workflow = get_object_or_404(_customer_workflows(request.user), pk=pk)

    payload = {}
    idempotency_key = request.headers.get('Idempotency-Key') or request.POST.get('idempotency_key')
    if (request.content_type or '').startswith('application/json'):
        if len(request.body) > int(getattr(settings, 'AUTOMATION_MAX_PAYLOAD_BYTES', 65536)):
            return _json_error('Payload is too large.', status=413, code='invalid_payload')
        try:
            payload = json.loads(request.body or b'{}')
        except (TypeError, ValueError):
            return _json_error('Invalid JSON payload.', status=400, code='invalid_payload')
        if not isinstance(payload, dict):
            return _json_error('Payload must be a JSON object.', status=400, code='invalid_payload')
    elif request.POST.get('payload'):
        try:
            payload = json.loads(request.POST['payload'])
        except (TypeError, ValueError):
            return _json_error('Invalid JSON payload.', status=400, code='invalid_payload')

    try:
        execution, created = enqueue_workflow_execution(
            workflow,
            trigger='manual',
            payload=payload,
            execution_key=idempotency_key,
            context=AutomationExecution.CONTEXT_CUSTOMER,
        )
    except QuotaExceeded as exc:
        if _wants_json(request):
            return _json_error(str(exc), status=429, code=exc.code)
        messages.error(request, str(exc))
        return redirect('automation:automation_detail', pk=workflow.pk)
    except BillingRequired as exc:
        if _wants_json(request):
            return _json_error(str(exc), status=402, code=exc.code)
        messages.error(request, str(exc))
        return redirect('automation:automation_detail', pk=workflow.pk)
    except ExecutionRejected as exc:
        if _wants_json(request):
            return _json_error(str(exc), status=409 if exc.code == 'execution_key_conflict' else 400, code=exc.code)
        messages.error(request, str(exc))
        return redirect('automation:automation_detail', pk=workflow.pk)

    if _wants_json(request):
        return _execution_response(execution, created=created)
    messages.success(request, f'Execution #{execution.pk} queued.' if created else f'Execution #{execution.pk} already exists.')
    return redirect('automation:automation_detail', pk=workflow.pk)


@login_required
@require_GET
def execution_status(request, pk):
    execution = get_object_or_404(_client_execution_qs(request.user), pk=pk)
    logs = execution.logs.order_by('created_at')[:200]
    return JsonResponse({
        'id': execution.pk,
        'workflow_id': execution.workflow_id,
        'status': execution.status,
        'attempt_count': execution.attempt_count,
        'failure_code': execution.failure_code,
        'error_message': customer_safe_text(execution.error_message),
        'next_retry_at': execution.next_retry_at.isoformat() if execution.next_retry_at else None,
        'started_at': execution.started_at.isoformat() if execution.started_at else None,
        'completed_at': execution.completed_at.isoformat() if execution.completed_at else None,
        'logs': [
            {
                'level': log.level,
                # Legacy/pre-redaction rows may still hold raw secrets, so apply
                # the same recursive redaction used by the staff operations view.
                'message': customer_safe_text(log.message),
                'payload': customer_safe_mapping(log.payload),
                'created_at': log.created_at.isoformat(),
            }
            for log in logs
        ],
    })


@login_required
def billing_dashboard(request):
    customer = get_object_or_404(_customer_qs_for_user(request.user), user=request.user)
    subscription = Subscription.objects.filter(customer=customer).order_by('-created_at').first()
    events = BillingEvent.objects.filter(subscription__customer=customer).order_by('-created_at')[:10]
    plans = Plan.objects.filter(is_active=True).order_by('price')
    return render(request, 'automation/billing_dashboard.html', {
        'customer': customer,
        'subscription': subscription,
        'quota': quota_status(subscription) if subscription else None,
        'events': events,
        'plans': plans,
    })


@login_required
@require_POST
def billing_checkout(request):
    customer = get_object_or_404(_customer_qs_for_user(request.user), user=request.user)
    plan_id = request.POST.get('plan_id')
    if not plan_id and (request.content_type or '').startswith('application/json'):
        try:
            plan_id = (json.loads(request.body or b'{}') or {}).get('plan_id')
        except (TypeError, ValueError):
            return _json_error('Invalid JSON payload.', status=400, code='invalid_payload')
    if not plan_id:
        return _json_error('plan_id is required.', status=400, code='invalid_plan')

    plan = get_object_or_404(Plan, pk=plan_id, is_active=True)
    site_url = (getattr(settings, 'SITE_URL', '') or '').rstrip('/')
    try:
        session = start_checkout(
            customer=customer,
            plan=plan,
            success_url=f'{site_url}{reverse("automation:billing_success")}',
            cancel_url=f'{site_url}{reverse("automation:billing_cancel")}',
        )
    except BillingError as exc:
        return _json_error(str(exc), status=400, code=exc.code)

    return JsonResponse({'ok': True, 'checkout_url': session.url, 'session_id': session.session_id})


@login_required
def billing_success(request):
    """Redirect landing page. Deliberately does not activate access."""
    customer = _customer_for_user(request.user)
    subscription = (
        Subscription.objects.filter(customer=customer).order_by('-created_at').first()
        if customer else None
    )
    return render(request, 'automation/billing_success.html', {
        'subscription': subscription,
        'quota': quota_status(subscription) if subscription else None,
    })


@login_required
def billing_cancel(request):
    messages.info(request, 'Checkout was cancelled. No subscription change was made.')
    return redirect('automation:billing_dashboard')


@csrf_exempt
@require_POST
def stripe_webhook(request):
    """Signature-verified, idempotent Stripe webhook for automation billing."""
    max_body = int(getattr(settings, 'AUTOMATION_WEBHOOK_MAX_BODY_BYTES', 1048576))
    if len(request.body) > max_body:
        return HttpResponse(status=413)
    try:
        result = process_webhook(
            request.body,
            request.META.get('HTTP_STRIPE_SIGNATURE'),
            provider='stripe',
        )
    except WebhookVerificationError:
        logger.warning('Rejected Stripe automation webhook: signature verification failed.')
        return HttpResponse(status=400)
    except BillingError:
        logger.warning('Stripe automation webhook could not be applied; provider should retry.')
        return HttpResponse(status=500)
    except Exception:
        logger.exception('Unexpected Stripe automation webhook failure.')
        return HttpResponse(status=500)
    logger.info('Stripe automation webhook processed: %s', result)
    return HttpResponse(status=200)


@login_required
@rpa_approve_required
def admin_queue(request):
    requests = AutomationRequest.objects.select_related('customer', 'requested_by').order_by('-created_at')
    return render(request, 'automation/admin_queue.html', {
        'requests': requests,
        'consultations': pending_consultations(),
        'chat_leads': pending_chat_leads(),
        'can_approve': can_approve(request.user),
        'can_manage': can_manage(request.user),
    })


@login_required
@rpa_approve_required
@require_POST
def intake_convert_consultation(request, pk):
    from home.models import RPAConsultationRequest

    consultation = get_object_or_404(RPAConsultationRequest, pk=pk)
    try:
        automation_request, created = convert_consultation(
            consultation,
            actor=request.user,
            email=(request.POST.get('email') or '').strip() or None,
        )
    except IntakeError as exc:
        messages.error(request, str(exc))
    else:
        messages.success(
            request,
            f'Consultation {consultation.reference} converted to request '
            f'#{automation_request.pk}.' if created else
            f'Consultation {consultation.reference} was already converted.',
        )
    return redirect('automation:admin_queue')


@login_required
@rpa_approve_required
@require_POST
def intake_convert_chat_lead(request, pk):
    from chatbot.models import ChatLead

    lead = get_object_or_404(ChatLead, pk=pk)
    try:
        automation_request, created = convert_chat_lead(
            lead,
            actor=request.user,
            email=(request.POST.get('email') or '').strip() or None,
        )
    except IntakeError as exc:
        messages.error(request, str(exc))
    else:
        messages.success(
            request,
            f'Chat lead #{lead.pk} converted to request #{automation_request.pk}.'
            if created else f'Chat lead #{lead.pk} was already converted.',
        )
    return redirect('automation:admin_queue')


@login_required
@rpa_manage_required
@require_POST
def request_create_workflow(request, pk):
    automation_request = get_object_or_404(AutomationRequest, pk=pk)
    workflow, created = ensure_draft_workflow(automation_request, actor=request.user)
    if created:
        messages.success(
            request,
            f'Draft workflow #{workflow.pk} created. Configure version v1 and '
            f'approve it before execution.',
        )
    else:
        messages.info(request, f'A workflow already exists for this request (#{workflow.pk}).')
    return redirect('automation:admin_queue')


@login_required
@rpa_approve_required
@require_POST
def approve_request(request, pk):
    automation_request = get_object_or_404(AutomationRequest, pk=pk)
    automation_request.approve(request.user)
    automation_request.log_event('request_approved', actor=request.user)

    workflow = automation_request.workflows.filter(customer=automation_request.customer).first()
    if workflow is None:
        workflow, _created = ensure_draft_workflow(automation_request, actor=request.user)
        messages.success(
            request,
            f'Automation request approved. Draft workflow #{workflow.pk} created; '
            f'configure and approve a version before execution.',
        )
    else:
        workflow.status = 'approved'
        workflow.approved_by = request.user
        workflow.save(update_fields=['status', 'approved_by', 'updated_at'])
        messages.success(request, 'Automation request approved.')
    return redirect('automation:admin_queue')


@login_required
def record_execution(request, pk):
    workflow = get_object_or_404(_customer_workflows(request.user), pk=pk)
    execs = _client_execution_qs(request.user).filter(workflow=workflow).order_by('-created_at')[:5]
    return render(request, 'automation/execution_history.html', {'workflow': workflow, 'executions': execs})


# ===========================================================================
# Internal RPA (staff-only)
# ===========================================================================

@login_required
@rpa_view_required
def internal_dashboard(request):
    workflows = (
        AutomationWorkflow.objects
        .filter(managed_internally=True)
        .select_related('customer')
        .order_by('title')
    )
    executions = (
        AutomationExecution.objects
        .filter(execution_context=AutomationExecution.CONTEXT_INTERNAL)
        .select_related('workflow', 'client', 'operator')
        .order_by('-created_at')[:25]
    )
    return render(request, 'automation/internal/dashboard.html', {
        'workflows': workflows,
        'executions': executions,
    })


@login_required
@rpa_manage_required
def internal_workflow_create(request):
    if request.method == 'POST':
        form = InternalWorkflowCreateForm(request.POST)
        if form.is_valid():
            workflow = form.save(commit=False)
            workflow.created_by = request.user
            workflow.save()
            WorkflowVersion.objects.create(
                workflow=workflow,
                version_number=1,
                config=form.cleaned_data['initial_config'],
                change_log=form.cleaned_data.get('change_log', 'Initial version.'),
                created_by=request.user,
            )
            messages.success(request, 'Workflow created. Approve v1 before execution.')
            return redirect('automation:internal_workflow_detail', pk=workflow.pk)
    else:
        form = InternalWorkflowCreateForm(initial={'managed_internally': True})
    return render(request, 'automation/internal/workflow_form.html', {
        'form': form,
        'title': 'Create internal workflow',
    })


@login_required
@rpa_view_required
def internal_workflow_detail(request, pk):
    workflow = get_object_or_404(
        AutomationWorkflow.objects.filter(managed_internally=True).select_related('customer'),
        pk=pk,
    )
    versions = workflow.versions.select_related('created_by', 'approved_by').order_by('-version_number')
    executions = (
        workflow.executions
        .filter(execution_context=AutomationExecution.CONTEXT_INTERNAL)
        .select_related('client', 'operator')
        .order_by('-created_at')[:20]
    )
    return render(request, 'automation/internal/workflow_detail.html', {
        'workflow': workflow,
        'versions': versions,
        'executions': executions,
    })


@login_required
@rpa_manage_required
def internal_workflow_edit(request, pk):
    workflow = get_object_or_404(AutomationWorkflow, pk=pk, managed_internally=True)
    if request.method == 'POST':
        form = InternalWorkflowForm(request.POST, instance=workflow)
        if form.is_valid():
            form.save()
            messages.success(request, 'Workflow details saved.')
            return redirect('automation:internal_workflow_detail', pk=workflow.pk)
    else:
        form = InternalWorkflowForm(instance=workflow)
    return render(request, 'automation/internal/workflow_form.html', {
        'form': form,
        'workflow': workflow,
        'title': 'Edit internal workflow',
    })


@login_required
@rpa_manage_required
def internal_version_create(request, pk):
    workflow = get_object_or_404(AutomationWorkflow, pk=pk, managed_internally=True)
    if request.method == 'POST':
        form = WorkflowVersionForm(request.POST, workflow=workflow)
        if form.is_valid():
            version = form.save(created_by=request.user)
            messages.success(request, f'Version v{version.version_number} saved as unapproved.')
            return redirect('automation:internal_workflow_detail', pk=workflow.pk)
    else:
        latest = workflow.versions.order_by('-version_number').first()
        form = WorkflowVersionForm(
            workflow=workflow,
            initial={'config': latest.config if latest else {}},
        )
    return render(request, 'automation/internal/version_form.html', {
        'form': form,
        'workflow': workflow,
    })


@login_required
@rpa_approve_required
@require_POST
def internal_version_approve(request, pk):
    version = get_object_or_404(
        WorkflowVersion,
        pk=pk,
        workflow__managed_internally=True,
    )
    if not version.approved:
        version.approved = True
        version.approved_by = request.user
        version.save(update_fields=['approved', 'approved_by'])
        messages.success(request, f'Version v{version.version_number} approved.')
    return redirect('automation:internal_workflow_detail', pk=version.workflow_id)


@login_required
@rpa_operate_required
def internal_execution_create(request):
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
                        execution, created = enqueue_workflow_execution(
                            workflow,
                            context=AutomationExecution.CONTEXT_INTERNAL,
                            client=client,
                            requested_by=request.user,
                            operator=form.cleaned_data['operator'],
                            payload=form.cleaned_data.get('payload') or {},
                            execution_key=(request.POST.get('idempotency_key') or '').strip() or None,
                        )
                    except (BillingRequired, QuotaExceeded, ExecutionRejected) as exc:
                        form.add_error(None, str(exc))
                    else:
                        messages.success(
                            request,
                            f'Execution #{execution.pk} queued.' if created
                            else f'Execution #{execution.pk} already exists.',
                        )
                        return redirect('automation:internal_execution_detail', pk=execution.pk)
    else:
        form = InternalExecutionForm()
    form.fields['workflow'].queryset = AutomationWorkflow.objects.filter(
        managed_internally=True,
        status='active',
    ).select_related('customer').order_by('title')
    return render(request, 'automation/internal/execution_form.html', {'form': form})


@login_required
@rpa_view_required
def internal_execution_list(request):
    from .operations import internal_execution_queryset

    executions, active_filters = apply_execution_filters(
        internal_execution_queryset(),
        request.GET,
    )
    return render(request, 'automation/internal/execution_list.html', {
        'executions': executions.order_by('-created_at'),
        'active_filters': active_filters,
        'filter_choices': filter_choices(),
    })


@login_required
@rpa_view_required
def internal_execution_detail(request, pk):
    execution = get_object_or_404(
        AutomationExecution.objects.select_related(
            'workflow', 'client', 'operator', 'requested_by', 'workflow_version',
        ),
        pk=pk,
        execution_context=AutomationExecution.CONTEXT_INTERNAL,
    )
    return render(request, 'automation/internal/execution_detail.html', {
        'execution': execution,
        'result': safe_result(execution),
        'steps': step_history(execution),
        'logs': safe_logs(execution),
        'artifacts': visible_artifacts(execution),
        'failure_reason': safe_failure_reason(execution),
        'duration': execution_duration(execution),
        'retry_blocked_reason': retry_blockers(execution),
        'retry_risk': retry_risk(execution),
        'retry_confirmation_text': SIDE_EFFECT_CONFIRMATION,
    })
