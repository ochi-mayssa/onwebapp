from django.urls import path

from . import views

app_name = 'consent'

urlpatterns = [
    path('api/', views.consent_api, name='api'),
    path('preferences/', views.preferences_page, name='preferences'),
]
