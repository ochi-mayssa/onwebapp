from __future__ import annotations

from django import forms
from django.contrib.auth import get_user_model
from django.db.models import Max, Q

from workload.permissions import GROUP_ADMINISTRATORS

from .models import AutomationRequest, AutomationWorkflow

User = get_user_model()


class StyledFormMixin:
    """Apply the platform's Bootstrap styling to internal RPA forms."""

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        for name, field in self.fields.items():
            widget = field.widget
            if isinstance(widget, forms.CheckboxInput):
                widget.attrs.setdefault('class', 'form-check-input')
            elif isinstance(widget, (forms.Select, forms.SelectMultiple)):
                widget.attrs.setdefault('class', 'form-select')
            else:
                widget.attrs.setdefault('class', 'form-control')


class AutomationRequestForm(StyledFormMixin, forms.ModelForm):
    """Customer request form.

    Executable workflow configuration is intentionally excluded: customers may
    describe what they need, but only OnWebApp staff may create or change it.
    """

    class Meta:
        model = AutomationRequest
        fields = ['title', 'description', 'requirement_notes']
        widgets = {
            'title': forms.TextInput(attrs={'class': 'form-control'}),
            'description': forms.Textarea(attrs={'class': 'form-control', 'rows': 5}),
            'requirement_notes': forms.Textarea(attrs={'class': 'form-control', 'rows': 4}),
        }

    def save(self, commit=True, *, customer=None, requested_by=None):
        instance = super().save(commit=False)
        if customer is not None:
            instance.customer = customer
        if requested_by is not None:
            instance.requested_by = requested_by
        if commit:
            instance.save()
        return instance


class InternalWorkflowForm(StyledFormMixin, forms.ModelForm):
    class Meta:
        model = AutomationWorkflow
        fields = [
            'customer', 'title', 'description', 'status', 'trigger',
            'managed_internally',
        ]
        widgets = {
            'description': forms.Textarea(attrs={'rows': 4}),
        }


class InternalWorkflowCreateForm(InternalWorkflowForm):
    initial_config = forms.JSONField(
        label='Initial workflow configuration',
        help_text=(
            'JSON object with a "steps" list. Saved as an unapproved v1; '
            'approve the version before execution.'
        ),
        widget=forms.Textarea(attrs={'rows': 12}),
    )


class WorkflowVersionForm(StyledFormMixin, forms.Form):
    config = forms.JSONField(
        help_text='JSON object with a "steps" list. This becomes a new version.',
        widget=forms.Textarea(attrs={'rows': 12}),
    )
    change_log = forms.CharField(
        required=False,
        widget=forms.Textarea(attrs={'rows': 3, 'class': 'form-control'}),
    )

    def __init__(self, *args, workflow=None, **kwargs):
        self.workflow = workflow
        super().__init__(*args, **kwargs)

    def save(self, commit=True, *, created_by=None):
        from .models import WorkflowVersion

        next_number = (
            WorkflowVersion.objects.filter(workflow=self.workflow)
            .aggregate(Max('version_number'))['version_number__max'] or 0
        ) + 1
        version = WorkflowVersion(
            workflow=self.workflow,
            version_number=next_number,
            config=self.cleaned_data['config'],
            change_log=self.cleaned_data.get('change_log', ''),
            created_by=created_by,
        )
        if commit:
            version.save()
        return version


class InternalExecutionForm(StyledFormMixin, forms.Form):
    workflow = forms.ModelChoiceField(queryset=AutomationWorkflow.objects.none())
    client = forms.ModelChoiceField(queryset=None, required=False)
    operator = forms.ModelChoiceField(queryset=None)
    payload = forms.JSONField(required=False, initial=dict, widget=forms.Textarea(attrs={'rows': 6}))

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.fields['workflow'].queryset = AutomationWorkflow.objects.select_related(
            'customer',
        ).order_by('title')
        from crm.models import Customer

        self.fields['client'].queryset = Customer.objects.all()
        self.fields['operator'].queryset = (
            User.objects.filter(
                Q(is_active=True)
                & (
                    Q(is_staff=True)
                    | Q(is_superuser=True)
                    | Q(groups__name=GROUP_ADMINISTRATORS)
                )
            )
            .distinct()
            .order_by('first_name', 'last_name', 'username')
        )
