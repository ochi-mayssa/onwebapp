"""Validation for the consent API payload and the no-JS preferences page."""
from django import forms

from .constants import OPTIONAL_CATEGORY_KEYS


class ConsentPreferencesForm(forms.Form):
    """Validate a consent decision.

    The category fields are optional booleans: a missing key means "not
    granted", which is the safe default for a privacy control.
    """

    consent_id = forms.UUIDField(required=False)
    analytics = forms.BooleanField(required=False)
    marketing = forms.BooleanField(required=False)
    functional = forms.BooleanField(required=False)
    action = forms.ChoiceField(
        required=False,
        choices=(
            ('accept_all', 'accept_all'),
            ('reject_all', 'reject_all'),
            ('customize', 'customize'),
        ),
        initial='customize',
    )

    def clean(self):
        cleaned = super().clean()
        # Derive a sensible action label when the client did not send one.
        if not cleaned.get('action'):
            granted = [key for key in OPTIONAL_CATEGORY_KEYS if cleaned.get(key)]
            if len(granted) == len(OPTIONAL_CATEGORY_KEYS):
                cleaned['action'] = 'accept_all'
            elif not granted:
                cleaned['action'] = 'reject_all'
            else:
                cleaned['action'] = 'customize'
        return cleaned

    def categories(self):
        """Return the ``{category: bool}`` selection from cleaned data."""
        return {key: bool(self.cleaned_data.get(key)) for key in OPTIONAL_CATEGORY_KEYS}
