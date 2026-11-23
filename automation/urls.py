from django.urls import path

from . import views

app_name = 'automation'

urlpatterns = [
    path('', views.automation_overview, name='overview'),
    path('request/', views.automation_request_form, name='request_form'),
    path('request/<int:pk>/', views.request_detail, name='request_detail'),
    path('my-automations/', views.my_automations, name='my_automations'),
    path('workflow/<int:pk>/', views.automation_detail, name='automation_detail'),
    path('workflow/<int:pk>/trigger/', views.workflow_trigger, name='workflow_trigger'),
    path('execution/<int:pk>/', views.execution_status, name='execution_status'),
    path('billing/', views.billing_dashboard, name='billing_dashboard'),
    path('billing/checkout/', views.billing_checkout, name='billing_checkout'),
    path('billing/success/', views.billing_success, name='billing_success'),
    path('billing/cancel/', views.billing_cancel, name='billing_cancel'),
    path('billing/webhook/stripe/', views.stripe_webhook, name='stripe_webhook'),
    path('history/<int:pk>/', views.record_execution, name='execution_history'),
    path('admin/queue/', views.admin_queue, name='admin_queue'),
    path('admin/queue/<int:pk>/approve/', views.approve_request, name='approve_request'),
    # Internal RPA (staff-only)
    path('internal/', views.internal_dashboard, name='internal_dashboard'),
    path('internal/workflows/create/', views.internal_workflow_create, name='internal_workflow_create'),
    path('internal/workflows/<int:pk>/', views.internal_workflow_detail, name='internal_workflow_detail'),
    path('internal/workflows/<int:pk>/edit/', views.internal_workflow_edit, name='internal_workflow_edit'),
    path('internal/workflows/<int:pk>/versions/create/', views.internal_version_create, name='internal_version_create'),
    path('internal/versions/<int:pk>/approve/', views.internal_version_approve, name='internal_version_approve'),
    path('internal/executions/', views.internal_execution_list, name='internal_execution_list'),
    path('internal/executions/create/', views.internal_execution_create, name='internal_execution_create'),
    path('internal/executions/<int:pk>/', views.internal_execution_detail, name='internal_execution_detail'),
]
