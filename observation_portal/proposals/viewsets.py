from rest_framework import viewsets, filters, mixins
from django_filters.rest_framework import DjangoFilterBackend
from rest_framework.permissions import IsAuthenticated, AllowAny, IsAdminUser
from rest_framework.decorators import action
from rest_framework.response import Response
from django.utils.translation import gettext as _
from django.utils.module_loading import import_string
from django.utils import timezone
from django.db import transaction
from django.db.models import Q
from django.conf import settings
from rest_framework import status
from rest_framework.serializers import ValidationError
from rest_framework.exceptions import PermissionDenied
from simple_history.utils import bulk_update_with_history

from observation_portal.accounts.permissions import (
    IsPrincipleInvestigator, CanModifySCAProposalDetails, CanModifySCAMemberships, CanModifySCATimeAllocations
)
from observation_portal.common.mixins import ListAsDictMixin, DetailAsDictMixin
from observation_portal.common.utils import get_queryset_field_values
from observation_portal.proposals.filters import SemesterFilter, ProposalFilter, MembershipFilter, ProposalInviteFilter
from observation_portal.proposals.models import (
    Proposal, Semester, ProposalNotification, Membership, ProposalInvite, TimeAllocation
)
from observation_portal.common.schema import ObservationPortalSchema
from observation_portal.common.doc_examples import EXAMPLE_RESPONSES


class ProposalViewSet(DetailAsDictMixin, ListAsDictMixin, viewsets.ReadOnlyModelViewSet):
    http_method_names = ('get', 'head', 'options', 'post', 'patch')
    permission_classes = (IsAuthenticated,)
    schema = ObservationPortalSchema(tags=['Proposals'])
    serializer_class = import_string(settings.SERIALIZERS['proposals']['Proposal'])
    filterset_class = ProposalFilter
    filter_backends = (DjangoFilterBackend, filters.OrderingFilter)
    ordering = ('-id',)

    def get_queryset(self):
        if self.request.user.is_staff and self.request.user.profile.staff_view:
            return Proposal.objects.all().prefetch_related(
                'sca', 'membership_set', 'membership_set__user', 'timeallocation_set'
            )
        else:
            # Users see the proposals they are members of, and all proposals of a Science Collaboration Allocation they admin
            return Proposal.objects.filter(
                Q(users=self.request.user) | Q(sca__admin=self.request.user)
            ).distinct().prefetch_related(
                'sca', 'membership_set', 'membership_set__user', 'timeallocation_set'
            )

    def get_permissions(self):
        if self.action == 'partial_update':
            return [(IsAdminUser | CanModifySCAProposalDetails)()]
        return super().get_permissions()

    def partial_update(self, request, pk=None):
        """
        Update a proposal.

        Admins of the proposal's Science Collaboration Allocation with permission to modify
        proposal details can only update its title, abstract, tags, tac_rank and tac_priority.
        """
        proposal = self.get_object()
        serializer = self.get_serializer(proposal, data=request.data, partial=True)
        serializer.is_valid(raise_exception=True)
        serializer.save()
        # Respond the same way as retrieving a proposal, which leaves out fields like the admin only notes
        return Response(proposal.as_dict(), status=status.HTTP_200_OK)

    @action(detail=True, methods=['post'])
    def notification(self, request, pk=None):
        """ Subscribe to notifications
        """
        proposal = self.get_object()
        request_serializer = self.get_request_serializer(data=request.data)
        if request_serializer.is_valid():
            if request_serializer.validated_data['enabled']:
                ProposalNotification.objects.get_or_create(user=request.user, proposal=proposal)
            else:
                ProposalNotification.objects.filter(user=request.user, proposal=proposal).delete()

            response_serializer = self.get_response_serializer({'message': 'Preferences saved'})
            return Response(response_serializer.data, status=status.HTTP_200_OK)
        else:
            return Response({'errors': request_serializer.errors}, status=status.HTTP_400_BAD_REQUEST)

    @action(detail=True, methods=['post'], permission_classes=(IsPrincipleInvestigator | CanModifySCAMemberships,))
    def invite(self, request, pk=None):
        """
        Invite Principle Investigators or Co-Investigators to the proposal.

        Must be a Principle Investigator, or the admin of the proposal's Science Collaboration Allocation with
        permission to modify memberships.
        """
        proposal = self.get_object()
        request_serializer = self.get_request_serializer(
            data=request.data,
            context={
                'user': self.request.user,
                'proposal': proposal,
                'is_sca_admin': CanModifySCAMemberships().has_object_permission(request, self, proposal)
            }
        )
        if request_serializer.is_valid():
            role = request_serializer.validated_data['role']
            proposal.add_users(request_serializer.validated_data['emails'], role, request_serializer.validated_data.get('time_limit', -1))

            message = _('Principal Investigator(s) invited') if role == Membership.PI else _('Co Investigator(s) invited')
            response_serializer = self.get_response_serializer({'message': message})
            return Response(response_serializer.data, status=status.HTTP_200_OK)
        else:
            return Response(request_serializer.errors, status=status.HTTP_400_BAD_REQUEST)

    @action(detail=True, methods=['post'], permission_classes=(IsPrincipleInvestigator | CanModifySCAMemberships,))
    def globallimit(self, request, pk=None):
        """
        Set global time limit for Co-Investigators.

        Must be a Principle Investigator, or the admin of the proposal's Science Collaboration Allocation with
        permission to modify memberships.
        """
        proposal = self.get_object()
        request_serializer = self.get_request_serializer(data=request.data)
        if request_serializer.is_valid():
            time_limit_hours = request_serializer.validated_data['time_limit_hours']
            # Any negative value means no time limit, which is stored as -1 seconds
            time_limit = -1 if time_limit_hours < 0 else time_limit_hours * 3600
            memberships = list(proposal.membership_set.filter(role=Membership.CI))
            for membership in memberships:
                membership.time_limit = time_limit
            bulk_update_with_history(memberships, Membership, ['time_limit'], default_user=request.user)

            response_serializer = self.get_response_serializer({'message': f'All CI time limits set to {time_limit_hours} hours'})
            return Response(response_serializer.data, status=status.HTTP_200_OK)
        else:
            return Response({'errors': request_serializer.errors}, status=status.HTTP_400_BAD_REQUEST)

    @action(detail=False, methods=['get'])
    def tags(self, request, pk=None):
        """ Get tags for a proposal
        """
        proposal_tags = get_queryset_field_values(self.get_queryset(), 'tags')
        return Response(list(proposal_tags))

    def get_request_serializer(self, *args, **kwargs):
        serializers = {'notification': import_string(settings.SERIALIZERS['proposals']['ProposalNotification']),
                       'invite': import_string(settings.SERIALIZERS['proposals']['ProposalInvite']),
                       'globallimit': import_string(settings.SERIALIZERS['proposals']['TimeLimit'])}
        return serializers.get(self.action, self.serializer_class)(*args, **kwargs)

    def get_response_serializer(self, *args, **kwargs):
        serializers = {'notification': import_string(settings.SERIALIZERS['proposals']['ProposalNotificationResponse']),
                       'invite': import_string(settings.SERIALIZERS['proposals']['ProposalInviteResponse']),
                       'globallimit': import_string(settings.SERIALIZERS['proposals']['TimeLimitResponse'])}

        return serializers.get(self.action, self.serializer_class)(*args, **kwargs)

    def get_example_response(self):
        example_data = {'tags': Response(data=EXAMPLE_RESPONSES['proposals']['tags'], status=status.HTTP_200_OK)}

        return example_data.get(self.action)

    def get_endpoint_name(self):
        endpoint_names = {'notification': 'createProposalNotification',
                          'invite': 'createProposalInvite',
                          'globallimit': 'setTimeLimit',
                          'tags': 'getProposalTags'}

        return endpoint_names.get(self.action)


class SemesterViewSet(viewsets.ReadOnlyModelViewSet):
    permission_classes = (AllowAny,)
    schema = ObservationPortalSchema(tags=['Proposals'])
    serializer_class = import_string(settings.SERIALIZERS['proposals']['Semester'])
    filter_backends = (DjangoFilterBackend, filters.OrderingFilter,)
    filterset_class = SemesterFilter
    ordering = ('-start',)
    queryset = Semester.objects.all()

    @action(detail=True, methods=['get'])
    def proposals(self, request, pk=None):
        """ Get proposals in a given semester.
        """
        semester = self.get_object()
        proposals = semester.proposals.filter(
            active=True, non_science=False
        ).prefetch_related(
            'sca', 'membership_set', 'membership_set__user', 'membership_set__user__profile',
            'semester_set', 'timeallocation_set'
        ).distinct().order_by('sca__name')
        results = []
        for proposal in proposals:
            results.append({
                'id': proposal.id,
                'title': proposal.title,
                'abstract': proposal.abstract,
                'allocation': proposal.allocation(semester=semester),
                'pis': [
                    {
                        'first_name': mem.user.first_name,
                        'last_name': mem.user.last_name,
                        'institution': mem.user.profile.institution
                    } for mem in proposal.membership_set.all() if mem.role == Membership.PI
                ],
                'sca_id': proposal.sca.id,
                'sca_name': proposal.sca.name,
                'semesters': proposal.semester_set.distinct().values_list('id', flat=True)
            })
        return Response(results)

    @action(detail=True, methods=['get'], permission_classes=(IsAdminUser,))
    def timeallocations(self, request, pk=None):
        """ Get TimeAllocations for a given semester.
        """
        timeallocations = self.get_object().timeallocation_set.prefetch_related(
            'proposal', 'proposal__membership_set', 'proposal__membership_set__user'
        ).distinct()
        results = []
        for timeallocation in timeallocations:
            memberships = timeallocation.proposal.membership_set
            timeallocation_dict = timeallocation.as_dict(exclude=['proposal', 'semester'])
            timeallocation_dict['proposal'] = {
                'notes': timeallocation.proposal.notes,
                'id': timeallocation.proposal.id,
                'tac_priority': timeallocation.proposal.tac_priority,
                'num_users': memberships.count(),
                'tags': timeallocation.proposal.tags,
                'pis': [
                    {
                        'first_name': mem.user.first_name,
                        'last_name': mem.user.last_name
                    } for mem in memberships.all() if mem.role == Membership.PI
                ]
            }
            results.append(timeallocation_dict)
        return Response(results)

    def get_example_response(self):
        example_responses = {'proposals': Response(data=EXAMPLE_RESPONSES['semesters']['proposals'], status=status.HTTP_200_OK),
                             'timeallocations': Response(data=EXAMPLE_RESPONSES['semesters']['timeallocations'], status=status.HTTP_200_OK)}

        return example_responses.get(self.action)


class MembershipViewSet(ListAsDictMixin, DetailAsDictMixin, mixins.CreateModelMixin, mixins.UpdateModelMixin,
                        mixins.DestroyModelMixin, viewsets.ReadOnlyModelViewSet):
    http_method_names = ('get', 'head', 'options', 'post', 'patch', 'delete')
    schema = ObservationPortalSchema(tags=['Proposals'])
    filter_backends = (DjangoFilterBackend, filters.OrderingFilter,)
    filterset_class = MembershipFilter
    ordering_fields = (
        'id', 'proposal', 'role', 'user', 'time_limit', 'user__username', 'user__email', 'user__last_name'
    )
    serializer_class = import_string(settings.SERIALIZERS['proposals']['Membership'])

    def get_queryset(self):
        if self.request.user.is_staff and self.request.user.profile.staff_view:
            return Membership.objects.all()
        else:
            users_memberships = self.request.user.membership_set.all()
            pi_memberships_of_users_proposals = Membership.objects.filter(
                proposal__in=self.request.user.proposal_set.all(), role=Membership.PI
            )
            memberships_where_user_is_pi = Membership.objects.filter(
                proposal__in=self.request.user.proposal_set.filter(membership__role=Membership.PI)
            )
            memberships_where_user_is_sca_admin = Membership.objects.filter(proposal__sca__admin=self.request.user)
            all_memberships = (
                users_memberships | memberships_where_user_is_pi | pi_memberships_of_users_proposals
                | memberships_where_user_is_sca_admin
            )
            return all_memberships.distinct()

    def get_permissions(self):
        if self.action == 'create':
            permission_classes = [IsAdminUser]
        elif self.action == 'partial_update':
            permission_classes = [IsAdminUser | CanModifySCAMemberships]
        elif self.action == 'destroy':
            permission_classes = [IsAdminUser | IsPrincipleInvestigator | CanModifySCAMemberships]
        elif self.action == 'limit':
            permission_classes = [IsPrincipleInvestigator | CanModifySCAMemberships]
        else:
            permission_classes = [IsAuthenticated]
        return [permission() for permission in permission_classes]

    @action(detail=True, methods=['post'])
    def limit(self, request, pk=None):
        """ Set time limit for a member of a proposal.
        """
        membership = self.get_object()
        request_serializer = self.get_request_serializer(data=request.data, context={'membership': membership})
        if request_serializer.is_valid():
            time_limit_hours = request_serializer.validated_data['time_limit_hours']
            # Any negative value means no time limit, which is stored as -1 seconds
            membership.time_limit = -1 if time_limit_hours < 0 else time_limit_hours * 3600
            membership.save()
            message = (
                f'Time limit for {membership.user.first_name} {membership.user.last_name} set '
                f'to {time_limit_hours} hours'
            )

            response_serializer = self.get_response_serializer({'message': message})
            return Response(response_serializer.data, status=status.HTTP_200_OK)
        else:
            return Response({'errors': request_serializer.errors}, status=status.HTTP_400_BAD_REQUEST)

    def perform_destroy(self, instance):
        if instance.role == Membership.CI or self.request.user.is_staff:
            instance.delete()
        elif CanModifySCAMemberships().has_object_permission(self.request, self, instance):
            # The admin of the proposal's Science Collaboration Allocation can remove a Principal Investigator, as long
            # as the proposal is left with at least one
            if not instance.proposal.membership_set.filter(role=Membership.PI).exclude(pk=instance.pk).exists():
                raise ValidationError(_('The only Principal Investigator of a proposal cannot be removed'))
            instance.delete()
        else:
            raise PermissionDenied(_('Principal Investigators cannot remove a Principal Investigator from a proposal'))

    def get_request_serializer(self, *args, **kwargs):
        serializers = {'limit': import_string(settings.SERIALIZERS['proposals']['TimeLimit'])}

        return serializers.get(self.action, self.serializer_class)(*args, **kwargs)

    def get_response_serializer(self, *args, **kwargs):
        serializers = {'limit': import_string(settings.SERIALIZERS['proposals']['TimeLimitResponse'])}

        return serializers.get(self.action, self.serializer_class)(*args, **kwargs)


class TimeAllocationViewSet(ListAsDictMixin, DetailAsDictMixin, mixins.CreateModelMixin, mixins.UpdateModelMixin,
                            mixins.DestroyModelMixin, viewsets.ReadOnlyModelViewSet):
    http_method_names = ('get', 'head', 'options', 'post', 'patch', 'delete')
    schema = ObservationPortalSchema(tags=['Proposals'])
    filter_backends = (DjangoFilterBackend, filters.OrderingFilter,)
    filterset_fields = ('proposal', 'semester')
    serializer_class = import_string(settings.SERIALIZERS['proposals']['TimeAllocation'])

    def get_queryset(self):
        if self.request.user.is_staff and self.request.user.profile.staff_view:
            return TimeAllocation.objects.all()
        else:
            return TimeAllocation.objects.filter(
                Q(proposal__users=self.request.user) | Q(proposal__sca__admin=self.request.user)
            ).distinct()

    def get_permissions(self):
        if self.action in ('create', 'destroy'):
            permission_classes = [IsAdminUser]
        elif self.action == 'partial_update':
            permission_classes = [IsAdminUser | CanModifySCATimeAllocations]
        else:
            permission_classes = [IsAuthenticated]
        return [permission() for permission in permission_classes]

    def perform_destroy(self, instance):
        # Deleting is the same as changing it to have no instrument types
        if instance.change_affects_requests(instance.semester, []):
            raise ValidationError(_('Cannot delete a time allocation that requests are using'))
        instance.delete()


class ProposalInviteViewSet(mixins.DestroyModelMixin, viewsets.ReadOnlyModelViewSet):
    http_method_names = ('get', 'head', 'options', 'delete')
    schema = ObservationPortalSchema(tags=['Proposals'])
    filter_backends = (DjangoFilterBackend, filters.OrderingFilter,)
    filterset_class = ProposalInviteFilter
    serializer_class = import_string(settings.SERIALIZERS['proposals']['ProposalInvite'])

    def get_queryset(self):
        if self.request.user.is_staff and self.request.user.profile.staff_view:
            return ProposalInvite.objects.all()
        else:
            proposals = self.request.user.proposal_set.filter(membership__role=Membership.PI)
            return ProposalInvite.objects.filter(Q(proposal__in=proposals) | Q(proposal__sca__admin=self.request.user))

    def get_permissions(self):
        if self.action == 'destroy':
            permission_classes = [IsPrincipleInvestigator | CanModifySCAMemberships]
        else:
            permission_classes = [IsAuthenticated]
        return [permission() for permission in permission_classes]

    def perform_destroy(self, instance):
        if instance.used is None:
            instance.delete()


class ProposalInviteCodeViewSet(viewsets.GenericViewSet):
    permission_classes = (IsAuthenticated,)
    schema = ObservationPortalSchema(tags=['Proposals'], empty_request=True)
    serializer_class = import_string(settings.SERIALIZERS['proposals']['ProposalInviteCode'])
    queryset = ProposalInvite.objects.all()
    lookup_field = 'code'
    lookup_value_regex = '[0-9a-f-]{36}'

    def retrieve(self, request, code=None):
        # Return the serialized proposal invite if it exists and is unused
        invite = self.get_object()
        if invite.used:
            return Response({'errors': [_('This invitation has already been used')]}, status=status.HTTP_400_BAD_REQUEST)
        response_serializer = self.get_response_serializer(invite)
        return Response(response_serializer.data, status=status.HTTP_200_OK)

    @action(detail=True, methods=['post'])
    def accept(self, request, code=None):
        # Create a Membership for the authenticated user on the proposal in this proposal invite
        # if it has not been used, and if the user isn't already a member of the proposal.
        invite = self.get_object()
        if Membership.objects.filter(proposal=invite.proposal, user=request.user).exists():
            return Response(
                {'errors': [_(f'You are already a member of proposal {invite.proposal}')]},
                status=status.HTTP_400_BAD_REQUEST
            )
        with transaction.atomic():
            # Claim the invite with a conditional update so concurrent requests can't both use it
            claimed = ProposalInvite.objects.filter(pk=invite.pk, used__isnull=True).update(used=timezone.now())
            if not claimed:
                return Response({'errors': [_('This invitation has already been used')]}, status=status.HTTP_400_BAD_REQUEST)
            Membership.objects.create(
                proposal=invite.proposal,
                user=request.user,
                role=invite.role,
                time_limit=invite.time_limit
            )
        response_serializer = self.get_response_serializer(
            {'message': _(f'You have been added to proposal {invite.proposal} as a {invite.get_role_display()}')}
        )
        return Response(response_serializer.data, status=status.HTTP_200_OK)

    def get_response_serializer(self, *args, **kwargs):
        serializers = {'accept': import_string(settings.SERIALIZERS['proposals']['ProposalInviteCodeAcceptResponse'])}
        return serializers.get(self.action, self.serializer_class)(*args, **kwargs)

    def get_endpoint_name(self):
        endpoint_names = {'retrieve': 'getProposalInviteByCode',
                          'accept': 'acceptProposalInvite'}
        return endpoint_names.get(self.action)


