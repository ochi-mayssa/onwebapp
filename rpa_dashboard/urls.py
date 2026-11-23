from django.urls import path

from . import views

app_name = 'rpa_dashboard'

urlpatterns = [
    # Real internal RPA operations console (AutomationExecution records).
    path('', views.dashboard, name='rpa_dashboard'),
    path('workflows/', views.internal_workflow_list, name='internal_workflow_list'),
    path('workflows/<int:pk>/', views.internal_workflow_detail, name='internal_workflow_detail'),
    path('executions/', views.internal_execution_list, name='internal_execution_list'),
    path('executions/create/', views.internal_execution_start, name='internal_execution_start'),
    path('executions/export/', views.export_executions_csv, name='export_executions_csv'),
    path('executions/<int:pk>/', views.internal_execution_detail, name='internal_execution_detail'),
    path('executions/<int:pk>/retry/', views.internal_execution_retry, name='internal_execution_retry'),

    # Historical simulated records. URLs/names are preserved for backward
    # compatibility, but every page and export is labelled as simulation.
    path('legacy/', views.legacy_dashboard, name='legacy_dashboard'),
    path('workflow/<str:wf_id>/', views.workflow_detail, name='workflow_detail'),
    path('workflow/<str:wf_id>/start/', views.start_workflow_run, name='start_workflow_run'),
    path('step/<int:step_id>/run/', views.run_step_api, name='run_step_api'),
    path('export/csv/<int:run_id>/', views.export_run_csv, name='export_run_csv'),
    path('export/pdf/<int:run_id>/', views.export_run_pdf, name='export_run_pdf'),
]
