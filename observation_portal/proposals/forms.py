from django import forms
from django.forms.widgets import SelectMultiple

from observation_portal.common.configdb import configdb
from observation_portal.proposals.models import TimeAllocation, CollaborationAllocation


class ProposalNotificationForm(forms.Form):
    notifications_enabled = forms.BooleanField(required=False)


class CollaborationAllocationForm(forms.ModelForm):
    class Meta:
        model = CollaborationAllocation
        fields = '__all__'

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.fields['telescope_name'] = forms.ChoiceField(choices=configdb.get_telescope_name_tuples())


class TimeAllocationForm(forms.ModelForm):
    class Meta:
        model = TimeAllocation
        fields = '__all__'

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.fields['instrument_types'] = forms.MultipleChoiceField(
            choices=configdb.get_instrument_type_tuples_state_grouped(),
        )

    def clean(self):
        cleaned_data = super().clean()
        if self.instance.pk is None:
            return
        instrument_types_changed = cleaned_data.get('instrument_types') != self.instance.instrument_types
        semester_changed = cleaned_data.get('semester') != self.instance.semester
        std_time_changed = cleaned_data.get('std_allocation') != self.instance.std_allocation
        ipp_changed = (cleaned_data.get('ipp_limit') != self.instance.ipp_limit 
                       or cleaned_data.get('ipp_time_available') != self.instance.ipp_time_available)
        if instrument_types_changed or semester_changed:
            # instrument_type has changed. We should block this if the old instrument_type was in use
            if self.instance.change_affects_requests(cleaned_data.get('semester'), cleaned_data.get('instrument_types')):
                raise forms.ValidationError("Cannot change TimeAllocation's instrument_type/semester when it is in use")
            # or if one of the new instrument types are in use already in the same semester/proposal
            tas_count = TimeAllocation.objects.exclude(id=self.instance.id).filter(proposal=self.instance.proposal, semester=cleaned_data.get('semester'),
                                                      instrument_types__overlap=cleaned_data.get('instrument_types')).count()
            if tas_count > 0:
                raise forms.ValidationError("The TimeAllocation's combination of semester, proposal and instrument_type must be unique")
        if std_time_changed and not ipp_changed:
            # If the standard time allocation has changed, update the available and max IPP
            time_difference = self.instance.std_allocation - cleaned_data.get('std_allocation')
            ipp_difference = time_difference * 0.1
            cleaned_data['ipp_limit'] -= ipp_difference
            cleaned_data['ipp_time_available'] -= ipp_difference * 0.5


class TimeAllocationFormSet(forms.models.BaseInlineFormSet):
    def clean(self):
        super().clean()
        # Need to check if the combination of all cleaned form data results in a uniqueness violation
        instrument_types_by_semester = {}
        for form in self.forms:
            if not form.is_valid():
                return
            if form.cleaned_data:
                semester = form.cleaned_data.get('semester').id
                if semester not in instrument_types_by_semester:
                    instrument_types_by_semester[semester] = set()
                for it in form.cleaned_data.get('instrument_types'):
                    if it in instrument_types_by_semester[semester]:
                        raise forms.ValidationError(f"Multiple TimeAllocations have instrument_type {it} set for the same semester. The combination of semester, proposal and instrument_type must be unique")
                    instrument_types_by_semester[semester].add(it)
            if form.cleaned_data and form.cleaned_data.get('DELETE') and form.instance.pk:
                # Deleting is the same as changing it to have no instrument types
                if form.instance.change_affects_requests(form.instance.semester, []):
                    raise forms.ValidationError('Cannot delete TimeAllocation when it is in use')
