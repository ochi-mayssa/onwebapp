"""Expose the consent contract to every template.

The Consent Manager reads its runtime configuration from a ``json_script``
block in ``base.html``; this processor provides that data so the cookie name,
policy version, expiry and endpoints live in exactly one place (settings +
URLs) rather than being duplicated in JavaScript.
"""
from django.conf import settings
from django.urls import NoReverseMatch, reverse

from .constants import DEFAULT_CONSENT_VERSION, OPTIONAL_CATEGORY_KEYS


def consent_config(request):
    try:
        api_url = reverse('consent:api')
    except NoReverseMatch:
        api_url = ''
    try:
        preferences_url = reverse('consent:preferences')
    except NoReverseMatch:
        preferences_url = ''

    return {
        'consent_config': {
            'cookieName': getattr(settings, 'CONSENT_COOKIE_NAME', 'owc_consent'),
            'version': getattr(settings, 'CONSENT_VERSION', DEFAULT_CONSENT_VERSION),
            'expiryDays': int(getattr(settings, 'CONSENT_EXPIRY_DAYS', 180)),
            'optionalCategories': list(OPTIONAL_CATEGORY_KEYS),
            'gaMeasurementId': getattr(settings, 'GA_MEASUREMENT_ID', ''),
            'apiUrl': api_url,
            'preferencesUrl': preferences_url,
        }
    }
