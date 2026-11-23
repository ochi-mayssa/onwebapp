from django.contrib import admin

from .models import (
    ActionExecution,
    AutomationArtifact,
    AutomationExecution,
    AutomationRequest,
    AutomationWorkflow,
    BillingEvent,
    BrowserDomainAllowlist,
    ExecutionLog,
    IntegrationConnection,
    Plan,
    Subscription,
    UsageRecord,
    WorkflowVersion,
)


@admin.register(AutomationRequest)
class AutomationRequestAdmin(admin.ModelAdmin):
    list_display = ('title', 'customer', 'status', 'is_approved', 'created_at')
    list_filter = ('status', 'is_approved')
    search_fields = ('title', 'customer__name', 'description')


@admin.register(AutomationWorkflow)
class AutomationWorkflowAdmin(admin.ModelAdmin):
    list_display = ('title', 'customer', 'status', 'trigger', 'managed_internally', 'created_at')
    list_filter = ('status', 'trigger', 'managed_internally')
    search_fields = ('title', 'customer__name')


@admin.register(WorkflowVersion)
class WorkflowVersionAdmin(admin.ModelAdmin):
    list_display = ('workflow', 'version_number', 'approved', 'approved_by', 'created_at')
    list_filter = ('approved',)


@admin.register(IntegrationConnection)
class IntegrationConnectionAdmin(admin.ModelAdmin):
    list_display = ('name', 'customer', 'provider', 'status', 'updated_at')
    list_filter = ('provider', 'status')


@admin.register(AutomationExecution)
class AutomationExecutionAdmin(admin.ModelAdmin):
    list_display = (
        'workflow', 'client', 'execution_context', 'workflow_version',
        'status', 'trigger', 'operator', 'attempt_count', 'created_at',
    )
    list_filter = ('status', 'trigger', 'execution_context')


@admin.register(ActionExecution)
class ActionExecutionAdmin(admin.ModelAdmin):
    """Read-mostly visibility into durable action outcomes."""

    list_display = (
        'execution', 'action_index', 'action_type', 'state', 'attempt',
        'failure_classification', 'failure_code', 'updated_at',
    )
    list_filter = ('state', 'action_type', 'failure_classification')
    search_fields = ('execution__execution_key', 'action_key', 'failure_code')
    readonly_fields = ('idempotency_key', 'created_at', 'updated_at')


@admin.register(ExecutionLog)
class ExecutionLogAdmin(admin.ModelAdmin):
    list_display = ('execution', 'level', 'created_at')
    list_filter = ('level',)


@admin.register(BrowserDomainAllowlist)
class BrowserDomainAllowlistAdmin(admin.ModelAdmin):
    list_display = ('hostname', 'customer', 'include_subdomains', 'is_active', 'updated_at')
    list_filter = ('is_active', 'include_subdomains')
    search_fields = ('hostname', 'customer__name', 'notes')
    readonly_fields = ('created_at', 'updated_at')


@admin.register(AutomationArtifact)
class AutomationArtifactAdmin(admin.ModelAdmin):
    list_display = ('id', 'execution', 'customer', 'kind', 'display_name', 'byte_size', 'created_at')
    list_filter = ('kind',)
    search_fields = ('display_name', 'execution__execution_key', 'customer__name')
    # storage_key is an internal pointer; keep it out of editable admin forms.
    exclude = ('storage_key',)
    readonly_fields = ('created_at',)


@admin.register(Plan)
class PlanAdmin(admin.ModelAdmin):
    list_display = ('name', 'price', 'currency', 'max_active_workflows', 'monthly_execution_limit', 'is_active')
    list_filter = ('is_active', 'currency')
    search_fields = ('name', 'slug')


@admin.register(Subscription)
class SubscriptionAdmin(admin.ModelAdmin):
    list_display = ('customer', 'plan', 'status', 'payment_status', 'provider', 'created_at')
    list_filter = ('status', 'payment_status', 'provider')
    search_fields = ('customer__name', 'provider_subscription_id')


@admin.register(UsageRecord)
class UsageRecordAdmin(admin.ModelAdmin):
    list_display = ('subscription', 'metric', 'used_count', 'limit_value', 'recorded_at')
    list_filter = ('metric', 'usage_window')


@admin.register(BillingEvent)
class BillingEventAdmin(admin.ModelAdmin):
    list_display = ('subscription', 'provider', 'event_type', 'processed', 'created_at')
    list_filter = ('provider', 'processed', 'event_type')
