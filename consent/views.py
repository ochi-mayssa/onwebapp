"""Consent endpoints.

Surfaces:
  * ``consent_api`` — JSON POST used by the client-side Consent Manager to
    persist the audit record. CSRF-protected (Django default).
  * ``preferences_page`` — a server-rendered page so the "Cookie Preferences"
    footer link works even without JavaScript, and provides a shareable URL.

Both endpoints also (re)write the first-party consent cookie in the exact shape
the client-side manager expects, so the browser and the server always agree.
"""
import json
import time

from django.conf import settings
from django.http import JsonResponse
from django.shortcuts import redirect, render
from django.urls import reverse
from django.views.decorators.http import require_POST, require_http_methods

from .constants import DEFAULT_CONSENT_VERSION, OPTIONAL_CATEGORY_KEYS
from .forms import ConsentPreferencesForm
from .models import ConsentRecord


def _client_ip(request):
    forwarded = request.META.get('HTTP_X_FORWARDED_FOR', '')
    if forwarded:
        return forwarded.split(',')[0].strip()
    return request.META.get('REMOTE_ADDR', '')


def _json_error(message, status=400):
    return JsonResponse({'status': 'error', 'error': message}, status=status)


def _persist(request, form):
    """Store the decision and return the canonical record."""
    return ConsentRecord.objects.record(
        consent_id=form.cleaned_data.get('consent_id'),
        selection=form.categories(),
        action=form.cleaned_data.get('action', 'customize'),
        user=request.user,
        ip_address=_client_ip(request),
        user_agent=request.META.get('HTTP_USER_AGENT', ''),
    )


def _set_consent_cookie(response, record):
    """Write the first-party consent cookie in the shared client-side shape."""
    cookie_name = getattr(settings, 'CONSENT_COOKIE_NAME', 'owc_consent')
    expiry_days = int(getattr(settings, 'CONSENT_EXPIRY_DAYS', 180))
    payload = {
        'v': record.policy_version,
        'ts': int(time.time() * 1000),
        'id': str(record.consent_id),
        'necessary': True,
        'analytics': bool(record.analytics),
        'marketing': bool(record.marketing),
        'functional': bool(record.functional),
    }
    response.set_cookie(
        cookie_name,
        json.dumps(payload, separators=(',', ':')),
        max_age=expiry_days * 24 * 60 * 60,
        path='/',
        samesite='Lax',
        secure=settings.SESSION_COOKIE_SECURE,
        httponly=False,  # the client-side manager must read it to gate scripts
    )
    return response


@require_POST
def consent_api(request):
    """Persist a consent decision and return the authoritative record."""
    try:
        payload = json.loads(request.body.decode('utf-8') or '{}')
    except (ValueError, UnicodeDecodeError):
        return _json_error('invalid_json')
    if not isinstance(payload, dict):
        return _json_error('invalid_payload')

    form = ConsentPreferencesForm(payload)
    if not form.is_valid():
        return _json_error('invalid_preferences')

    record = _persist(request, form)
    response = JsonResponse({'status': 'ok', 'consent': record.as_dict()})
    return _set_consent_cookie(response, record)


def _existing_selection(request):
    """Read the current selection from the consent cookie, if any."""
    cookie_name = getattr(settings, 'CONSENT_COOKIE_NAME', 'owc_consent')
    raw = request.COOKIES.get(cookie_name)
    selection = {key: False for key in OPTIONAL_CATEGORY_KEYS}
    if raw:
        try:
            data = json.loads(raw)
            for key in OPTIONAL_CATEGORY_KEYS:
                selection[key] = bool(data.get(key))
        except (ValueError, TypeError):
            pass
    return selection


@require_http_methods(['GET', 'POST'])
def preferences_page(request):
    """Server-rendered cookie preferences page (works without JavaScript)."""
    if request.method == 'POST':
        form = ConsentPreferencesForm(request.POST)
        if form.is_valid():
            record = _persist(request, form)
            response = redirect(f"{reverse('consent:preferences')}?saved=1")
            return _set_consent_cookie(response, record)
    else:
        form = ConsentPreferencesForm(initial=_existing_selection(request))

    return render(request, 'consent/preferences.html', {
        'form': form,
        'saved': request.GET.get('saved') == '1',
        'consent_version': getattr(settings, 'CONSENT_VERSION', DEFAULT_CONSENT_VERSION),
        'category_keys': OPTIONAL_CATEGORY_KEYS,
    })
