import django_filters
from django.utils import timezone
from dateutil.parser import parse

from observation_portal.proposals.models import (
    Semester, Proposal, Membership, ProposalInvite, ScienceCollaborationAllocation
)


class MembershipFilter(django_filters.FilterSet):
    first_name = django_filters.CharFilter(field_name='user__first_name', lookup_expr='icontains', label='First name contains')
    last_name = django_filters.CharFilter(field_name='user__last_name', lookup_expr='icontains', label='Last name contains')
    username = django_filters.CharFilter(field_name='user__username', lookup_expr='icontains', label='UserId contains')
    email = django_filters.CharFilter(field_name='user__email', lookup_expr='iexact', label='Email (case insensitive)')
    first_name_exact = django_filters.CharFilter(field_name='user__first_name', lookup_expr='exact', label='First name exact')
    last_name_exact = django_filters.CharFilter(field_name='user__last_name', lookup_expr='exact', label='Last name exact')
    username_exact = django_filters.CharFilter(field_name='user__username', lookup_expr='exact', label='UserId exact')

    class Meta:
        model = Membership
        fields = (
            'first_name', 'last_name', 'username', 'email', 'first_name_exact', 'last_name_exact', 'username_exact',
            'proposal', 'role'
        )


class ProposalFilter(django_filters.FilterSet):
    id = django_filters.ModelMultipleChoiceFilter(queryset=Proposal.objects.all())
    semester = django_filters.ModelChoiceFilter(
        label="Semester", distinct=True, queryset=Semester.objects.all().order_by('-start')
    )
    active = django_filters.ChoiceFilter(choices=((False, 'Inactive'), (True, 'Active')), empty_label='All')
    tags = django_filters.BaseInFilter(method='filter_has_tag', label='Comma separated list of tags')
    sca = django_filters.ModelChoiceFilter(
        label='Science Collaboration Allocation', queryset=ScienceCollaborationAllocation.objects.all()
    )

    class Meta:
        model = Proposal
        fields = ('active', 'semester', 'id', 'tac_rank', 'tac_priority', 'public', 'title', 'sca')

    def filter_has_tag(self, queryset, name, value):
        return queryset.filter(tags__overlap=value)


class SemesterFilter(django_filters.FilterSet):
    semester_contains = django_filters.CharFilter(method='semester_contains_filter', label='Contains Date')
    start = django_filters.DateTimeFilter(field_name='start', lookup_expr='gte')
    start_lte = django_filters.DateTimeFilter(field_name='start', lookup_expr='lte')
    end = django_filters.DateTimeFilter(field_name='end', lookup_expr='lt')
    end_gt = django_filters.DateTimeFilter(field_name='end', lookup_expr='gt')
    id = django_filters.CharFilter(field_name='id', lookup_expr='icontains')

    def semester_contains_filter(self, queryset, name, value):
        try:
            date_value = parse(value)
            date_value = date_value.replace(tzinfo=timezone.utc)
            return queryset.filter(start__lte=date_value, end__gte=date_value)
        except ValueError:
            return queryset

    class Meta:
        model = Semester
        fields = ['semester_contains', 'start', 'end', 'id']


class ProposalInviteFilter(django_filters.FilterSet):
    pending = django_filters.BooleanFilter(method='pending_invitations')

    class Meta:
        model = ProposalInvite
        fields = ['proposal']

    def pending_invitations(self, queryset, name, value):
        if value:
            return queryset.filter(used=None)
        else:
            return queryset.exclude(used=None)
