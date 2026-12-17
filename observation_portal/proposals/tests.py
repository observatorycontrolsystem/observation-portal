from django.test import TestCase
from django.core import mail
from django.forms import inlineformset_factory
from django.contrib.auth.models import User
from django.db.utils import IntegrityError
from django.urls import reverse
from django.utils import timezone
from mixer.backend.django import mixer
import datetime
from django_dramatiq.test import DramatiqTestCase

from observation_portal.proposals.models import ProposalInvite, Proposal, Membership, ProposalNotification, TimeAllocation, Semester
from observation_portal.requestgroups.models import RequestGroup, Request, Configuration, InstrumentConfig, Window
from observation_portal.observations.models import Observation
from observation_portal.accounts.test_utils import blend_user
from observation_portal.common.test_helpers import create_simple_requestgroup
from observation_portal.proposals.tasks import time_allocation_reminder
from observation_portal.requestgroups.signals import handlers  # DO NOT DELETE, needed to active signals
from observation_portal.proposals.forms import TimeAllocationForm, TimeAllocationFormSet


class TestProposal(DramatiqTestCase):
    def test_add_existing_user(self):
        proposal = mixer.blend(Proposal)
        user = blend_user(user_params={'email': 'email1@example.com'})
        emails = ['email1@example.com']
        proposal.add_users(emails, Membership.CI)

        self.broker.join("default")
        self.worker.join()

        self.assertIn(proposal, user.proposal_set.all())
        self.assertEqual(len(mail.outbox), 1)
        self.assertIn(proposal.title, str(mail.outbox[0].message()))
        self.assertEqual(mail.outbox[0].to, [user.email])

    def test_add_nonexisting_user(self):
        proposal = mixer.blend(Proposal)
        emails = ['email1@example.com']
        proposal.add_users(emails, Membership.CI)
        self.assertFalse(proposal.users.count())
        self.assertTrue(ProposalInvite.objects.filter(email='email1@example.com').exists())

    def test_add_nonexisting_user_twice(self):
        proposal = mixer.blend(Proposal)
        proposal_invite = mixer.blend(ProposalInvite, proposal=proposal, role=Membership.CI)
        proposal.add_users([proposal_invite.email], Membership.CI)
        self.assertEqual(ProposalInvite.objects.filter(email=proposal_invite.email).count(), 1)

    def test_add_nonexisting_user_again_resets_used_invite(self):
        proposal = mixer.blend(Proposal)
        proposal_invite = mixer.blend(ProposalInvite, proposal=proposal, role=Membership.CI, used=timezone.now())
        proposal.add_users([proposal_invite.email], Membership.CI)
        updated_invite = ProposalInvite.objects.get(pk=proposal_invite.pk)
        self.assertIsNone(updated_invite.used)
        self.assertEqual(updated_invite.code, proposal_invite.code)

    def test_no_dual_membership(self):
        proposal = mixer.blend(Proposal)
        user = blend_user()
        Membership.objects.create(user=user, proposal=proposal, role=Membership.PI)
        with self.assertRaises(IntegrityError):
            Membership.objects.create(user=user, proposal=proposal, role=Membership.CI)

    def test_user_already_member(self):
        proposal = mixer.blend(Proposal)
        user = blend_user()
        mixer.blend(Membership, proposal=proposal, user=user, role=Membership.CI)
        proposal.add_users([user.email], Membership.CI)
        self.assertIn(proposal, user.proposal_set.all())
        self.assertEqual(len(mail.outbox), 0)

    def test_cannot_create_duplicate_time_allocations(self):
        proposal = mixer.blend(Proposal)
        semester = mixer.blend(Semester)
        instrument_type = 'instrument_a'
        ta = TimeAllocation.objects.create(proposal=proposal, semester=semester, instrument_types=[instrument_type])
        ta2 = TimeAllocation.objects.create(proposal=proposal, semester=semester, instrument_types=[instrument_type])
        self.assertIsNotNone(ta.id)
        self.assertIsNone(ta2.id)

    def test_can_create_many_timeallocations_that_arent_duplicates(self):
        expected_timeallocations_count = 2
        proposal = mixer.blend(Proposal)
        semester = mixer.blend(Semester)
        for i in range(expected_timeallocations_count):
            TimeAllocation.objects.create(proposal=proposal, semester=semester, instrument_types=[f'instrument_{i}'])
        self.assertEqual(TimeAllocation.objects.count(), expected_timeallocations_count)


class TestProposalInvitation(DramatiqTestCase):
    def test_send_invitation(self):
        invitation = mixer.blend(ProposalInvite)
        invitation.send_invitation()

        self.broker.join("default")
        self.worker.join()

        self.assertEqual(len(mail.outbox), 1)
        self.assertIn(invitation.proposal.id, str(mail.outbox[0].message()))
        self.assertEqual(mail.outbox[0].to, [invitation.email])
        self.assertIn(f'/proposal-invitation?code={invitation.code}', str(mail.outbox[0].message()))

    def test_accept(self):
        invitation = mixer.blend(ProposalInvite)
        user = blend_user()
        invitation.accept(user)
        self.assertIn(invitation.proposal, user.proposal_set.all())


class TestProposalNotifications(DramatiqTestCase):
    def setUp(self):
        self.proposal = mixer.blend(Proposal)
        self.user = blend_user()
        mixer.blend(Membership, user=self.user, proposal=self.proposal)
        self.requestgroup = mixer.blend(RequestGroup, proposal=self.proposal, submitter=self.user, state='PENDING',
                                        observation_type=RequestGroup.NORMAL)

    def test_all_proposal_notification(self):
        self.user.profile.notifications_enabled = True
        self.user.profile.save()
        download_urls = ['http://download_data/?requestgroup={requestgroup_id}', 'http://download_data/', '']
        for download_url in download_urls:
            download_url_is_in_email = download_url != ''
            complete_download_url = download_url.format(requestgroup_id=self.requestgroup.id)
            with self.subTest(download_url=download_url):
                with self.settings(REQUESTGROUP_DATA_DOWNLOAD_URL=download_url):
                    mail.outbox = []
                    self.requestgroup.state = 'COMPLETED'
                    self.requestgroup.save()

                    self.broker.join("default")
                    self.worker.join()

                    self.assertEqual(len(mail.outbox), 1)
                    self.assertIn(self.requestgroup.name, str(mail.outbox[0].message()))
                    if download_url_is_in_email:
                        self.assertIn('Data may be downloaded here', str(mail.outbox[0].message()))
                        self.assertIn(complete_download_url, str(mail.outbox[0].message()))
                    else:
                        self.assertNotIn('Data may be downloaded here', str(mail.outbox[0].message()))
                    self.assertEqual(mail.outbox[0].to, [self.user.email])

    def test_single_proposal_notification(self):
        self.user.profile.notifications_enabled = False
        self.user.profile.save()
        mixer.blend(ProposalNotification, user=self.user, proposal=self.proposal)
        self.requestgroup.state = 'COMPLETED'
        self.requestgroup.save()

        self.broker.join("default")
        self.worker.join()

        self.assertEqual(len(mail.outbox), 1)
        self.assertIn(self.requestgroup.name, str(mail.outbox[0].message()))
        self.assertIn('You can disable notifications', str(mail.outbox[0].message()))
        self.assertEqual(mail.outbox[0].to, [self.user.email])

    def test_user_loves_notifications(self):
        self.user.profile.notifications_enabled = True
        self.user.profile.save()
        mixer.blend(ProposalNotification, user=self.user, proposal=self.proposal)
        self.requestgroup.state = 'COMPLETED'
        self.requestgroup.save()

        self.broker.join("default")
        self.worker.join()

        self.assertEqual(len(mail.outbox), 1)
        self.assertIn(self.requestgroup.name, str(mail.outbox[0].message()))
        self.assertEqual(mail.outbox[0].to, [self.user.email])

    def test_notifications_only_authored(self):
        self.user.profile.notifications_enabled = True
        self.user.profile.notifications_on_authored_only = True
        self.user.profile.save()
        self.requestgroup.submitter = self.user
        self.requestgroup.state = 'COMPLETED'
        self.requestgroup.save()

        self.broker.join("default")
        self.worker.join()

        self.assertEqual(len(mail.outbox), 1)
        self.assertIn(self.requestgroup.name, str(mail.outbox[0].message()))
        self.assertEqual(mail.outbox[0].to, [self.user.email])

    def test_no_notifications_only_authored(self):
        self.user.profile.notifications_enabled = True
        self.user.profile.notifications_on_authored_only = True
        self.user.profile.save()
        self.requestgroup.submitter = blend_user()
        self.requestgroup.state = 'COMPLETED'
        self.requestgroup.save()

        self.broker.join("default")
        self.worker.join()

        self.assertEqual(len(mail.outbox), 0)

    def test_no_notifications(self):
        self.requestgroup.state = 'COMPLETED'
        self.requestgroup.save()

        self.broker.join("default")
        self.worker.join()

        self.assertEqual(len(mail.outbox), 0)


class TestTimeAllocationEmail(DramatiqTestCase):
    def setUp(self):
        super().setUp()
        self.pi = blend_user()
        self.coi = blend_user()
        self.proposal = mixer.blend(Proposal, active=True)
        mixer.blend(Membership, user=self.pi, proposal=self.proposal, role='PI')
        mixer.blend(Membership, user=self.coi, proposal=self.proposal, role='CI')
        now = timezone.now()
        self.current_semester = mixer.blend(
            Semester, start=now, end=now + datetime.timedelta(days=30))

        self.future_semester = mixer.blend(
            Semester, start=now + datetime.timedelta(days=30), end=now + datetime.timedelta(days=60)
        )

    def test_time_allocation_reminder_email_shows_instrument_types_list(self):
        ta = mixer.blend(TimeAllocation, proposal=self.proposal, semester=self.current_semester, instrument_types=['1M0-SCICAM-SBIG', '2M0-FLOYDS-SCICAM'])
        time_allocation_reminder()

        self.broker.join('default')
        self.worker.join()

        self.assertEqual(len(mail.outbox), 1)
        self.assertIn(', '.join(ta.instrument_types), str(mail.outbox[0].message()))

    def test_sends_email_to_pi_for_current_active_proposal(self):
        mixer.blend(TimeAllocation, proposal=self.proposal, semester=self.current_semester, instrument_types=['1M0-SCICAM-SBIG'])
        time_allocation_reminder()

        self.broker.join('default')
        self.worker.join()

        self.assertEqual(len(mail.outbox), 1)
        self.assertIn(self.proposal.id, str(mail.outbox[0].message()))
        self.assertEqual(mail.outbox[0].to, [self.pi.email])

    def test_does_not_send_email_for_active_proposal_with_no_current_allocations(self):
        mixer.blend(TimeAllocation, proposal=self.proposal, semester=self.future_semester, instrument_types=['1M0-SCICAM-SBIG'])
        time_allocation_reminder()

        self.broker.join('default')
        self.worker.join()

        self.assertEqual(len(mail.outbox), 0)

    def test_does_not_send_email_for_inactive_proposal(self):
        mixer.blend(TimeAllocation, proposal=self.proposal, semester=self.current_semester, instrument_types=['1M0-SCICAM-SBIG'])
        self.proposal.active = False
        self.proposal.save()
        time_allocation_reminder()

        self.broker.join('default')
        self.worker.join()

        self.assertEqual(len(mail.outbox), 0)


class TestProposalUserLimits(TestCase):
    def setUp(self):
        super().setUp()
        self.proposal = mixer.blend(Proposal)
        semester = mixer.blend(Semester, start=timezone.now(), end=timezone.now() + datetime.timedelta(days=180))
        mixer.blend(TimeAllocation, proposal=self.proposal, semester=semester, instrument_types=['1M0-SCICAM-SBIG'])
        self.user = blend_user()
        mixer.blend(Membership, user=self.user, proposal=self.proposal, role=Membership.CI)

    def test_time_used_for_user(self):
        self.assertEqual(self.user.profile.time_used_in_proposal(self.proposal), 0)
        configuration = mixer.blend(Configuration, type='EXPOSE', instrument_type='1M0-SCICAM-SBIG')
        instrument_config = mixer.blend(InstrumentConfig, configuration=configuration, exposure_time=30)
        create_simple_requestgroup(self.user, self.proposal, configuration=configuration,
                                   instrument_config=instrument_config)
        self.assertGreater(self.user.profile.time_used_in_proposal(self.proposal), 0)

    def test_time_used_for_user_includes_realtime_blocks(self):
        request_group = mixer.blend(RequestGroup, submitter=self.user, proposal=self.proposal,
                                    observation_type=RequestGroup.REAL_TIME, state='PENDING')
        request = mixer.blend(Request, request_group=request_group, state='PENDING')
        start = timezone.now() + datetime.timedelta(hours=1)
        mixer.blend(Observation, request=request, start=start, end=start + datetime.timedelta(hours=2))
        self.assertEqual(self.user.profile.time_used_in_proposal(self.proposal), 7200)


class TestDefaultIPP(TestCase):
    def setUp(self):
        self.proposal = mixer.blend(Proposal)
        self.semester = mixer.blend(Semester)

    def test_default_ipp_time_is_set(self):
        ta = TimeAllocation(semester=self.semester, proposal=self.proposal, instrument_types=['1M0-SCICAM-SBIG'], std_allocation=100)
        ta.save()
        self.assertEqual(ta.ipp_limit, 10)
        self.assertEqual(ta.ipp_time_available, 5)

    def test_default_ipp_time_is_not_set(self):
        ta = TimeAllocation(
            semester=self.semester, proposal=self.proposal, instrument_types=['1M0-SCICAM-SBIG'], std_allocation=100, ipp_limit=99, ipp_time_available=42
        )
        ta.save()
        self.assertEqual(ta.ipp_limit, 99)
        self.assertEqual(ta.ipp_time_available, 42)

    def test_default_ipp_set_only_on_creation(self):
        ta = TimeAllocation(semester=self.semester, proposal=self.proposal, instrument_types=['1M0-SCICAM-SBIG'], std_allocation=100)
        ta.save()
        ta.ipp_time_available = 0
        ta.save()
        self.assertEqual(ta.ipp_time_available, 0)


class TestTimeAllocationModel(TestCase):
    def setUp(self):
        self.proposal = mixer.blend(Proposal)
        now = timezone.now()
        self.current_semester = mixer.blend(
            Semester, start=now, end=now + datetime.timedelta(days=30))
        self.time_allocation = mixer.blend(TimeAllocation, proposal=self.proposal, semester=self.current_semester,  instrument_types=['1M0-SCICAM-SBIG'])

    def test_save_time_allocation_fails_for_duplicate(self):
        # First make a time allocation that doesn't match an existing one
        ta = TimeAllocation.objects.create(proposal=self.proposal, semester=self.current_semester, instrument_types=['2M0-FLOYDS-SCICAM'])
        ta.instrument_types = ['1M0-SCICAM-SBIG', 'FAKE-TYPE']
        ta.save()
        ta.refresh_from_db()
        # Make sure it did not actually save in the save method
        self.assertEqual(ta.instrument_types, ['2M0-FLOYDS-SCICAM'])

    def test_save_time_allocation_succeeds_no_duplicate(self):
        ta = TimeAllocation.objects.create(proposal=self.proposal, semester=self.current_semester, instrument_types=['2M0-FLOYDS-SCICAM'])
        ta.instrument_types = ['2M0-FLOYDS-SCICAM', 'FAKE-TYPE']
        ta.save()
        ta.refresh_from_db()
        # Make sure it did save in the save method
        self.assertEqual(ta.instrument_types, ['2M0-FLOYDS-SCICAM', 'FAKE-TYPE'])

    def test_time_allocation_change_recorded_in_history(self):
        self.assertEqual(self.time_allocation.history.get().history_type, '+')
        self.time_allocation.std_allocation += 10
        self.time_allocation.save()
        latest_history = self.time_allocation.history.latest()
        self.assertEqual(latest_history.history_type, '~')
        self.assertEqual(latest_history.diff_against(latest_history.prev_record).changed_fields, ['std_allocation'])


class TestProposalAdmin(TestCase):
    def setUp(self):
        self.admin_user = User.objects.create_superuser('admin', 'admin@example.com', 'password')
        self.client.force_login(self.admin_user)
        self.proposals = mixer.cycle(3).blend(Proposal, active=False)
        self.proposal = self.proposals[0]
        now = timezone.now()
        self.user = blend_user()
        self.current_semester = mixer.blend(
            Semester, start=now, end=now + datetime.timedelta(days=30))
        self.time_allocation = mixer.blend(TimeAllocation, proposal=self.proposal, semester=self.current_semester, instrument_types=['1M0-SCICAM-SBIG'])
        mixer.blend(Membership, user=self.user, proposal=self.proposal, role=Membership.PI)
        self.future_semester = mixer.blend(
            Semester, start=now + datetime.timedelta(days=60), end=now + datetime.timedelta(days=90))
        window = mixer.blend(Window, start=now + datetime.timedelta(hours=10), end=now + datetime.timedelta(hours=12))
        configuration = mixer.blend(Configuration, type='EXPOSE', instrument_type='1M0-SCICAM-SBIG')
        instrument_config = mixer.blend(InstrumentConfig, configuration=configuration, exposure_time=30)
        create_simple_requestgroup(self.user, self.proposal, configuration=configuration,
                                   instrument_config=instrument_config, window=window)

    def test_activate_selected(self):
        self.client.post(
            reverse('admin:proposals_proposal_changelist'),
            data={'action': 'activate_selected', '_selected_action': [str(proposal.pk) for proposal in self.proposals]},
            follow=True
        )
        for proposal in self.proposals:
            self.assertEqual(Proposal.objects.get(pk=proposal.id).active, True)
            latest_history = proposal.history.latest()
            self.assertEqual(latest_history.history_user, self.admin_user)
            self.assertEqual(latest_history.diff_against(latest_history.prev_record).changed_fields, ['active'])

    def test_clean_time_allocation_time_change_succeeds(self):
        ta_dict = self.time_allocation.as_dict()
        ta_dict['std_allocation'] = ta_dict['std_allocation'] + 10.0
        taf = TimeAllocationForm(data=ta_dict, instance=self.time_allocation)
        self.assertTrue(taf.is_valid())

    def test_clean_time_allocation_semester_change_fails(self):
        ta_dict = self.time_allocation.as_dict()
        ta_dict['semester'] = self.future_semester.id
        taf = TimeAllocationForm(data=ta_dict, instance=self.time_allocation)
        self.assertFalse(taf.is_valid())
        self.assertIn("Cannot change TimeAllocation", taf.non_field_errors()[0])

    def test_clean_time_allocation_semester_and_ta_change_fails(self):
        ta_dict = self.time_allocation.as_dict()
        ta_dict['semester'] = self.future_semester.id
        ta_dict['instrument_types'] = ['1M0-SCICAM-SBIG', '2M0-FLOYDS-SCICAM']
        taf = TimeAllocationForm(data=ta_dict, instance=self.time_allocation)
        self.assertFalse(taf.is_valid())
        self.assertIn("Cannot change TimeAllocation", taf.non_field_errors()[0])

    def test_clean_time_allocation_instrument_type_change_fails(self):
        ta_dict = self.time_allocation.as_dict()
        ta_dict['instrument_types'] = ['2M0-FLOYDS-SCICAM']
        taf = TimeAllocationForm(data=ta_dict, instance=self.time_allocation)
        self.assertFalse(taf.is_valid())
        self.assertIn("Cannot change TimeAllocation", taf.non_field_errors()[0])

    def test_clean_time_allocation_instrument_type_addition_succeeds(self):
        ta_dict = self.time_allocation.as_dict()
        ta_dict['instrument_types'] = ['1M0-SCICAM-SBIG', '2M0-FLOYDS-SCICAM']
        taf = TimeAllocationForm(data=ta_dict, instance=self.time_allocation)
        self.assertTrue(taf.is_valid())

    def test_clean_time_allocation_instrument_type_overlap_fails(self):
        time_allocation2 = mixer.blend(TimeAllocation, proposal=self.proposal, semester=self.current_semester, instrument_types=['2M0-FLOYDS-SCICAM'])
        ta_dict = time_allocation2.as_dict()
        ta_dict['instrument_types'] = ['1M0-SCICAM-SBIG', '2M0-FLOYDS-SCICAM']
        taf = TimeAllocationForm(data=ta_dict, instance=time_allocation2)
        self.assertFalse(taf.is_valid())
        self.assertIn("must be unique", taf.non_field_errors()[0])

    def test_clean_time_allocation_update_std_updates_ipp(self):
        ta_dict = self.time_allocation.as_dict()
        std_change = 10
        expected_std_allocation = ta_dict['std_allocation'] + std_change
        expected_ipp_limit = ta_dict['ipp_limit'] + std_change * 0.1
        expected_ipp_time_available = ta_dict['ipp_time_available'] + std_change * 0.05
        ta_dict['std_allocation'] = ta_dict['std_allocation'] + 10.0
        taf = TimeAllocationForm(data=ta_dict, instance=self.time_allocation)
        self.assertTrue(taf.is_valid())
        taf.save()
        updated_ta_dict = self.time_allocation.as_dict()
        self.assertEqual(updated_ta_dict['std_allocation'], expected_std_allocation)
        self.assertEqual(updated_ta_dict['ipp_limit'], expected_ipp_limit)
        self.assertEqual(updated_ta_dict['ipp_time_available'], expected_ipp_time_available)

    def test_clean_time_allocation_update_std_and_ipp_limit_does_not_update_ipp(self):
            ta_dict = self.time_allocation.as_dict()
            std_change = 10
            ipp_limit_change = .5
            expected_std_allocation = ta_dict['std_allocation'] + std_change
            expected_ipp_limit = ta_dict['ipp_limit'] + ipp_limit_change
            expected_ipp_time_available = ta_dict['ipp_time_available']
            ta_dict['std_allocation'] = ta_dict['std_allocation'] + 10.0
            ta_dict['ipp_limit'] += ipp_limit_change
            taf = TimeAllocationForm(data=ta_dict, instance=self.time_allocation)
            self.assertTrue(taf.is_valid())
            taf.save()
            updated_ta_dict = self.time_allocation.as_dict()
            self.assertEqual(updated_ta_dict['std_allocation'], expected_std_allocation)
            self.assertEqual(updated_ta_dict['ipp_limit'], expected_ipp_limit)
            self.assertEqual(updated_ta_dict['ipp_time_available'], expected_ipp_time_available)

    def test_clean_time_allocation_update_std_and_ipp_available_does_not_update_ipp(self):
            ta_dict = self.time_allocation.as_dict()
            std_change = 10
            ipp_available_change = .5
            expected_std_allocation = ta_dict['std_allocation'] + std_change
            expected_ipp_limit = ta_dict['ipp_limit']
            expected_ipp_time_available = ta_dict['ipp_time_available'] + ipp_available_change
            ta_dict['std_allocation'] = ta_dict['std_allocation'] + 10.0
            ta_dict['ipp_time_available'] += ipp_available_change
            taf = TimeAllocationForm(data=ta_dict, instance=self.time_allocation)
            self.assertTrue(taf.is_valid())
            taf.save()
            updated_ta_dict = self.time_allocation.as_dict()
            self.assertEqual(updated_ta_dict['std_allocation'], expected_std_allocation)
            self.assertEqual(updated_ta_dict['ipp_limit'], expected_ipp_limit)
            self.assertEqual(updated_ta_dict['ipp_time_available'], expected_ipp_time_available)


    def test_inline_cannot_delete_time_allocation_in_use(self):
        TimeAllocationInlineFormSet = inlineformset_factory(
            Proposal, TimeAllocation, form=TimeAllocationForm, formset=TimeAllocationFormSet, extra=0
        )
        prefix = 'timeallocation_set'
        data = {f'{prefix}-TOTAL_FORMS': '1', f'{prefix}-INITIAL_FORMS': '1', f'{prefix}-0-DELETE': 'on'}
        data.update({f'{prefix}-0-{field}': value for field, value in self.time_allocation.as_dict().items()})
        formset = TimeAllocationInlineFormSet(data, instance=self.proposal)
        self.assertFalse(formset.is_valid())
        self.assertIn('Cannot delete TimeAllocation when it is in use', formset.non_form_errors())

    def test_cannot_delete_time_allocation_in_use(self):
        delete_requests = {
            'delete view': (
                reverse('admin:proposals_timeallocation_delete', args=[self.time_allocation.id]), {'post': 'yes'}
            ),
            'delete selected action': (
                reverse('admin:proposals_timeallocation_changelist'),
                {'action': 'delete_selected', '_selected_action': [self.time_allocation.id], 'post': 'yes'}
            )
        }
        for name, (url, data) in delete_requests.items():
            with self.subTest(name):
                response = self.client.post(url, data=data)
                self.assertContains(response, 'is in use by requests')
                self.assertTrue(TimeAllocation.objects.filter(pk=self.time_allocation.id).exists())

    def test_can_delete_time_allocation_not_in_use(self):
        unused_time_allocation = mixer.blend(
            TimeAllocation, proposal=self.proposal, semester=self.current_semester, instrument_types=['2M0-FLOYDS-SCICAM']
        )
        self.client.post(
            reverse('admin:proposals_timeallocation_delete', args=[unused_time_allocation.id]), data={'post': 'yes'}
        )
        self.assertFalse(TimeAllocation.objects.filter(pk=unused_time_allocation.id).exists())

    def test_cannot_change_time_allocation_proposal(self):
        data = self.time_allocation.as_dict()
        data['proposal'] = self.proposals[1].id
        response = self.client.post(
            reverse('admin:proposals_timeallocation_change', args=[self.time_allocation.id]), data=data
        )
        # The change saves, but the proposal is read only so is left as it was
        self.assertEqual(response.status_code, 302)
        self.time_allocation.refresh_from_db()
        self.assertEqual(self.time_allocation.proposal, self.proposal)

    def test_rollover_selected(self):
        self.client.post(
            reverse('admin:proposals_proposal_changelist'),
            data={'action': 'rollover_selected', 'apply':'Apply', '_selected_action': [str(proposal.pk) for proposal in self.proposals]},
            follow=True
        )
        for proposal in self.proposals:
            if proposal == self.proposal:
                self.assertEqual(TimeAllocation.objects.filter(proposal=proposal, semester=self.future_semester).count(), 1)
            else:
                self.assertEqual(TimeAllocation.objects.filter(proposal=proposal, semester=self.future_semester).count(), 0)
