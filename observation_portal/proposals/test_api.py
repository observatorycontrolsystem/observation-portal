from rest_framework.test import APITestCase
from rest_framework.authtoken.models import Token
from mixer.backend.django import mixer
from django.core import mail
from django.urls import reverse
from django_dramatiq.test import DramatiqTestCase
from datetime import datetime, timedelta
from django.utils import timezone
import uuid

from observation_portal.proposals.models import (
    Proposal, Membership, Semester, ProposalNotification, ProposalInvite, TimeAllocation,
    ScienceCollaborationAllocation, CollaborationAllocation
)
from observation_portal.accounts.test_utils import blend_user
from observation_portal.common.test_helpers import create_simple_requestgroup
from observation_portal.requestgroups.models import Window


class TestProposalApiList(APITestCase):
    def setUp(self):
        self.user = blend_user()
        self.proposals = mixer.cycle(3).blend(Proposal, tags=(t for t in [[], ['planets'], ['student', 'supernovae']]))
        mixer.cycle(3).blend(Membership, user=self.user, proposal=(p for p in self.proposals))

    def test_no_auth(self):
        response = self.client.get(reverse('api:proposals-list'))
        self.assertEqual(response.status_code, 403)

    def test_user_can_view_proposals(self):
        self.client.force_login(self.user)
        response = self.client.get(reverse('api:proposals-list'))
        for p in self.proposals:
            self.assertContains(response, p.id)

    def test_user_cannot_view_other_proposals(self):
        other_user = blend_user()
        self.client.force_login(other_user)
        response = self.client.get(reverse('api:proposals-list'))
        self.assertEqual(response.json()['count'], 0)

    def test_staff_can_view_own_proposals(self):
        admin_user = blend_user(user_params={'is_staff': True})
        proposals = mixer.cycle(3).blend(Proposal)
        mixer.cycle(3).blend(Membership, user=admin_user, proposal=(p for p in proposals))
        self.client.force_login(admin_user)
        response = self.client.get(reverse('api:proposals-list'))
        self.assertEqual(response.json()['count'], 3)
        for p in proposals:
            self.assertContains(response, p.id)

    def test_filter_proposals_on_multiple_ids(self):
        self.client.force_login(self.user)
        response = self.client.get(reverse('api:proposals-list') + f'?id={self.proposals[1].id}&id={self.proposals[0].id}')
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json()['count'], 2)
        self.assertContains(response, self.proposals[0].id)
        self.assertContains(response, self.proposals[1].id)
        self.assertNotContains(response, self.proposals[2].id)

    def test_staff_with_staff_view_set_can_view_all_proposals(self):
        admin_user = blend_user(user_params={'is_staff': True}, profile_params={'staff_view': True})
        self.client.force_login(admin_user)
        response = self.client.get(reverse('api:proposals-list'))
        for p in self.proposals:
            self.assertContains(response, p.id)

    def test_filter_for_tags(self):
        self.client.force_login(self.user)
        # Filter for proposals with the 'planets' tag
        response = self.client.get(reverse('api:proposals-list') + '?tags=planets')
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json()['count'], 1)
        self.assertEqual(response.json()['results'][0]['tags'], ['planets'])
        # Filter for proposals with either the 'planets' tag or the 'student' tag
        response = self.client.get(reverse('api:proposals-list') + '?tags=planets,student')
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json()['count'], 2)
        response_tags = []
        for result in response.json()['results']:
            response_tags.extend(result['tags'])
        self.assertTrue('planets' in response_tags)
        self.assertTrue('student' in response_tags)
        # Filter for two tags but where both come from a single proposal
        response = self.client.get(reverse('api:proposals-list') + '?tags=supernovae,student')
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json()['count'], 1)
        self.assertTrue('supernovae' in response.json()['results'][0]['tags'])
        self.assertTrue('student' in response.json()['results'][0]['tags'])
        # Get all tags
        response = self.client.get(reverse('api:proposals-list'))
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json()['count'], 3)

    def test_filter_for_sca(self):
        sca = mixer.blend(ScienceCollaborationAllocation)
        self.proposals[0].sca = sca
        self.proposals[0].save()
        self.proposals[2].sca = sca
        self.proposals[2].save()
        self.client.force_login(self.user)
        response = self.client.get(reverse('api:proposals-list') + f'?sca={sca.id}')
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json()['count'], 2)
        self.assertContains(response, self.proposals[0].id)
        self.assertContains(response, self.proposals[2].id)
        self.assertNotContains(response, self.proposals[1].id)

    def test_filter_for_sca_does_not_return_proposals_user_cannot_see(self):
        sca = mixer.blend(ScienceCollaborationAllocation)
        self.proposals[0].sca = sca
        self.proposals[0].save()
        other_proposal = mixer.blend(Proposal, sca=sca)
        self.client.force_login(self.user)
        response = self.client.get(reverse('api:proposals-list') + f'?sca={sca.id}')
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json()['count'], 1)
        self.assertContains(response, self.proposals[0].id)
        self.assertNotContains(response, other_proposal.id)

    def test_normal_user_sees_only_their_tags(self):
        mixer.blend(Proposal, tags=['secret'])
        self.client.force_login(self.user)
        response = self.client.get(reverse('api:proposals-tags'))
        expected_tags = ['student', 'planets', 'supernovae']
        self.assertEqual(len(response.json()), len(expected_tags))
        for expected_tag in expected_tags:
            self.assertTrue(expected_tag in response.json())

    def test_staff_user_with_staff_view_sees_all_tags(self):
        mixer.blend(Proposal, tags=['secret'])
        admin_user = blend_user(user_params={'is_staff': True}, profile_params={'staff_view': True})
        self.client.force_login(admin_user)
        response = self.client.get(reverse('api:proposals-tags'))
        expected_tags = ['student', 'planets', 'supernovae', 'secret']
        self.assertEqual(len(response.json()), len(expected_tags))
        for expected_tag in expected_tags:
            self.assertTrue(expected_tag in response.json())


class TestProposalApiDetail(APITestCase):
    def setUp(self):
        self.user = blend_user()
        self.proposal = mixer.blend(Proposal)
        mixer.blend(Membership, user=self.user, proposal=self.proposal)

    def test_no_auth(self):
        response = self.client.get(reverse('api:proposals-detail', kwargs={'pk': self.proposal.id}))
        self.assertEqual(response.status_code, 403)

    def test_user_can_view_proposal(self):
        self.client.force_login(self.user)
        response = self.client.get(reverse('api:proposals-detail', kwargs={'pk': self.proposal.id}))
        self.assertContains(response, self.proposal.id)
        self.assertFalse('users' in response.json())
        self.assertFalse('notes' in response.json())
        self.assertTrue('pis' in response.json())

    def test_user_cannot_view_other_proposal(self):
        other_user = blend_user()
        self.client.force_login(other_user)
        response = self.client.get(reverse('api:proposals-detail', kwargs={'pk': self.proposal.id}))
        self.assertEqual(response.status_code, 404)

    def test_staff_cannot_view_proposal(self):
        admin_user = blend_user(user_params={'is_staff': True})
        self.client.force_login(admin_user)
        response = self.client.get(reverse('api:proposals-detail', kwargs={'pk': self.proposal.id}))
        self.assertEqual(response.status_code, 404)

    def test_staff_with_staff_view_set_can_view_proposal(self):
        admin_user = blend_user(user_params={'is_staff': True}, profile_params={'staff_view': True})
        self.client.force_login(admin_user)
        response = self.client.get(reverse('api:proposals-detail', kwargs={'pk': self.proposal.id}))
        self.assertContains(response, self.proposal.id)


class TestUpdateProposalNotificationsApi(APITestCase):
    def setUp(self):
        self.user = blend_user()
        self.proposal = mixer.blend(Proposal)
        mixer.blend(Membership, user=self.user, proposal=self.proposal)
        self.client.force_login(self.user)

    def test_user_can_enable_notifications(self):
        self.assertEqual(self.user.proposalnotification_set.count(), 0)
        self.client.post(
            reverse('api:proposals-notification', kwargs={'pk': self.proposal.id}),
            data={'enabled': True},
        )
        self.assertEqual(self.user.proposalnotification_set.count(), 1)

    def test_user_can_disable_notifications(self):
        ProposalNotification.objects.create(user=self.user, proposal=self.proposal)
        self.client.post(
            reverse('api:proposals-notification', kwargs={'pk': self.proposal.id}),
            data={'enabled': False},
        )
        self.assertEqual(self.user.proposalnotification_set.count(), 0)

    def test_unauthenticated_user_cannot_do_anything(self):
        self.client.logout()
        response = self.client.post(
            reverse('api:proposals-notification', kwargs={'pk': self.proposal.id}),
            data={'enabled': False},
        )
        self.assertEqual(response.status_code, 403)

    def test_user_cannot_create_notification_on_other_proposal(self):
        other_user = blend_user()
        self.client.force_login(other_user)
        self.assertEqual(other_user.proposalnotification_set.count(), 0)
        response = self.client.post(
            reverse('api:proposals-notification', kwargs={'pk': self.proposal.id}),
            data={'enabled': True},
        )
        self.assertEqual(response.status_code, 404)
        self.assertEqual(other_user.proposalnotification_set.count(), 0)

    def test_staff_user_with_staff_view_set_can_enable_notification_on_any_proposal(self):
        staff_user = blend_user(user_params={'is_staff': True}, profile_params={'staff_view': True})
        self.client.force_login(staff_user)
        self.assertEqual(staff_user.proposalnotification_set.count(), 0)
        self.client.post(
            reverse('api:proposals-notification', kwargs={'pk': self.proposal.id}),
            data={'enabled': True},
        )
        self.assertEqual(staff_user.proposalnotification_set.count(), 1)

    def test_bad_data(self):
        self.assertEqual(self.user.proposalnotification_set.count(), 0)
        response = self.client.post(
            reverse('api:proposals-notification', kwargs={'pk': self.proposal.id}),
            data={'enabled': 'sure'},
        )
        self.assertEqual(response.status_code, 400)
        self.assertEqual(self.user.proposalnotification_set.count(), 0)


class TestSemesterApi(APITestCase):
    def setUp(self):
        self.semesters = mixer.cycle(3).blend(Semester, start=datetime(2016, 1, 1, tzinfo=timezone.utc),
                                              end=datetime(2016, 2, 1, tzinfo=timezone.utc))
        self.proposal = mixer.blend(Proposal, active=True, non_science=False)
        mixer.blend(Membership, proposal=self.proposal, user=blend_user(), role=Membership.PI)
        mixer.blend(TimeAllocation, semester=self.semesters[0], proposal=self.proposal, instrument_types=['1M0-SCICAM-SBIG'])

    def test_semester_list(self):
        response = self.client.get(reverse('api:semesters-list'))
        for semester in self.semesters:
            self.assertContains(response, semester.id)

    def test_semester_contains_filter(self):
        later_semester = mixer.blend(Semester, start=datetime(2017, 1, 1, tzinfo=timezone.utc),
                                     end=datetime(2017, 2, 1, tzinfo=timezone.utc))
        response = self.client.get(reverse('api:semesters-list') + '?semester_contains=2017-01-10')
        self.assertContains(response, later_semester.id)
        for semester in self.semesters:
            self.assertNotContains(response, semester.id)

    def test_semester_contains_nonsense_param(self):
        response = self.client.get(reverse('api:semesters-list') + '?semester_contains=icantmakedates')
        for semester in self.semesters:
            self.assertContains(response, semester.id)

    def test_no_semester_contains_filter(self):
        response = self.client.get(reverse('api:semesters-list') + '?semester_contains=2018-01-10')
        self.assertEqual(response.json()['count'], 0)

    def test_semester_detail(self):
        response = self.client.get(reverse('api:semesters-detail', kwargs={'pk': self.semesters[0].id}))
        self.assertContains(response, self.semesters[0].id)

    def test_staff_can_get_semester_timallocations(self):
        self.client.force_login(blend_user(user_params={'is_staff': True}))
        response = self.client.get(reverse('api:semesters-timeallocations', kwargs={'pk': self.semesters[0].id}))
        self.assertEqual(response.status_code, 200)
        self.assertEqual(len(response.json()), 1)
        self.assertEqual(response.json()[0]['proposal']['id'], self.proposal.id)

    def test_unauthenticated_user_cannot_get_semester_timeallocations(self):
        response = self.client.get(reverse('api:semesters-timeallocations', kwargs={'pk': self.semesters[0].id}))
        self.assertEqual(response.status_code, 403)

    def test_non_staff_user_cannot_get_semester_timeallocations(self):
        self.client.force_login(blend_user())
        response = self.client.get(reverse('api:semesters-timeallocations', kwargs={'pk': self.semesters[0].id}))
        self.assertEqual(response.status_code, 403)

    def test_get_semester_proposals(self):
        response = self.client.get(reverse('api:semesters-proposals', kwargs={'pk': self.semesters[0].id}))
        self.assertEqual(response.status_code, 200)
        self.assertEqual(len(response.json()), 1)
        self.assertEqual(response.json()[0]['id'], self.proposal.id)

    def test_get_semester_proposals_only_returns_active(self):
        self.proposal.active = False
        self.proposal.save()
        response = self.client.get(reverse('api:semesters-proposals', kwargs={'pk': self.semesters[0].id}))
        self.assertEqual(response.status_code, 200)
        self.assertEqual(len(response.json()), 0)

    def test_get_semester_proposals_only_returns_science_proposals(self):
        self.proposal.non_science = True
        self.proposal.save()
        response = self.client.get(reverse('api:semesters-proposals', kwargs={'pk': self.semesters[0].id}))
        self.assertEqual(response.status_code, 200)
        self.assertEqual(len(response.json()), 0)


class TestMembershipLimitApi(APITestCase):
    def setUp(self):
        self.proposal = mixer.blend(Proposal)
        self.pi_user = blend_user()
        self.ci_user_1 = blend_user()
        self.ci_user_2 = blend_user()
        Membership.objects.create(user=self.pi_user, proposal=self.proposal, role=Membership.PI, time_limit=0)
        Membership.objects.create(user=self.ci_user_1, proposal=self.proposal, role=Membership.CI, time_limit=0)
        Membership.objects.create(user=self.ci_user_2, proposal=self.proposal, role=Membership.CI, time_limit=0)

    def test_set_limit(self):
        self.client.force_login(self.pi_user)
        membership_1 = self.ci_user_1.membership_set.first()
        membership_2 = self.ci_user_2.membership_set.first()
        response = self.client.post(
            reverse('api:memberships-limit', kwargs={'pk': membership_1.id}),
            data={'time_limit_hours': 1}
        )
        membership_1.refresh_from_db()
        membership_2.refresh_from_db()
        self.assertEqual(response.status_code, 200)
        self.assertEqual(membership_1.time_limit, 3600)
        self.assertEqual(membership_2.time_limit, 0)

    def test_cannot_set_limits_on_other_proposal(self):
        self.client.force_login(self.pi_user)
        other_user = blend_user()
        other_proposal = mixer.blend(Proposal)
        other_membership = Membership.objects.create(
            user=other_user, proposal=other_proposal, role=Membership.CI, time_limit=-1
        )
        response = self.client.post(
            reverse('api:memberships-limit', kwargs={'pk': other_membership.id}),
            data={'time_limit_hours': 300},
        )
        other_membership.refresh_from_db()
        self.assertEqual(response.status_code, 404)
        self.assertEqual(other_membership.time_limit, -1)

    def test_set_bad_time_limit(self):
        self.client.force_login(self.pi_user)
        membership = self.ci_user_1.membership_set.first()
        response = self.client.post(
            reverse('api:memberships-limit', kwargs={'pk': membership.id}),
            data={'time_limit_hours': ''}
        )
        membership.refresh_from_db()
        self.assertEqual(membership.time_limit, 0)
        self.assertContains(response, 'time_limit_hours', status_code=400)

    def test_membership_id_does_not_exist(self):
        self.client.force_login(self.pi_user)
        response = self.client.post(
            reverse('api:memberships-limit', kwargs={'pk': 12345678}),
            data={'time_limit_hours': 1},
        )
        self.assertEqual(response.status_code, 404)

    def test_ci_cannot_set_limit(self):
        self.client.force_login(self.ci_user_1)
        membership = self.ci_user_1.membership_set.first()
        response = self.client.post(
            reverse('api:memberships-limit', kwargs={'pk': membership.id}),
            data={'time_limit_hours': 1000},
        )
        membership.refresh_from_db()
        self.assertEqual(response.status_code, 403)
        self.assertEqual(membership.time_limit, 0)

    def test_nonmember_cannot_set_limit(self):
        self.client.force_login(blend_user())
        membership = self.ci_user_1.membership_set.first()
        response = self.client.post(
            reverse('api:memberships-limit', kwargs={'pk': membership.id}),
            data={'time_limit_hours': 5},
        )
        membership.refresh_from_db()
        self.assertEqual(response.status_code, 404)
        self.assertEqual(membership.time_limit, 0)

    def test_must_be_authenticated_to_set_limits(self):
        response = self.client.post(
            reverse('api:memberships-limit', kwargs={'pk': self.ci_user_1.id}),
            data={'time_limit_hours': 1},
        )
        self.assertEqual(response.status_code, 403)

    def test_set_no_limit(self):
        self.client.force_login(self.pi_user)
        membership = self.ci_user_1.membership_set.first()
        response = self.client.post(
            reverse('api:memberships-limit', kwargs={'pk': membership.id}),
            data={'time_limit_hours': -1},
        )
        membership.refresh_from_db()
        self.assertEqual(response.status_code, 200)
        self.assertEqual(membership.time_limit, -1)

    def test_any_negative_limit_is_set_as_no_limit(self):
        self.client.force_login(self.pi_user)
        membership = self.ci_user_1.membership_set.first()
        for time_limit_hours in [-5, -0.5]:
            response = self.client.post(
                reverse('api:memberships-limit', kwargs={'pk': membership.id}),
                data={'time_limit_hours': time_limit_hours},
            )
            membership.refresh_from_db()
            self.assertEqual(response.status_code, 200)
            self.assertEqual(membership.time_limit, -1)

    def test_cannot_set_the_limit_on_pi_membership(self):
        self.client.force_login(self.pi_user)
        membership = self.pi_user.membership_set.first()
        response = self.client.post(
            reverse('api:memberships-limit', kwargs={'pk': membership.id}),
            data={'time_limit_hours': -1},
        )
        membership.refresh_from_db()
        self.assertContains(response, 'You cannot set the limit on a PI membership', status_code=400)
        self.assertEqual(membership.time_limit, 0)


class TestGlobalMembershipLimitApi(APITestCase):
    def setUp(self) -> None:
        self.proposal = mixer.blend(Proposal)
        self.pi_user = blend_user()
        self.ci_user_1 = blend_user()
        self.ci_user_2 = blend_user()
        Membership.objects.create(user=self.pi_user, proposal=self.proposal, role=Membership.PI, time_limit=0)
        Membership.objects.create(user=self.ci_user_1, proposal=self.proposal, role=Membership.CI, time_limit=0)
        Membership.objects.create(user=self.ci_user_2, proposal=self.proposal, role=Membership.CI, time_limit=0)

    def test_pi_can_set_globallimit(self):
        self.client.force_login(self.pi_user)
        response = self.client.post(
            reverse('api:proposals-globallimit', kwargs={'pk': self.proposal.id}),
            data={'time_limit_hours': 3}
        )
        self.assertContains(response, 'All CI time limits set')
        self.assertEqual(Membership.objects.filter(role=Membership.PI).first().time_limit, 0)
        for membership in Membership.objects.filter(role=Membership.CI):
            self.assertEqual(membership.time_limit, 3 * 3600)
            latest_history = membership.history.latest()
            self.assertEqual(latest_history.history_user, self.pi_user)
            self.assertEqual(latest_history.diff_against(latest_history.prev_record).changed_fields, ['time_limit'])

    def test_any_negative_globallimit_is_set_as_no_limit(self):
        self.client.force_login(self.pi_user)
        for time_limit_hours in [-5, -0.5]:
            response = self.client.post(
                reverse('api:proposals-globallimit', kwargs={'pk': self.proposal.id}),
                data={'time_limit_hours': time_limit_hours}
            )
            self.assertEqual(response.status_code, 200)
            self.assertEqual(Membership.objects.filter(role=Membership.PI).first().time_limit, 0)
            for membership in Membership.objects.filter(role=Membership.CI):
                self.assertEqual(membership.time_limit, -1)

    def test_pi_cannot_set_globallimit_on_other_proposal(self):
        other_proposal = mixer.blend(Proposal)
        other_user = blend_user()
        other_membership = mixer.blend(Membership, user=other_user, proposal=other_proposal, role=Membership.CI)
        self.client.force_login(self.pi_user)
        response = self.client.post(
            reverse('api:proposals-globallimit', kwargs={'pk': other_proposal.id}),
            data={'time_limit_hours': 3}
        )
        other_membership.refresh_from_db()
        self.assertEqual(response.status_code, 404)
        self.assertEqual(other_membership.time_limit, -1)

    def test_ci_cannot_set_globallimit(self):
        self.client.force_login(self.ci_user_1)
        response = self.client.post(
            reverse('api:proposals-globallimit', kwargs={'pk': self.proposal.id}),
            data={'time_limit_hours': 3}
        )
        self.assertEqual(response.status_code, 403)
        for membership in Membership.objects.all():
            self.assertEqual(membership.time_limit, 0)

    def test_nonmember_cannot_set_globallimit(self):
        self.client.force_login(blend_user())
        response = self.client.post(
            reverse('api:proposals-globallimit', kwargs={'pk': self.proposal.id}),
            data={'time_limit_hours': 3}
        )
        self.assertEqual(response.status_code, 404)
        for membership in Membership.objects.all():
            self.assertEqual(membership.time_limit, 0)

    def test_unauthenticated_cannot_set_global_limit(self):
        response = self.client.post(
            reverse('api:proposals-globallimit', kwargs={'pk': self.proposal.id}),
            data={'time_limit_hours': 3}
        )
        self.assertEqual(response.status_code, 403)
        for membership in Membership.objects.all():
            self.assertEqual(membership.time_limit, 0)

    def test_bad_time_limit(self):
        self.client.force_login(self.pi_user)
        response = self.client.post(
            reverse('api:proposals-globallimit', kwargs={'pk': self.proposal.id}),
            data={'time_limit_hours': None}
        )
        self.assertContains(response, 'time_limit_hours', status_code=400)
        for membership in Membership.objects.all():
            self.assertEqual(membership.time_limit, 0)

    def test_set_no_globallimit(self):
        self.client.force_login(self.pi_user)
        response = self.client.post(
            reverse('api:proposals-globallimit', kwargs={'pk': self.proposal.id}),
            data={'time_limit_hours': -1}
        )
        self.assertEqual(response.status_code, 200)
        for membership in Membership.objects.filter(role=Membership.CI):
            self.assertEqual(membership.time_limit, -1)


class TestProposalInvitesListApi(APITestCase):
    def setUp(self) -> None:
        self.pi_user = blend_user()
        self.ci_user = blend_user()
        self.first_proposal = mixer.blend(Proposal)
        self.second_proposal = mixer.blend(Proposal)
        self.third_proposal = mixer.blend(Proposal)
        for proposal in [self.first_proposal, self.second_proposal]:
            Membership.objects.create(user=self.pi_user, proposal=proposal, role=Membership.PI)
            Membership.objects.create(user=self.ci_user, proposal=proposal, role=Membership.CI)
            mixer.cycle(3).blend(ProposalInvite, proposal=proposal, used=None, sent=timezone.now())
        mixer.cycle(3).blend(ProposalInvite, proposal=self.third_proposal)

    def test_staff_with_staff_view_can_see_all_proposal_invites(self):
        self.client.force_login(blend_user(user_params={'is_staff': True}, profile_params={'staff_view': True}))
        response = self.client.get(reverse('api:invitations-list'))
        self.assertEqual(response.status_code, 200)
        self.assertEqual(len(response.json()['results']), 9)

    def test_pi_can_see_proposal_invites(self):
        self.client.force_login(self.pi_user)
        response = self.client.get(reverse('api:invitations-list'))
        self.assertEqual(response.status_code, 200)
        self.assertEqual(len(response.json()['results']), 6)
        for invite in response.json()['results']:
            self.assertTrue(invite['proposal'] in [self.first_proposal.id, self.second_proposal.id])

    def test_pi_can_see_proposal_invites_for_a_proposal(self):
        self.client.force_login(self.pi_user)
        response = self.client.get(reverse('api:invitations-list') + '?proposal=' + self.first_proposal.id)
        self.assertEqual(response.status_code, 200)
        self.assertEqual(len(response.json()['results']), 3)
        for invite in response.json()['results']:
            self.assertEqual(invite['proposal'], self.first_proposal.id)

    def test_pi_can_filter_for_pending_invitations(self):
        self.client.force_login(self.pi_user)
        response = self.client.get(reverse('api:invitations-list') + '?pending=true')
        self.assertEqual(response.status_code, 200)
        self.assertEqual(len(response.json()['results']), 6)
        proposalinvite = self.first_proposal.proposalinvite_set.first()
        proposalinvite.used = timezone.now()
        proposalinvite.save()
        response = self.client.get(reverse('api:invitations-list') + '?pending=true')
        self.assertEqual(response.status_code, 200)
        self.assertEqual(len(response.json()['results']), 5)
        response = self.client.get(reverse('api:invitations-list') + '?pending=false')
        self.assertEqual(response.status_code, 200)
        self.assertEqual(len(response.json()['results']), 1)
        self.assertEqual(response.json()['results'][0]['id'], proposalinvite.id)

    def test_unauthenticated_user_not_allowed(self):
        response = self.client.get(reverse('api:invitations-list'))
        self.assertEqual(response.status_code, 403)

    def test_ci_cannot_see_proposal_invites(self):
        self.client.force_login(self.ci_user)
        response = self.client.get(reverse('api:invitations-list'))
        self.assertEqual(response.status_code, 200)
        self.assertEqual(len(response.json()['results']), 0)

    def test_nonmember_cannot_see_proposal_invites(self):
        self.client.force_login(blend_user())
        response = self.client.get(reverse('api:invitations-list'))
        self.assertEqual(response.status_code, 200)
        self.assertEqual(len(response.json()['results']), 0)

    def test_post_not_allowed(self):
        self.client.force_login(blend_user())
        response = self.client.post(reverse('api:invitations-list'))
        self.assertEqual(response.status_code, 405)


class TestProposalInviteCreateApi(APITestCase):
    def setUp(self):
        self.proposal = mixer.blend(Proposal)
        self.pi_user = blend_user()
        self.ci_user = blend_user()
        Membership.objects.create(user=self.pi_user, proposal=self.proposal, role=Membership.PI)
        Membership.objects.create(user=self.ci_user, proposal=self.proposal, role=Membership.CI)

    def test_unauthenticated_user_not_allowed(self):
        response = self.client.post(reverse('api:proposals-invite', kwargs={'pk': 'someproposal'}))
        self.assertEqual(response.status_code, 403)

    def test_pi_can_send_invite(self):
        self.client.force_login(self.pi_user)
        response = self.client.post(
            reverse('api:proposals-invite', kwargs={'pk': self.proposal.id}),
            data={'emails': ['rick@getschwifty.com']}
        )
        self.assertTrue(ProposalInvite.objects.filter(email='rick@getschwifty.com', proposal=self.proposal).exists())
        self.assertEqual(response.status_code, 200)

    def test_pi_can_send_multiple_invites(self):
        self.client.force_login(self.pi_user)
        response = self.client.post(
            reverse('api:proposals-invite', kwargs={'pk': self.proposal.id}),
            data={'emails': ['rick@getschwifty.com', 'morty@globbitygook.com']},
        )
        self.assertTrue(ProposalInvite.objects.filter(email='rick@getschwifty.com', proposal=self.proposal).exists())
        self.assertTrue(ProposalInvite.objects.filter(email='morty@globbitygook.com', proposal=self.proposal).exists())
        self.assertEqual(response.status_code, 200)

    def test_cannot_invite_to_other_proposal(self):
        self.client.force_login(blend_user())
        response = self.client.post(
            reverse('api:proposals-invite', kwargs={'pk': self.proposal.id}),
            data={'emails': ['nefarious@evil.com']},
        )
        self.assertEqual(response.status_code, 404)
        self.assertFalse(ProposalInvite.objects.filter(email='nefarious@evil.com', proposal=self.proposal).exists())

    def test_ci_cannot_send_invite(self):
        self.client.force_login(self.ci_user)
        response = self.client.post(
            reverse('api:proposals-invite', kwargs={'pk': self.proposal.id}),
            data={'emails': ['nefarious@evil.com']},
        )
        self.assertEqual(response.status_code, 403)
        self.assertFalse(ProposalInvite.objects.filter(email='nefarious@evil.com', proposal=self.proposal).exists())

    def test_invalid_email(self):
        self.client.force_login(self.pi_user)
        response = self.client.post(
            reverse('api:proposals-invite', kwargs={'pk': self.proposal.id}),
            data={'emails': ['notanemailaddress']},
        )
        self.assertFalse(ProposalInvite.objects.filter(email='notanemailaddress', proposal=self.proposal).exists())
        self.assertContains(response, 'Enter a valid email address', status_code=400)

    def test_pi_cannot_invite_themselves_as_coi(self):
        self.client.force_login(self.pi_user)
        response = self.client.post(
            reverse('api:proposals-invite', kwargs={'pk': self.proposal.id}),
            data={'emails': [self.pi_user.email]},
        )
        self.assertFalse(ProposalInvite.objects.filter(email=self.pi_user.email, proposal=self.proposal).exists())
        self.assertContains(
            response, f'You cannot invite yourself ({self.pi_user.email}) to be a Co-Investigator', status_code=400
        )

    def test_cannot_invite_user_that_is_already_member(self):
        self.client.force_login(self.pi_user)
        response = self.client.post(
            reverse('api:proposals-invite', kwargs={'pk': self.proposal.id}),
            data={'emails': [self.ci_user.email]},
        )
        self.assertFalse(ProposalInvite.objects.filter(email=self.ci_user.email, proposal=self.proposal).exists())
        self.assertContains(
            response, f'User with email {self.ci_user.email} is already a member of this proposal', status_code=400
        )

    def test_inviting_a_user_that_already_exists_creates_membership(self):
        self.client.force_login(self.pi_user)
        user = blend_user()
        time_limit = 5
        response = self.client.post(
            reverse('api:proposals-invite', kwargs={'pk': self.proposal.id}),
            data={'emails': [user.email], 'time_limit': time_limit},
        )
        self.assertEqual(response.status_code, 200)
        self.assertFalse(ProposalInvite.objects.filter(email=user.email, proposal=self.proposal).exists())
        self.assertTrue(Membership.objects.filter(user=user, proposal=self.proposal, role=Membership.CI).exists())
        membership = Membership.objects.get(user=user, proposal=self.proposal, role=Membership.CI)
        self.assertEqual(membership.time_limit, time_limit)

    def test_invite_must_have_valid_time_limit(self):
        self.client.force_login(self.pi_user)
        user = blend_user()
        time_limit = -5
        response = self.client.post(
            reverse('api:proposals-invite', kwargs={'pk': self.proposal.id}),
            data={'emails': [user.email], 'time_limit': time_limit},
        )
        self.assertFalse(ProposalInvite.objects.filter(email=user.email, proposal=self.proposal).exists())
        self.assertContains(
            response, 'Field time_limit must either be a positive integer or -1 (no limit)', status_code=400
        )

    def test_inviting_user_that_already_has_a_pending_invite_updates_sent_time(self):
        email = 'invite@me.com'
        initial_sent_time = timezone.now() - timedelta(days=1)
        proposal_invite = mixer.blend(
            ProposalInvite,
            sent=initial_sent_time,
            proposal=self.proposal,
            used=None,
            role=Membership.CI,
            email=email
        )
        time_limit = 3
        self.client.force_login(self.pi_user)
        response = self.client.post(
            reverse('api:proposals-invite', kwargs={'pk': self.proposal.id}),
            data={'emails': [email], 'time_limit': time_limit},
        )
        self.assertEqual(response.status_code, 200)
        proposal_invite.refresh_from_db()
        self.assertTrue(ProposalInvite.objects.filter(pk=proposal_invite.id).exists())
        self.assertGreater(proposal_invite.sent, initial_sent_time)
        self.assertEqual(proposal_invite.time_limit, time_limit)


class TestProposalInviteDetailApi(APITestCase):
    def setUp(self):
        self.pi_user = blend_user()
        self.ci_user = blend_user()
        proposal = mixer.blend(Proposal)
        Membership.objects.create(user=self.pi_user, proposal=proposal, role=Membership.PI)
        Membership.objects.create(user=self.ci_user, proposal=proposal, role=Membership.CI)
        self.proposal_invite = ProposalInvite.objects.create(
            proposal=proposal,
            role=Membership.CI,
            email='inviteme@example.com',
            sent=timezone.now(),
            used=None
        )

    def test_put_not_allowed(self):
        self.client.force_login(blend_user())
        response = self.client.put(reverse('api:invitations-detail', kwargs={'pk': self.proposal_invite.id}))
        self.assertEqual(response.status_code, 405)

    def test_patch_not_allowed(self):
        self.client.force_login(blend_user())
        response = self.client.patch(reverse('api:invitations-detail', kwargs={'pk': self.proposal_invite.id}))
        self.assertEqual(response.status_code, 405)

    def test_unauthenticated_user_not_allowed_to_delete_invitation(self):
        response = self.client.delete(reverse('api:invitations-detail', kwargs={'pk': 12345}))
        self.assertEqual(response.status_code, 403)

    def test_pi_can_see_invitation(self):
        self.client.force_login(self.pi_user)
        response = self.client.get(reverse('api:invitations-detail', kwargs={'pk': self.proposal_invite.id}))
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json()['id'], self.proposal_invite.id)

    def test_ci_cannot_see_invitation(self):
        self.client.force_login(self.ci_user)
        response = self.client.get(reverse('api:invitations-detail', kwargs={'pk': self.proposal_invite.id}))
        self.assertEqual(response.status_code, 404)

    def test_unauthenticated_not_allowed_to_see_invitation(self):
        response = self.client.get(reverse('api:invitations-detail', kwargs={'pk': self.proposal_invite.id}))
        self.assertEqual(response.status_code, 403)

    def test_nonmember_cannot_see_invitation(self):
        self.client.force_login(blend_user())
        response = self.client.get(reverse('api:invitations-detail', kwargs={'pk': self.proposal_invite.id}))
        self.assertEqual(response.status_code, 404)

    def test_pi_can_delete_invitation(self):
        self.client.force_login(self.pi_user)
        self.assertTrue(ProposalInvite.objects.filter(pk=self.proposal_invite.id).exists())
        response = self.client.delete(reverse('api:invitations-detail', kwargs={'pk': self.proposal_invite.id}))
        self.assertEqual(response.status_code, 204)
        self.assertFalse(ProposalInvite.objects.filter(pk=self.proposal_invite.id).exists())

    def test_ci_cannot_delete_invitation(self):
        self.client.force_login(self.ci_user)
        response = self.client.delete(reverse('api:invitations-detail', kwargs={'pk': self.proposal_invite.id}))
        self.assertEqual(response.status_code, 404)
        self.assertTrue(ProposalInvite.objects.filter(pk=self.proposal_invite.id).exists())

    def test_nonmember_cannot_delete_invitation(self):
        self.client.force_login(blend_user())
        response = self.client.delete(reverse('api:invitations-detail', kwargs={'pk': self.proposal_invite.id}))
        self.assertEqual(response.status_code, 404)
        self.assertTrue(ProposalInvite.objects.filter(pk=self.proposal_invite.id).exists())

    def test_staff_cannot_delete_invitation(self):
        self.client.force_login(blend_user(user_params={'is_staff': True}, profile_params={'staff_view': True}))
        response = self.client.delete(reverse('api:invitations-detail', kwargs={'pk': self.proposal_invite.id}))
        self.assertEqual(response.status_code, 403)
        self.assertTrue(ProposalInvite.objects.filter(pk=self.proposal_invite.id).exists())

    def test_invitation_that_has_been_used_will_not_be_deleted(self):
        self.proposal_invite.used = timezone.now()
        self.proposal_invite.save()
        self.client.force_login(self.pi_user)
        response = self.client.delete(reverse('api:invitations-detail', kwargs={'pk': self.proposal_invite.id}))
        self.assertEqual(response.status_code, 204)
        self.assertTrue(ProposalInvite.objects.filter(pk=self.proposal_invite.id).exists())


class TestProposalInviteCodeApi(APITestCase):
    def setUp(self):
        self.pi_user = blend_user()
        self.ci_user = blend_user()
        self.proposal = mixer.blend(Proposal)
        Membership.objects.create(user=self.pi_user, proposal=self.proposal, role=Membership.PI)
        Membership.objects.create(user=self.ci_user, proposal=self.proposal, role=Membership.CI)
        self.proposal_invite = ProposalInvite.objects.create(
            proposal=self.proposal,
            role=Membership.CI,
            email='inviteme@example.com',
            time_limit=3600,
            sent=timezone.now(),
            used=None
        )
        self.detail_url = reverse('api:invitation-codes-detail', kwargs={'code': self.proposal_invite.code})
        self.accept_url = reverse('api:invitation-codes-accept', kwargs={'code': self.proposal_invite.code})

    def test_unauthenticated_not_allowed_to_see_invitation(self):
        response = self.client.get(self.detail_url)
        self.assertEqual(response.status_code, 403)

    def test_user_can_see_invitation(self):
        self.client.force_login(blend_user())
        response = self.client.get(self.detail_url)
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json(), {
            'proposal': self.proposal_invite.proposal.id,
            'proposal_title': self.proposal_invite.proposal.title,
            'role': self.proposal_invite.role,
            'time_limit': self.proposal_invite.time_limit
        })

    def test_seeing_invitation_does_not_use_it(self):
        self.client.force_login(blend_user())
        self.client.get(self.detail_url)
        self.proposal_invite.refresh_from_db()
        self.assertIsNone(self.proposal_invite.used)

    def test_used_invitation_cannot_be_seen(self):
        self.proposal_invite.used = timezone.now()
        self.proposal_invite.save()
        self.client.force_login(blend_user())
        response = self.client.get(self.detail_url)
        self.assertEqual(response.status_code, 400)
        self.assertIn('already been used', response.json()['errors'][0])

    def test_unknown_code_not_found(self):
        self.client.force_login(blend_user())
        response = self.client.get(reverse('api:invitation-codes-detail', kwargs={'code': uuid.uuid4()}))
        self.assertEqual(response.status_code, 404)

    def test_malformed_code_not_found(self):
        self.client.force_login(blend_user())
        response = self.client.get(self.detail_url.replace(str(self.proposal_invite.code), 'not-a-code'))
        self.assertEqual(response.status_code, 404)

    def test_delete_not_allowed(self):
        self.client.force_login(self.pi_user)
        response = self.client.delete(self.detail_url)
        self.assertEqual(response.status_code, 405)
        self.assertTrue(ProposalInvite.objects.filter(pk=self.proposal_invite.id).exists())

    def test_unauthenticated_not_allowed_to_accept_invitation(self):
        response = self.client.post(self.accept_url)
        self.assertEqual(response.status_code, 403)
        self.proposal_invite.refresh_from_db()
        self.assertIsNone(self.proposal_invite.used)

    def test_get_not_allowed_to_accept_invitation(self):
        self.client.force_login(blend_user())
        response = self.client.get(self.accept_url)
        self.assertEqual(response.status_code, 405)
        self.proposal_invite.refresh_from_db()
        self.assertIsNone(self.proposal_invite.used)

    def test_user_can_accept_invitation(self):
        user = blend_user()
        self.client.force_login(user)
        response = self.client.post(self.accept_url)
        self.assertEqual(response.status_code, 200)
        self.assertIn(self.proposal.id, response.json()['message'])
        membership = Membership.objects.get(proposal=self.proposal, user=user)
        self.assertEqual(membership.role, Membership.CI)
        self.assertEqual(membership.time_limit, 3600)
        self.assertEqual(membership.history.get().history_user, user)
        self.proposal_invite.refresh_from_db()
        self.assertIsNotNone(self.proposal_invite.used)

    def test_user_can_accept_principal_investigator_invitation(self):
        pi_invite = ProposalInvite.objects.create(
            proposal=self.proposal, role=Membership.PI, email='invitepi@example.com', time_limit=-1,
            sent=timezone.now(), used=None
        )
        user = blend_user()
        self.client.force_login(user)
        response = self.client.post(reverse('api:invitation-codes-accept', kwargs={'code': pi_invite.code}))
        self.assertEqual(response.status_code, 200)
        self.assertIn('Principal Investigator', response.json()['message'])
        membership = Membership.objects.get(proposal=self.proposal, user=user)
        self.assertEqual(membership.role, Membership.PI)
        self.assertEqual(membership.time_limit, -1)

    def test_used_invitation_cannot_be_accepted(self):
        self.client.force_login(blend_user())
        self.client.post(self.accept_url)
        other_user = blend_user()
        self.client.force_login(other_user)
        response = self.client.post(self.accept_url)
        self.assertEqual(response.status_code, 400)
        self.assertIn('already been used', response.json()['errors'][0])
        self.assertFalse(Membership.objects.filter(proposal=self.proposal, user=other_user).exists())

    def test_existing_member_cannot_accept_invitation(self):
        self.client.force_login(self.ci_user)
        response = self.client.post(self.accept_url)
        self.assertEqual(response.status_code, 400)
        self.assertIn('already a member', response.json()['errors'][0])
        self.assertEqual(Membership.objects.get(proposal=self.proposal, user=self.ci_user).time_limit, -1)
        self.proposal_invite.refresh_from_db()
        self.assertIsNone(self.proposal_invite.used)

    def test_pi_accepting_invitation_keeps_pi_role(self):
        self.client.force_login(self.pi_user)
        response = self.client.post(self.accept_url)
        self.assertEqual(response.status_code, 400)
        self.assertEqual(Membership.objects.get(proposal=self.proposal, user=self.pi_user).role, Membership.PI)
        self.proposal_invite.refresh_from_db()
        self.assertIsNone(self.proposal_invite.used)

    def test_accept_unknown_code_not_found(self):
        self.client.force_login(blend_user())
        response = self.client.post(reverse('api:invitation-codes-accept', kwargs={'code': uuid.uuid4()}))
        self.assertEqual(response.status_code, 404)


class TestMembershipDetailApi(APITestCase):
    def setUp(self):
        self.pi_user = blend_user()
        self.ci_user_1 = blend_user()
        self.ci_user_2 = blend_user()
        self.proposal = mixer.blend(Proposal)
        self.pim = mixer.blend(Membership, user=self.pi_user, role=Membership.PI, proposal=self.proposal)
        self.cim_1 = mixer.blend(Membership, user=self.ci_user_1, role=Membership.CI, proposal=self.proposal)
        self.cim_2 = mixer.blend(Membership, user=self.ci_user_2, role=Membership.CI, proposal=self.proposal)

    def test_pi_cannot_patch_membership(self):
        self.client.force_login(self.pi_user)
        response = self.client.patch(
            reverse('api:memberships-detail', kwargs={'pk': self.cim_1.id}), data={'role': Membership.PI}
        )
        self.assertEqual(response.status_code, 403)
        self.cim_1.refresh_from_db()
        self.assertEqual(self.cim_1.role, Membership.CI)

    def test_put_not_allowed(self):
        self.client.force_login(self.pi_user)
        response = self.client.put(reverse('api:memberships-detail', kwargs={'pk': self.cim_1.id}))
        self.assertEqual(response.status_code, 405)

    def test_unauthenticated_user_get_not_allowed(self):
        response = self.client.get(reverse('api:memberships-detail', kwargs={'pk': 12345}))
        self.assertEqual(response.status_code, 403)

    def test_unauthenticated_user_delete_not_allowed(self):
        response = self.client.delete(reverse('api:memberships-detail', kwargs={'pk': 12345}))
        self.assertEqual(response.status_code, 403)

    def test_pi_can_see_ci_membership(self):
        self.client.force_login(self.pi_user)
        response = self.client.get(reverse('api:memberships-detail', kwargs={'pk': self.cim_1.id}))
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json()['id'], self.cim_1.id)

    def test_ci_can_see_own_membership(self):
        self.client.force_login(self.ci_user_1)
        response = self.client.get(reverse('api:memberships-detail', kwargs={'pk': self.cim_1.id}))
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json()['id'], self.cim_1.id)

    def test_ci_cannot_see_other_ci_membership(self):
        self.client.force_login(self.ci_user_1)
        response = self.client.get(reverse('api:memberships-detail', kwargs={'pk': self.cim_2.id}))
        self.assertEqual(response.status_code, 404)

    def test_nonmember_cannot_see_membership(self):
        self.client.force_login(blend_user())
        response = self.client.get(reverse('api:memberships-detail', kwargs={'pk': self.cim_1.id}))
        self.assertEqual(response.status_code, 404)

    def test_staff_with_staff_view_can_see_membership(self):
        self.client.force_login(blend_user(user_params={'is_staff': True}, profile_params={'staff_view': True}))
        response = self.client.get(reverse('api:memberships-detail', kwargs={'pk': self.cim_1.id}))
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json()['id'], self.cim_1.id)

    def test_pi_can_delete_ci(self):
        self.client.force_login(self.pi_user)
        self.assertEqual(self.proposal.membership_set.count(), 3)
        self.assertTrue(
            Membership.objects.filter(proposal=self.proposal, user=self.cim_1.user, role=Membership.CI).exists()
        )
        response = self.client.delete(reverse('api:memberships-detail', kwargs={'pk': self.cim_1.id}))
        self.assertEqual(response.status_code, 204)
        self.assertEqual(self.proposal.membership_set.count(), 2)
        self.assertFalse(
            Membership.objects.filter(proposal=self.proposal, user=self.cim_1.user, role=Membership.CI).exists()
        )
        deleted_history = Membership.history.get(id=self.cim_1.id, history_type='-')
        self.assertEqual(deleted_history.history_user, self.pi_user)
        self.assertEqual(deleted_history.user, self.ci_user_1)

    def test_ci_cannot_delete_other_ci(self):
        other_user = blend_user()
        other_cim = mixer.blend(Membership, user=other_user, proposal=self.proposal, role=Membership.CI)
        self.client.force_login(self.ci_user_1)
        self.assertEqual(self.proposal.membership_set.count(), 4)
        response = self.client.delete(reverse('api:memberships-detail', kwargs={'pk': other_cim.id}))
        self.assertEqual(response.status_code, 404)
        self.assertEqual(self.proposal.membership_set.count(), 4)
        self.assertTrue(Membership.objects.filter(proposal=self.proposal, role=Membership.CI, user=other_user).exists())

    def test_ci_cannot_delete_own_membership(self):
        self.client.force_login(self.ci_user_1)
        self.assertEqual(self.proposal.membership_set.count(), 3)
        response = self.client.delete(reverse('api:memberships-detail', kwargs={'pk': self.cim_1.id}))
        self.assertEqual(response.status_code, 403)
        self.assertEqual(self.proposal.membership_set.count(), 3)
        self.assertTrue(Membership.objects.filter(proposal=self.proposal, role=Membership.CI, user=self.ci_user_1).exists())

    def test_nonmember_cannot_delete_membership(self):
        self.client.force_login(blend_user())
        self.assertEqual(self.proposal.membership_set.count(), 3)
        response = self.client.delete(reverse('api:memberships-detail', kwargs={'pk': self.cim_1.id}))
        self.assertEqual(response.status_code, 404)
        self.assertEqual(self.proposal.membership_set.count(), 3)
        self.assertTrue(Membership.objects.filter(proposal=self.proposal, user=self.cim_1.user, role=Membership.CI).exists())

    def test_pi_cannot_delete_ci_of_other_proposal(self):
        other_proposal = mixer.blend(Proposal)
        other_membership = mixer.blend(Membership, user=self.ci_user_1, proposal=other_proposal, role=Membership.CI)
        self.client.force_login(self.pi_user)
        self.assertEqual(other_proposal.membership_set.count(), 1)
        response = self.client.delete(reverse('api:memberships-detail', kwargs={'pk': other_membership.id}))
        self.assertEqual(response.status_code, 404)
        self.assertEqual(other_proposal.membership_set.count(), 1)

    def test_pi_user_cannot_delete_themselves(self):
        self.client.force_login(self.pi_user)
        self.assertEqual(self.proposal.membership_set.count(), 3)
        response = self.client.delete(reverse('api:memberships-detail', kwargs={'pk': self.pim.id}))
        self.assertEqual(response.status_code, 403)
        self.assertIn('cannot remove a Principal Investigator', response.json()['detail'])
        self.assertEqual(self.proposal.membership_set.count(), 3)

    def test_pi_cannot_delete_another_pi_on_their_own_proposal(self):
        second_pi_membership = mixer.blend(Membership, user=blend_user(), role=Membership.PI, proposal=self.proposal)
        self.client.force_login(self.pi_user)
        self.assertEqual(self.proposal.membership_set.count(), 4)
        response = self.client.delete(reverse('api:memberships-detail', kwargs={'pk': second_pi_membership.id}))
        self.assertEqual(response.status_code, 403)
        self.assertIn('cannot remove a Principal Investigator', response.json()['detail'])
        self.assertEqual(self.proposal.membership_set.count(), 4)


class TestMembershipListApi(APITestCase):
    def setUp(self):
        self.pi_user = blend_user()
        self.ci_user = blend_user()
        self.other_pi_user = blend_user()
        self.other_ci_user = blend_user()
        self.first_proposal = mixer.blend(Proposal)
        self.second_proposal = mixer.blend(Proposal)
        self.third_proposal = mixer.blend(Proposal)
        for proposal in [self.first_proposal, self.second_proposal]:
            mixer.blend(Membership, user=self.pi_user, role=Membership.PI, proposal=proposal)
            mixer.blend(Membership, user=self.ci_user, role=Membership.CI, proposal=proposal)

        mixer.blend(Membership, user=self.other_pi_user, role=Membership.PI, proposal=self.third_proposal)
        mixer.blend(Membership, user=self.other_ci_user, role=Membership.CI, proposal=self.third_proposal)

    def test_unauthenticated_user_not_allowed_to_list(self):
        response = self.client.get(reverse('api:memberships-list'))
        self.assertEqual(response.status_code, 403)

    def test_ci_can_see_own_memberships_and_pi_memberships(self):
        for proposal in [self.first_proposal, self.second_proposal]:
            mixer.blend(Membership, user=blend_user(), proposal=proposal, role=Membership.CI)
        self.client.force_login(self.ci_user)
        response = self.client.get(reverse('api:memberships-list'))
        self.assertEqual(response.status_code, 200)
        self.assertEqual(len(response.json()['results']), 4)
        for membership in response.json()['results']:
            self.assertTrue(membership['username'] in [self.pi_user.username, self.ci_user.username])

    def test_staff_with_staff_view_can_see_all_memberships(self):
        self.client.force_login(blend_user(user_params={'is_staff': True}, profile_params={'staff_view': True}))
        response = self.client.get(reverse('api:memberships-list'))
        self.assertEqual(response.status_code, 200)
        self.assertEqual(len(response.json()['results']), 6)

    def test_nonmember_cannot_see_memberships(self):
        self.client.force_login(blend_user())
        response = self.client.get(reverse('api:memberships-list'))
        self.assertEqual(response.status_code, 200)
        self.assertEqual(len(response.json()['results']), 0)

    def test_pi_can_see_all_memberships_on_their_proposals(self):
        self.client.force_login(self.pi_user)
        response = self.client.get(reverse('api:memberships-list'))
        self.assertEqual(response.status_code, 200)
        self.assertEqual(len(response.json()['results']), 4)
        for membership in response.json()['results']:
            self.assertTrue(membership['username'] in [self.pi_user.username, self.ci_user.username])

    def test_filter_memberships_for_proposal(self):
        self.client.force_login(self.pi_user)
        response = self.client.get(reverse('api:memberships-list') + '?proposal=' + self.first_proposal.id)
        self.assertEqual(response.status_code, 200)
        self.assertEqual(len(response.json()['results']), 2)
        for membership in response.json()['results']:
            self.assertEqual(membership['proposal'], self.first_proposal.id)

    def test_exact_filters_do_not_match_partial_values(self):
        proposal = mixer.blend(Proposal)
        user = blend_user(user_params={
            'username': 'bob', 'first_name': 'Rob', 'last_name': 'Smith', 'email': 'bob@example.com',
            'is_staff': False, 'is_superuser': False
        })
        similar_user = blend_user(user_params={
            'username': 'bobby', 'first_name': 'Robert', 'last_name': 'Smithson', 'email': 'bob@example.com.au',
            'is_staff': False, 'is_superuser': False
        })
        mixer.blend(Membership, user=user, role=Membership.PI, proposal=proposal)
        mixer.blend(Membership, user=similar_user, role=Membership.CI, proposal=proposal)
        self.client.force_login(user)
        for field, value in [('first_name', 'Rob'), ('last_name', 'Smith'), ('username', 'bob')]:
            response = self.client.get(reverse('api:memberships-list') + f'?proposal={proposal.id}&{field}={value}')
            self.assertEqual(response.status_code, 200)
            self.assertEqual(len(response.json()['results']), 2)
            response = self.client.get(reverse('api:memberships-list') + f'?proposal={proposal.id}&{field}_exact={value}')
            self.assertEqual(response.status_code, 200)
            self.assertEqual([membership['username'] for membership in response.json()['results']], ['bob'])
        # Email is matched exactly but case insensitively
        response = self.client.get(reverse('api:memberships-list') + f'?proposal={proposal.id}&email=BOB@Example.com')
        self.assertEqual(response.status_code, 200)
        self.assertEqual([membership['username'] for membership in response.json()['results']], ['bob'])

    def test_order_memberships_by_role_then_username(self):
        proposal = mixer.blend(Proposal)
        users = {
            username: blend_user(user_params={'username': username, 'is_staff': False, 'is_superuser': False})
            for username in ['zoe', 'bob', 'yuri', 'alice', 'mike']
        }
        for username in ['zoe', 'bob']:
            mixer.blend(Membership, user=users[username], role=Membership.PI, proposal=proposal)
        for username in ['yuri', 'alice', 'mike']:
            mixer.blend(Membership, user=users[username], role=Membership.CI, proposal=proposal)
        self.client.force_login(users['bob'])
        # Descending role puts PI before CI
        response = self.client.get(
            reverse('api:memberships-list') + f'?proposal={proposal.id}&ordering=-role,user__username'
        )
        self.assertEqual(response.status_code, 200)
        self.assertEqual(
            [membership['username'] for membership in response.json()['results']],
            ['bob', 'zoe', 'alice', 'mike', 'yuri']
        )


class TestSCAAdminProposalAccessApi(APITestCase):
    def setUp(self):
        self.sca_admin = blend_user()
        self.sca = mixer.blend(ScienceCollaborationAllocation, admin=self.sca_admin)
        self.proposal = mixer.blend(Proposal, sca=self.sca)
        self.other_proposal = mixer.blend(Proposal)
        self.pim = mixer.blend(Membership, user=blend_user(), role=Membership.PI, proposal=self.proposal)
        self.invite = mixer.blend(ProposalInvite, proposal=self.proposal, used=None)
        self.client.force_login(self.sca_admin)

    def test_sca_admin_sees_sca_proposals_without_permissions(self):
        response = self.client.get(reverse('api:proposals-list'))
        proposal_ids = [proposal['id'] for proposal in response.json()['results']]
        self.assertEqual(proposal_ids, [self.proposal.id])
        response = self.client.get(reverse('api:proposals-detail', kwargs={'pk': self.proposal.id}))
        self.assertEqual(response.status_code, 200)

    def test_sca_admin_cannot_see_proposals_of_other_scas(self):
        response = self.client.get(reverse('api:proposals-detail', kwargs={'pk': self.other_proposal.id}))
        self.assertEqual(response.status_code, 404)

    def test_sca_admin_sees_memberships_of_sca_proposals(self):
        response = self.client.get(reverse('api:memberships-list') + '?proposal=' + self.proposal.id)
        membership_ids = [membership['id'] for membership in response.json()['results']]
        self.assertEqual(membership_ids, [self.pim.id])

    def test_sca_admin_sees_invitations_of_sca_proposals(self):
        response = self.client.get(reverse('api:invitations-list'))
        invite_ids = [invite['id'] for invite in response.json()['results']]
        self.assertEqual(invite_ids, [self.invite.id])

    def test_sca_admin_sees_time_allocations_of_sca_proposals(self):
        time_allocation = mixer.blend(TimeAllocation, proposal=self.proposal, instrument_types=['1M0-SCICAM-SBIG'])
        other_time_allocation = mixer.blend(TimeAllocation, proposal=self.other_proposal, instrument_types=['1M0-SCICAM-SBIG'])
        response = self.client.get(reverse('api:timeallocations-list'))
        time_allocation_ids = [ta['id'] for ta in response.json()['results']]
        self.assertEqual(time_allocation_ids, [time_allocation.id])
        response = self.client.get(reverse('api:timeallocations-detail', kwargs={'pk': time_allocation.id}))
        self.assertEqual(response.status_code, 200)
        response = self.client.get(reverse('api:timeallocations-detail', kwargs={'pk': other_time_allocation.id}))
        self.assertEqual(response.status_code, 404)

    def test_members_see_time_allocations_of_their_proposals(self):
        time_allocation = mixer.blend(TimeAllocation, proposal=self.proposal, instrument_types=['1M0-SCICAM-SBIG'])
        mixer.blend(TimeAllocation, proposal=self.other_proposal, instrument_types=['1M0-SCICAM-SBIG'])
        self.client.force_login(self.pim.user)
        response = self.client.get(reverse('api:timeallocations-list'))
        time_allocation_ids = [ta['id'] for ta in response.json()['results']]
        self.assertEqual(time_allocation_ids, [time_allocation.id])

    def test_sca_admin_sees_tags_of_sca_proposals(self):
        self.proposal.tags = ['supernovae']
        self.proposal.save()
        self.other_proposal.tags = ['exoplanets']
        self.other_proposal.save()
        response = self.client.get(reverse('api:proposals-tags'))
        self.assertEqual(response.json(), ['supernovae'])

    def test_sca_admin_can_enable_notifications_for_sca_proposals(self):
        response = self.client.post(
            reverse('api:proposals-notification', kwargs={'pk': self.proposal.id}), data={'enabled': True}
        )
        self.assertEqual(response.status_code, 200)
        self.assertTrue(ProposalNotification.objects.filter(proposal=self.proposal, user=self.sca_admin).exists())


class TestSCAAdminProposalUpdateApi(APITestCase):
    def setUp(self):
        self.sca_admin = blend_user()
        self.sca = mixer.blend(ScienceCollaborationAllocation, admin=self.sca_admin, can_modify_proposal_details=True)
        self.proposal = mixer.blend(Proposal, sca=self.sca, active=False, notes='Admin only notes')
        self.pi_user = blend_user()
        mixer.blend(Membership, user=self.pi_user, role=Membership.PI, proposal=self.proposal)
        self.url = reverse('api:proposals-detail', kwargs={'pk': self.proposal.id})
        self.details = {
            'title': 'New title', 'abstract': 'New abstract', 'tags': ['planets', 'student'], 'tac_rank': 3,
            'tac_priority': 20
        }

    def test_sca_admin_can_update_proposal_details(self):
        self.client.force_login(self.sca_admin)
        response = self.client.patch(self.url, data=self.details, format='json')
        self.assertEqual(response.status_code, 200)
        self.assertNotIn('notes', response.json())
        self.proposal.refresh_from_db()
        for field, value in self.details.items():
            self.assertEqual(getattr(self.proposal, field), value)
        self.assertEqual(self.proposal.history.latest().history_user, self.sca_admin)

    def test_sca_admin_cannot_update_other_fields(self):
        self.client.force_login(self.sca_admin)
        response = self.client.patch(self.url, data={'title': 'New title', 'active': True}, format='json')
        self.assertContains(response, 'Only the fields', status_code=400)
        self.proposal.refresh_from_db()
        self.assertFalse(self.proposal.active)
        self.assertNotEqual(self.proposal.title, 'New title')

    def test_sca_admin_without_permission_cannot_update(self):
        self.sca.can_modify_proposal_details = False
        self.sca.save()
        self.client.force_login(self.sca_admin)
        response = self.client.patch(self.url, data=self.details, format='json')
        self.assertEqual(response.status_code, 403)

    def test_admin_of_other_sca_cannot_update(self):
        other_sca_admin = blend_user()
        mixer.blend(ScienceCollaborationAllocation, admin=other_sca_admin, can_modify_proposal_details=True)
        self.client.force_login(other_sca_admin)
        response = self.client.patch(self.url, data=self.details, format='json')
        self.assertEqual(response.status_code, 404)

    def test_pi_cannot_update(self):
        self.client.force_login(self.pi_user)
        response = self.client.patch(self.url, data=self.details, format='json')
        self.assertEqual(response.status_code, 403)

    def test_staff_can_update_any_field(self):
        self.client.force_login(blend_user(user_params={'is_staff': True}, profile_params={'staff_view': True}))
        response = self.client.patch(self.url, data={'active': True, 'notes': 'New notes'}, format='json')
        self.assertEqual(response.status_code, 200)
        self.proposal.refresh_from_db()
        self.assertTrue(self.proposal.active)
        self.assertEqual(self.proposal.notes, 'New notes')

    def test_staff_without_staff_view_cannot_update(self):
        self.client.force_login(blend_user(user_params={'is_staff': True}, profile_params={'staff_view': False}))
        response = self.client.patch(self.url, data={'active': True}, format='json')
        self.assertEqual(response.status_code, 404)
        self.proposal.refresh_from_db()
        self.assertFalse(self.proposal.active)

    def test_put_not_allowed(self):
        self.client.force_login(self.sca_admin)
        response = self.client.put(self.url, data=self.details, format='json')
        self.assertEqual(response.status_code, 405)


class TestSCAAdminMembershipApi(APITestCase):
    def setUp(self):
        self.sca_admin = blend_user()
        self.sca = mixer.blend(ScienceCollaborationAllocation, admin=self.sca_admin, can_modify_memberships=True)
        self.proposal = mixer.blend(Proposal, sca=self.sca)
        self.pi_user = blend_user()
        self.ci_user = blend_user()
        self.pim = mixer.blend(Membership, user=self.pi_user, role=Membership.PI, proposal=self.proposal, time_limit=-1)
        self.cim = mixer.blend(Membership, user=self.ci_user, role=Membership.CI, proposal=self.proposal, time_limit=3600)
        self.invite_url = reverse('api:proposals-invite', kwargs={'pk': self.proposal.id})

    def test_sca_admin_can_invite_pi(self):
        self.client.force_login(self.sca_admin)
        response = self.client.post(self.invite_url, data={'emails': ['newpi@example.com'], 'role': Membership.PI})
        self.assertContains(response, 'Principal Investigator(s) invited')
        self.assertTrue(ProposalInvite.objects.filter(proposal=self.proposal, email='newpi@example.com', role=Membership.PI).exists())

    def test_sca_admin_can_invite_themselves(self):
        self.client.force_login(self.sca_admin)
        response = self.client.post(self.invite_url, data={'emails': [self.sca_admin.email]})
        self.assertEqual(response.status_code, 200)
        self.assertTrue(Membership.objects.filter(proposal=self.proposal, user=self.sca_admin, role=Membership.CI).exists())

    def test_pi_can_invite_pi(self):
        self.client.force_login(self.pi_user)
        response = self.client.post(self.invite_url, data={'emails': ['newpi@example.com'], 'role': Membership.PI})
        self.assertEqual(response.status_code, 200)
        self.assertTrue(ProposalInvite.objects.filter(proposal=self.proposal, email='newpi@example.com', role=Membership.PI).exists())

    def test_invited_pi_cannot_have_time_limit(self):
        self.client.force_login(self.sca_admin)
        response = self.client.post(
            self.invite_url, data={'emails': ['newpi@example.com'], 'role': Membership.PI, 'time_limit': 3600}
        )
        self.assertContains(response, 'Principal Investigators cannot have a time limit', status_code=400)

    def test_sca_admin_without_permission_cannot_invite(self):
        self.sca.can_modify_memberships = False
        self.sca.save()
        self.client.force_login(self.sca_admin)
        response = self.client.post(self.invite_url, data={'emails': ['newci@example.com']})
        self.assertEqual(response.status_code, 403)
        self.assertFalse(ProposalInvite.objects.filter(email='newci@example.com').exists())

    def test_sca_admin_can_remove_ci(self):
        self.client.force_login(self.sca_admin)
        response = self.client.delete(reverse('api:memberships-detail', kwargs={'pk': self.cim.id}))
        self.assertEqual(response.status_code, 204)
        self.assertFalse(Membership.objects.filter(pk=self.cim.id).exists())

    def test_sca_admin_can_remove_pi_when_another_pi_remains(self):
        mixer.blend(Membership, user=blend_user(), role=Membership.PI, proposal=self.proposal)
        self.client.force_login(self.sca_admin)
        response = self.client.delete(reverse('api:memberships-detail', kwargs={'pk': self.pim.id}))
        self.assertEqual(response.status_code, 204)
        self.assertFalse(Membership.objects.filter(pk=self.pim.id).exists())

    def test_sca_admin_cannot_remove_only_pi(self):
        self.client.force_login(self.sca_admin)
        response = self.client.delete(reverse('api:memberships-detail', kwargs={'pk': self.pim.id}))
        self.assertContains(response, 'only Principal Investigator', status_code=400)
        self.assertTrue(Membership.objects.filter(pk=self.pim.id).exists())

    def test_sca_admin_can_promote_ci_which_removes_time_limit(self):
        self.client.force_login(self.sca_admin)
        response = self.client.patch(
            reverse('api:memberships-detail', kwargs={'pk': self.cim.id}), data={'role': Membership.PI}, format='json'
        )
        self.assertEqual(response.status_code, 200)
        self.cim.refresh_from_db()
        self.assertEqual(self.cim.role, Membership.PI)
        self.assertEqual(self.cim.time_limit, -1)
        self.assertEqual(self.cim.history.latest().history_user, self.sca_admin)

    def test_sca_admin_can_demote_pi_when_another_pi_remains(self):
        mixer.blend(Membership, user=blend_user(), role=Membership.PI, proposal=self.proposal)
        self.client.force_login(self.sca_admin)
        response = self.client.patch(
            reverse('api:memberships-detail', kwargs={'pk': self.pim.id}), data={'role': Membership.CI}, format='json'
        )
        self.assertEqual(response.status_code, 200)
        self.pim.refresh_from_db()
        self.assertEqual(self.pim.role, Membership.CI)

    def test_sca_admin_cannot_demote_only_pi(self):
        self.client.force_login(self.sca_admin)
        response = self.client.patch(
            reverse('api:memberships-detail', kwargs={'pk': self.pim.id}), data={'role': Membership.CI}, format='json'
        )
        self.assertContains(response, 'only Principal Investigator', status_code=400)
        self.pim.refresh_from_db()
        self.assertEqual(self.pim.role, Membership.PI)

    def test_sca_admin_can_set_ci_time_limit(self):
        self.client.force_login(self.sca_admin)
        response = self.client.patch(
            reverse('api:memberships-detail', kwargs={'pk': self.cim.id}), data={'time_limit': 7200}, format='json'
        )
        self.assertEqual(response.status_code, 200)
        self.cim.refresh_from_db()
        self.assertEqual(self.cim.time_limit, 7200)

    def test_pi_cannot_have_time_limit(self):
        self.client.force_login(self.sca_admin)
        response = self.client.patch(
            reverse('api:memberships-detail', kwargs={'pk': self.pim.id}), data={'time_limit': 7200}, format='json'
        )
        self.assertContains(response, 'Principal Investigators cannot have a time limit', status_code=400)

    def test_sca_admin_cannot_change_other_fields(self):
        self.client.force_login(self.sca_admin)
        response = self.client.patch(
            reverse('api:memberships-detail', kwargs={'pk': self.cim.id}), data={'user': blend_user().id}, format='json'
        )
        self.assertContains(response, 'Only the fields', status_code=400)
        self.cim.refresh_from_db()
        self.assertEqual(self.cim.user, self.ci_user)

    def test_sca_admin_without_permission_cannot_change_or_remove_memberships(self):
        self.sca.can_modify_memberships = False
        self.sca.save()
        self.client.force_login(self.sca_admin)
        response = self.client.patch(
            reverse('api:memberships-detail', kwargs={'pk': self.cim.id}), data={'time_limit': 7200}, format='json'
        )
        self.assertEqual(response.status_code, 403)
        response = self.client.delete(reverse('api:memberships-detail', kwargs={'pk': self.cim.id}))
        self.assertEqual(response.status_code, 403)
        self.assertTrue(Membership.objects.filter(pk=self.cim.id, time_limit=3600).exists())

    def test_sca_admin_can_set_global_limit(self):
        self.client.force_login(self.sca_admin)
        response = self.client.post(
            reverse('api:proposals-globallimit', kwargs={'pk': self.proposal.id}), data={'time_limit_hours': 3}
        )
        self.assertEqual(response.status_code, 200)
        self.cim.refresh_from_db()
        self.assertEqual(self.cim.time_limit, 3 * 3600)

    def test_sca_admin_can_delete_pending_invitation(self):
        invite = mixer.blend(ProposalInvite, proposal=self.proposal, used=None)
        self.client.force_login(self.sca_admin)
        response = self.client.delete(reverse('api:invitations-detail', kwargs={'pk': invite.id}))
        self.assertEqual(response.status_code, 204)
        self.assertFalse(ProposalInvite.objects.filter(pk=invite.id).exists())

    def test_admin_of_other_sca_cannot_change_memberships(self):
        other_sca_admin = blend_user()
        mixer.blend(ScienceCollaborationAllocation, admin=other_sca_admin, can_modify_memberships=True)
        self.client.force_login(other_sca_admin)
        response = self.client.patch(
            reverse('api:memberships-detail', kwargs={'pk': self.cim.id}), data={'time_limit': 7200}, format='json'
        )
        self.assertEqual(response.status_code, 404)
        self.cim.refresh_from_db()
        self.assertEqual(self.cim.time_limit, 3600)

    def test_staff_without_staff_view_cannot_change_memberships(self):
        self.client.force_login(blend_user(user_params={'is_staff': True}, profile_params={'staff_view': False}))
        response = self.client.patch(
            reverse('api:memberships-detail', kwargs={'pk': self.cim.id}), data={'time_limit': 7200}, format='json'
        )
        self.assertEqual(response.status_code, 404)
        self.cim.refresh_from_db()
        self.assertEqual(self.cim.time_limit, 3600)

    def test_sca_admin_cannot_create_membership(self):
        self.client.force_login(self.sca_admin)
        response = self.client.post(
            reverse('api:memberships-list'),
            data={'proposal': self.proposal.id, 'user': blend_user().id, 'role': Membership.CI}
        )
        self.assertEqual(response.status_code, 403)

    def test_staff_can_create_change_and_remove_memberships(self):
        new_user = blend_user()
        self.client.force_login(blend_user(user_params={'is_staff': True}, profile_params={'staff_view': True}))
        response = self.client.post(
            reverse('api:memberships-list'),
            data={'proposal': self.proposal.id, 'user': new_user.id, 'role': Membership.CI, 'time_limit': 3600}
        )
        self.assertEqual(response.status_code, 201)
        membership = Membership.objects.get(proposal=self.proposal, user=new_user)
        response = self.client.patch(
            reverse('api:memberships-detail', kwargs={'pk': membership.id}), data={'time_limit': 7200}, format='json'
        )
        self.assertEqual(response.status_code, 200)
        membership.refresh_from_db()
        self.assertEqual(membership.time_limit, 7200)
        response = self.client.delete(reverse('api:memberships-detail', kwargs={'pk': self.pim.id}))
        self.assertEqual(response.status_code, 204)
        self.assertFalse(Membership.objects.filter(pk=self.pim.id).exists())

    def test_staff_cannot_change_proposal_or_user_of_membership(self):
        self.client.force_login(blend_user(user_params={'is_staff': True}, profile_params={'staff_view': True}))
        for field, value in [('user', blend_user().id), ('proposal', mixer.blend(Proposal).id)]:
            with self.subTest(field=field):
                response = self.client.patch(
                    reverse('api:memberships-detail', kwargs={'pk': self.cim.id}), data={field: value}, format='json'
                )
                self.assertContains(response, 'Only the fields', status_code=400)
        self.cim.refresh_from_db()
        self.assertEqual(self.cim.user, self.ci_user)
        self.assertEqual(self.cim.proposal, self.proposal)


class TestSCAAdminTimeAllocationApi(APITestCase):
    def setUp(self):
        self.sca_admin = blend_user()
        self.sca = mixer.blend(ScienceCollaborationAllocation, admin=self.sca_admin, can_modify_time_allocations=True)
        mixer.blend(CollaborationAllocation, sca=self.sca, telescope_name='1 meter', allocation=100)
        self.proposal = mixer.blend(Proposal, sca=self.sca)
        self.pi_user = blend_user()
        mixer.blend(Membership, user=self.pi_user, role=Membership.PI, proposal=self.proposal)
        now = timezone.now()
        self.current_semester = mixer.blend(Semester, start=now - timedelta(days=30), end=now + timedelta(days=30))
        self.past_semester = mixer.blend(Semester, start=now - timedelta(days=90), end=now - timedelta(days=31))
        self.time_allocation = mixer.blend(
            TimeAllocation, proposal=self.proposal, semester=self.current_semester, instrument_types=['1M0-SCICAM-SBIG'],
            std_allocation=10, std_time_used=2, rr_allocation=0, tc_allocation=0, realtime_allocation=0
        )
        self.url = reverse('api:timeallocations-detail', kwargs={'pk': self.time_allocation.id})
        self.allocations = {'std_allocation': 20, 'rr_allocation': 1.5, 'tc_allocation': 3, 'realtime_allocation': 4}

    def test_sca_admin_can_update_allocations(self):
        self.client.force_login(self.sca_admin)
        response = self.client.patch(self.url, data=self.allocations, format='json')
        self.assertEqual(response.status_code, 200)
        self.time_allocation.refresh_from_db()
        for field, value in self.allocations.items():
            self.assertEqual(getattr(self.time_allocation, field), value)
        self.assertEqual(self.time_allocation.history.latest().history_user, self.sca_admin)

    def test_sca_admin_cannot_update_time_used(self):
        self.client.force_login(self.sca_admin)
        response = self.client.patch(self.url, data={'std_time_used': 0}, format='json')
        self.assertContains(response, 'Only the fields', status_code=400)
        self.time_allocation.refresh_from_db()
        self.assertEqual(self.time_allocation.std_time_used, 2)

    def test_sca_admin_cannot_update_past_semester(self):
        past_time_allocation = mixer.blend(
            TimeAllocation, proposal=self.proposal, semester=self.past_semester, instrument_types=['1M0-SCICAM-SBIG']
        )
        self.client.force_login(self.sca_admin)
        response = self.client.patch(
            reverse('api:timeallocations-detail', kwargs={'pk': past_time_allocation.id}), data=self.allocations, format='json'
        )
        self.assertContains(response, 'current or future semesters', status_code=400)

    def test_sca_admin_cannot_update_instrument_types_off_sca_telescopes(self):
        off_sca_instrument_types = ['2M0-FLOYDS-SCICAM', '2M0-SCICAM-MUSCAT']
        mixed_time_allocation = mixer.blend(
            TimeAllocation, proposal=self.proposal, semester=self.current_semester,
            instrument_types=['1M0-NRES-SCICAM'] + off_sca_instrument_types
        )
        self.client.force_login(self.sca_admin)
        response = self.client.patch(
            reverse('api:timeallocations-detail', kwargs={'pk': mixed_time_allocation.id}), data=self.allocations,
            format='json'
        )
        self.assertContains(response, 'not on a telescope in the Collaboration Allocations', status_code=400)
        # Every instrument type off the SCA's telescopes is listed, but not the one that is on them
        error = response.json()['non_field_errors'][0]
        for instrument_type in off_sca_instrument_types:
            self.assertIn(instrument_type, error)
        self.assertNotIn('1M0-NRES-SCICAM', error)

    def test_change_with_token_authentication_is_recorded_for_the_user(self):
        token, _ = Token.objects.get_or_create(user=self.sca_admin)
        self.client.credentials(HTTP_AUTHORIZATION=f'Token {token.key}')
        response = self.client.patch(self.url, data=self.allocations, format='json')
        self.assertEqual(response.status_code, 200)
        self.assertEqual(self.time_allocation.history.latest().history_user, self.sca_admin)

    def test_admin_of_other_sca_cannot_update(self):
        other_sca_admin = blend_user()
        other_sca = mixer.blend(ScienceCollaborationAllocation, admin=other_sca_admin, can_modify_time_allocations=True)
        mixer.blend(CollaborationAllocation, sca=other_sca, telescope_name='1 meter', allocation=100)
        self.client.force_login(other_sca_admin)
        response = self.client.patch(self.url, data=self.allocations, format='json')
        self.assertEqual(response.status_code, 404)
        self.time_allocation.refresh_from_db()
        self.assertEqual(self.time_allocation.std_allocation, 10)

    def test_staff_without_staff_view_cannot_update(self):
        self.client.force_login(blend_user(user_params={'is_staff': True}, profile_params={'staff_view': False}))
        response = self.client.patch(self.url, data=self.allocations, format='json')
        self.assertEqual(response.status_code, 404)
        self.time_allocation.refresh_from_db()
        self.assertEqual(self.time_allocation.std_allocation, 10)

    def test_allocations_cannot_be_negative(self):
        self.client.force_login(self.sca_admin)
        response = self.client.patch(self.url, data={'std_allocation': -1}, format='json')
        self.assertEqual(response.status_code, 400)

    def test_sca_admin_without_permission_cannot_update(self):
        self.sca.can_modify_time_allocations = False
        self.sca.save()
        self.client.force_login(self.sca_admin)
        response = self.client.patch(self.url, data=self.allocations, format='json')
        self.assertEqual(response.status_code, 403)

    def test_pi_cannot_update(self):
        self.client.force_login(self.pi_user)
        response = self.client.patch(self.url, data=self.allocations, format='json')
        self.assertEqual(response.status_code, 403)

    def test_sca_admin_cannot_create_or_delete(self):
        self.client.force_login(self.sca_admin)
        response = self.client.post(
            reverse('api:timeallocations-list'),
            data={'proposal': self.proposal.id, 'semester': self.current_semester.id, 'instrument_types': ['1M0-NRES-SCICAM']},
            format='json'
        )
        self.assertEqual(response.status_code, 403)
        response = self.client.delete(self.url)
        self.assertEqual(response.status_code, 403)
        self.assertTrue(TimeAllocation.objects.filter(pk=self.time_allocation.id).exists())

    def test_staff_can_create_update_and_delete(self):
        self.client.force_login(blend_user(user_params={'is_staff': True}, profile_params={'staff_view': True}))
        response = self.client.post(
            reverse('api:timeallocations-list'),
            data={'proposal': self.proposal.id, 'semester': self.current_semester.id, 'instrument_types': ['1M0-NRES-SCICAM'], 'std_allocation': 5},
            format='json'
        )
        self.assertEqual(response.status_code, 201)
        created_id = response.json()['id']
        response = self.client.patch(self.url, data={'std_time_used': 0}, format='json')
        self.assertEqual(response.status_code, 200)
        self.time_allocation.refresh_from_db()
        self.assertEqual(self.time_allocation.std_time_used, 0)
        response = self.client.delete(reverse('api:timeallocations-detail', kwargs={'pk': created_id}))
        self.assertEqual(response.status_code, 204)
        self.assertFalse(TimeAllocation.objects.filter(pk=created_id).exists())

    def test_staff_cannot_change_semester_or_instrument_types_of_time_allocation_in_use(self):
        now = timezone.now()
        window = mixer.blend(Window, start=now + timedelta(hours=10), end=now + timedelta(hours=12))
        create_simple_requestgroup(self.pi_user, self.proposal, window=window, instrument_type='1M0-SCICAM-SBIG')
        future_semester = mixer.blend(Semester, start=now + timedelta(days=31), end=now + timedelta(days=90))
        self.client.force_login(blend_user(user_params={'is_staff': True}, profile_params={'staff_view': True}))
        for data in [{'semester': future_semester.id}, {'instrument_types': ['1M0-NRES-SCICAM']}]:
            with self.subTest(data=data):
                response = self.client.patch(self.url, data=data, format='json')
                self.assertContains(response, 'requests are using', status_code=400)
        # Adding an instrument type leaves the one in use, so is allowed
        response = self.client.patch(
            self.url, data={'instrument_types': ['1M0-SCICAM-SBIG', '1M0-NRES-SCICAM']}, format='json'
        )
        self.assertEqual(response.status_code, 200)

    def test_staff_cannot_delete_time_allocation_in_use(self):
        now = timezone.now()
        window = mixer.blend(Window, start=now + timedelta(hours=10), end=now + timedelta(hours=12))
        create_simple_requestgroup(self.pi_user, self.proposal, window=window, instrument_type='1M0-SCICAM-SBIG')
        self.client.force_login(blend_user(user_params={'is_staff': True}, profile_params={'staff_view': True}))
        response = self.client.delete(self.url)
        self.assertContains(response, 'requests are using', status_code=400)
        self.assertTrue(TimeAllocation.objects.filter(pk=self.time_allocation.id).exists())

    def test_proposal_of_time_allocation_cannot_be_changed(self):
        self.client.force_login(blend_user(user_params={'is_staff': True}, profile_params={'staff_view': True}))
        response = self.client.patch(self.url, data={'proposal': mixer.blend(Proposal).id}, format='json')
        self.assertContains(response, 'proposal of a time allocation cannot be changed', status_code=400)
        self.time_allocation.refresh_from_db()
        self.assertEqual(self.time_allocation.proposal, self.proposal)

    def test_staff_can_change_semester_and_instrument_types_of_time_allocation_not_in_use(self):
        future_semester = mixer.blend(
            Semester, start=timezone.now() + timedelta(days=31), end=timezone.now() + timedelta(days=90)
        )
        self.client.force_login(blend_user(user_params={'is_staff': True}, profile_params={'staff_view': True}))
        response = self.client.patch(
            self.url, data={'semester': future_semester.id, 'instrument_types': ['1M0-NRES-SCICAM']}, format='json'
        )
        self.assertEqual(response.status_code, 200)
        self.time_allocation.refresh_from_db()
        self.assertEqual(self.time_allocation.semester, future_semester)
        self.assertEqual(self.time_allocation.instrument_types, ['1M0-NRES-SCICAM'])

    def test_overlapping_instrument_types_rejected(self):
        self.client.force_login(blend_user(user_params={'is_staff': True}, profile_params={'staff_view': True}))
        response = self.client.post(
            reverse('api:timeallocations-list'),
            data={'proposal': self.proposal.id, 'semester': self.current_semester.id, 'instrument_types': ['1M0-SCICAM-SBIG', '1M0-NRES-SCICAM']},
            format='json'
        )
        self.assertContains(response, 'already has a time allocation', status_code=400)


class TestSCAAdminInviteEmails(DramatiqTestCase):
    def setUp(self):
        super().setUp()
        self.sca_admin = blend_user()
        sca = mixer.blend(ScienceCollaborationAllocation, admin=self.sca_admin, can_modify_memberships=True)
        self.proposal = mixer.blend(Proposal, sca=sca)
        mixer.blend(Membership, user=blend_user(), role=Membership.PI, proposal=self.proposal)
        self.invite_url = reverse('api:proposals-invite', kwargs={'pk': self.proposal.id})
        self.client.force_login(self.sca_admin)

    def test_invite_emails_invitation_to_new_user(self):
        self.client.post(self.invite_url, data={'emails': ['newpi@example.com'], 'role': Membership.PI})

        self.broker.join('default')
        self.worker.join()

        invite = ProposalInvite.objects.get(proposal=self.proposal, email='newpi@example.com')
        self.assertEqual(len(mail.outbox), 1)
        self.assertEqual(mail.outbox[0].to, ['newpi@example.com'])
        self.assertIn(f'/proposal-invitation?code={invite.code}', str(mail.outbox[0].message()))

    def test_invite_emails_existing_user_that_they_were_added(self):
        existing_user = blend_user(user_params={'email': 'existing@example.com'})
        self.client.post(self.invite_url, data={'emails': ['existing@example.com']})

        self.broker.join('default')
        self.worker.join()

        self.assertTrue(Membership.objects.filter(proposal=self.proposal, user=existing_user).exists())
        self.assertEqual(len(mail.outbox), 1)
        self.assertEqual(mail.outbox[0].to, ['existing@example.com'])
        self.assertIn(self.proposal.title, str(mail.outbox[0].message()))
