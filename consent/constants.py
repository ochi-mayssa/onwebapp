"""Single source of truth for the cookie-consent category model.

The frontend (``static/js/consent.js``) and the backend (model, API,
context processor) share this contract so a category can never drift between
the banner, the preferences modal and the stored record.
"""

# Bump this whenever the cookie policy or the category set changes. A visitor
# whose stored consent carries an older version is asked to consent again.
DEFAULT_CONSENT_VERSION = '2026.12.1'

# Categories that may never be disabled (exempt from consent under the
# ePrivacy "strictly necessary" exemption).
REQUIRED_CATEGORY_KEYS = ('necessary',)

# Categories that require explicit opt-in before any related script may run.
OPTIONAL_CATEGORY_KEYS = ('analytics', 'marketing', 'functional')

ALL_CATEGORY_KEYS = REQUIRED_CATEGORY_KEYS + OPTIONAL_CATEGORY_KEYS
