from django.contrib import admin

from .models import ConsentRecord


@admin.register(ConsentRecord)
class ConsentRecordAdmin(admin.ModelAdmin):
    list_display = (
        'consent_id', 'action', 'policy_version',
        'analytics', 'marketing', 'functional',
        'user', 'first_seen_at', 'updated_at', 'expires_at',
    )
    list_filter = ('action', 'policy_version', 'analytics', 'marketing', 'functional')
    search_fields = ('consent_id', 'user__username', 'user__email')
    readonly_fields = (
        'consent_id', 'ip_hash', 'user_agent',
        'first_seen_at', 'updated_at', 'expires_at',
    )
    date_hierarchy = 'updated_at'
    list_select_related = ('user',)
