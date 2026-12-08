from rest_framework import serializers
from django.utils import timezone
from django.utils.translation import gettext as _
from django.utils.module_loading import import_string
from django.conf import settings

from observation_portal.common.configdb import configdb
from observation_portal.proposals.models import Proposal, TimeAllocation, Semester, ProposalInvite, Membership


class TimeAllocationSerializer(serializers.ModelSerializer):
    # Fields of an existing time allocation that the admin of its proposal's Science Collaboration Allocation can modify
    sca_admin_fields = ('std_allocation', 'rr_allocation', 'tc_allocation', 'realtime_allocation')

    class Meta:
        model = TimeAllocation
        fields = '__all__'
        extra_kwargs = {
            'std_allocation': {'min_value': 0},
            'rr_allocation': {'min_value': 0},
            'tc_allocation': {'min_value': 0},
            'realtime_allocation': {'min_value': 0}
        }

    def validate(self, data):
        # Non-staff users can only be here as the admin of the proposal's Science Collaboration Allocation
        if not self.context['request'].user.is_staff:
            disallowed_fields = set(data) - set(self.sca_admin_fields)
            if disallowed_fields:
                raise serializers.ValidationError(_(
                    f'Only the fields {", ".join(self.sca_admin_fields)} can be modified, not {", ".join(sorted(disallowed_fields))}'
                ))
            if self.instance.semester.end < timezone.now():
                raise serializers.ValidationError(_('Only time allocations in current or future semesters can be modified'))
            # Collaboration Allocations are per telescope class, so every instrument type must be on one of those telescopes
            sca = self.instance.proposal.sca
            sca_telescope_names = {ca.telescope_name for ca in sca.collaborationallocation_set.all()}
            telescope_name_by_instrument_type = configdb.get_telescope_name_by_instrument_types()
            instrument_types_off_sca_telescopes = [
                instrument_type for instrument_type in self.instance.instrument_types
                if telescope_name_by_instrument_type.get(instrument_type.upper()) not in sca_telescope_names
            ]
            if instrument_types_off_sca_telescopes:
                raise serializers.ValidationError(_(
                    f'These instrument types are not on a telescope in the Collaboration Allocations of {sca.id}: '
                    f'{", ".join(instrument_types_off_sca_telescopes)}'
                ))

        if self.instance and 'proposal' in data:
            raise serializers.ValidationError(_('The proposal of a time allocation cannot be changed'))
        proposal = data.get('proposal', getattr(self.instance, 'proposal', None))
        semester = data.get('semester', getattr(self.instance, 'semester', None))
        instrument_types = data.get('instrument_types', getattr(self.instance, 'instrument_types', []))
        if self.instance and (semester != self.instance.semester or instrument_types != self.instance.instrument_types):
            if self.instance.change_affects_requests(semester, instrument_types):
                raise serializers.ValidationError(_(
                    'Cannot change the semester or remove instrument types of a time allocation that requests are using'
                ))

        # TimeAllocation.save() silently skips saving one that shares an instrument type with another in the same
        # proposal and semester, so reject that here instead
        overlapping_time_allocations = TimeAllocation.objects.filter(
            proposal=proposal, semester=semester, instrument_types__overlap=instrument_types
        )
        if self.instance:
            overlapping_time_allocations = overlapping_time_allocations.exclude(pk=self.instance.pk)
        if overlapping_time_allocations.exists():
            raise serializers.ValidationError(_(
                'The proposal already has a time allocation in this semester with one of these instrument types'
            ))
        return data


class ProposalSerializer(serializers.ModelSerializer):
    # Fields that the admin of the proposal's Science Collaboration Allocation can modify
    sca_admin_fields = ('title', 'abstract', 'tags', 'tac_rank', 'tac_priority')
    timeallocation_set = import_string(settings.SERIALIZERS['proposals']['TimeAllocation'])(many=True, read_only=True)
    pi = serializers.StringRelatedField()

    class Meta:
        model = Proposal
        exclude = ('direct_submission', )
        read_only_fields = ('id',)

    def validate(self, data):
        # Non-staff users can only be here as the admin of the proposal's Science Collaboration Allocation
        if not self.context['request'].user.is_staff:
            disallowed_fields = set(data) - set(self.sca_admin_fields)
            if disallowed_fields:
                raise serializers.ValidationError(_(
                    f'Only the fields {", ".join(self.sca_admin_fields)} can be modified, not {", ".join(sorted(disallowed_fields))}'
                ))
        return data


class SemesterSerializer(serializers.ModelSerializer):
    class Meta:
        model = Semester
        fields = ('id', 'start', 'end')


class ProposalInviteSerializer(serializers.ModelSerializer):
    emails = serializers.ListField(child=serializers.EmailField(), write_only=True)
    role = serializers.ChoiceField(choices=Membership.ROLE_CHOICES, default=Membership.CI, required=False)
    time_limit = serializers.IntegerField(default=-1, required=False)

    class Meta:
        model = ProposalInvite
        fields = ('id', 'role', 'email', 'time_limit', 'sent', 'used', 'proposal', 'emails')
        read_only_fields = ('email', 'proposal')

    def validate_time_limit(self, time_limit):
        if time_limit < -1:
            raise serializers.ValidationError(_('Field time_limit must either be a positive integer or -1 (no limit)'))
        return time_limit

    def validate_emails(self, emails):
        user = self.context.get('user')
        proposal = self.context.get('proposal')
        for email in emails:
            # The admin of the proposal's Science Collaboration Allocation is usually not a member, so may add themselves
            if email.lower() == user.email.lower() and not self.context.get('is_sca_admin'):
                raise serializers.ValidationError(_(f'You cannot invite yourself ({email}) to be a Co-Investigator'))
            if Membership.objects.filter(proposal=proposal, user__email__iexact=email).exists():
                raise serializers.ValidationError(_(f'User with email {email} is already a member of this proposal'))
        return emails

    def validate(self, data):
        if data['role'] == Membership.PI and data['time_limit'] != -1:
            raise serializers.ValidationError(_('Principal Investigators cannot have a time limit'))
        return data


class ProposalInviteResponseSerializer(serializers.Serializer):
    message = serializers.CharField(default='Co Investigator(s) invited')


class ProposalInviteCodeSerializer(serializers.ModelSerializer):
    proposal_title = serializers.CharField(source='proposal.title', read_only=True)

    class Meta:
        model = ProposalInvite
        fields = ('proposal', 'proposal_title', 'role', 'time_limit')
        read_only_fields = fields


class ProposalInviteCodeAcceptResponseSerializer(serializers.Serializer):
    message = serializers.CharField(default='Proposal invitation accepted')


class MembershipSerializer(serializers.ModelSerializer):
    # Fields of an existing membership that can be modified. Changing its proposal or user means a new membership.
    updatable_fields = ('role', 'time_limit')

    class Meta:
        model = Membership
        fields = ('id', 'proposal', 'role', 'user', 'time_limit')

    def validate_time_limit(self, time_limit):
        if time_limit < -1:
            raise serializers.ValidationError(_('Field time_limit must either be a positive integer or -1 (no limit)'))
        return time_limit

    def validate(self, data):
        if self.instance:
            disallowed_fields = set(data) - set(self.updatable_fields)
            if disallowed_fields:
                raise serializers.ValidationError(_(
                    f'Only the fields {", ".join(self.updatable_fields)} can be modified, not {", ".join(sorted(disallowed_fields))}'
                ))
            # Non-staff users can only be here as the admin of the proposal's Science Collaboration Allocation, who
            # cannot leave the proposal without a Principal Investigator
            is_demoting_pi = self.instance.role == Membership.PI and data.get('role') == Membership.CI
            if is_demoting_pi and not self.context['request'].user.is_staff:
                if not self.instance.proposal.membership_set.filter(role=Membership.PI).exclude(pk=self.instance.pk).exists():
                    raise serializers.ValidationError(
                        _('The only Principal Investigator of a proposal cannot be changed to a Co-Investigator')
                    )
        if data.get('role', getattr(self.instance, 'role', None)) == Membership.PI:
            if data.get('time_limit', -1) != -1:
                raise serializers.ValidationError(_('Principal Investigators cannot have a time limit'))
            # A Co-Investigator's time limit is removed when they become a Principal Investigator
            data['time_limit'] = -1
        return data


class ProposalNotificationSerializer(serializers.Serializer):
    enabled = serializers.BooleanField()


class ProposalNotificationResponseSerializer(serializers.Serializer):
    message = serializers.CharField(default='Preferences saved')


class TimeLimitSerializer(serializers.Serializer):
    time_limit_hours = serializers.FloatField()

    def validate(self, data):
        membership = self.context.get('membership')
        if membership and membership.role == Membership.PI:
            raise serializers.ValidationError(_('You cannot set the limit on a PI membership'))
        return data


class TimeLimitResponseSerializer(serializers.Serializer):
    message = serializers.CharField(default='All CI time limits set')
