# -*- coding: utf-8 -*-
import csv
import io
from datetime import datetime, timezone

from django import forms
from django.conf import settings
from django.contrib import admin
from django.contrib.auth.models import User
from django.db import transaction
from django.http import HttpResponseRedirect
from django.shortcuts import redirect, render
from django.views.generic import FormView
from django_object_actions import DjangoObjectActions, action
from simple_history.admin import SimpleHistoryAdmin
from simple_history.utils import bulk_update_with_history

from observation_portal.common.configdb import configdb
from observation_portal.common.admin import export_sciapps_key_data_tsv
from observation_portal.common.utils import get_queryset_field_values
from observation_portal.proposals.forms import (
    CollaborationAllocationForm,
    TimeAllocationForm,
    TimeAllocationFormSet,
)
from observation_portal.proposals.models import (
    CollaborationAllocation,
    Membership,
    Proposal,
    ProposalInvite,
    ProposalNotification,
    ScienceCollaborationAllocation,
    Semester,
    TimeAllocation,
)


class SemesterAdmin(admin.ModelAdmin):
    list_display = ('id', 'start', 'end')
    list_filter = ('start', 'end')
    raw_id_fields = ('proposals',)
    search_fields = ['id']


class CollaborationAllocationAdminInline(admin.TabularInline):
    model = CollaborationAllocation
    form = CollaborationAllocationForm
    extra = 0


class ScienceCollaborationAllocationAdmin(admin.ModelAdmin):
    list_display = ('id', 'name', 'can_modify_proposal_details', 'can_modify_memberships', 'can_modify_time_allocations')
    raw_id_fields = ['admin']
    inlines = [CollaborationAllocationAdminInline]

    def get_readonly_fields(self, request, obj=None):
        if obj:
            return self.readonly_fields + ('id',)
        return self.readonly_fields


class TimeAllocationAdminInline(admin.TabularInline):
    model = TimeAllocation
    form = TimeAllocationForm
    formset = TimeAllocationFormSet
    extra = 0
    show_change_link = True


class ProposalTagListFilter(admin.SimpleListFilter):
    """Filter proposals given a proposal tag"""
    title = 'Tag'
    parameter_name = 'tag'

    def lookups(self, request, model_admin):
        proposal_tags = get_queryset_field_values(Proposal.objects.all(), 'tags')
        return ((tag, tag) for tag in proposal_tags)

    def queryset(self, request, queryset):
        value = self.value()
        if value:
            return queryset.filter(tags__contains=[value])
        else:
            return queryset


class ProposalAdmin(DjangoObjectActions, SimpleHistoryAdmin):
    list_display = (
        'id',
        'active',
        'title',
        'tac_priority',
        'sca',
        'public',
        'semesters',
        'pi',
        'tags',
        'created',
        'modified'
    )
    list_filter = ('active', ProposalTagListFilter, 'sca', 'public')
    raw_id_fields = ('users',)
    inlines = [TimeAllocationAdminInline]
    search_fields = ['id', 'title', 'abstract']
    readonly_fields = []
    actions = ['activate_selected', 'deactivate_selected', 'makepublic_selected', 'rollover_selected', 'export_related_sciapp_key_data_tsv', 'export_key_data_tsv']
    changelist_actions = ['import_proposals_csv']

    def semesters(self, obj):
        return [semester.id for semester in obj.semester_set.all().distinct()]
    semesters.ordering = ''

    def activate_selected(self, request, queryset):
        proposals = list(queryset.filter(active=False))
        for proposal in proposals:
            proposal.active = True
        activated = bulk_update_with_history(proposals, Proposal, ['active'], default_user=request.user)
        self.message_user(request, 'Successfully activated {} proposal(s)'.format(activated))
    activate_selected.short_description = 'Activate selected inactive proposals'

    @admin.action(description='Deactivate selected proposals')
    def deactivate_selected(self, request, queryset):
        proposals = list(queryset)
        for proposal in proposals:
            proposal.active = False
        deactivated = bulk_update_with_history(proposals, Proposal, ['active'], default_user=request.user)
        self.message_user(request, 'Successfully deactivated {} proposal(s)'.format(deactivated))

    def get_readonly_fields(self, request, obj=None):
        if obj:
            return self.readonly_fields + ['id']
        else:
            return self.readonly_fields

    def get_actions(self, request):
        actions = super().get_actions(request)
        if 'delete_selected' in actions:
            del actions['delete_selected']
        return actions

    @admin.action(description="Export related science application data as TSV")
    def export_related_sciapp_key_data_tsv(self, request, queryset):
        tsv = export_sciapps_key_data_tsv([sciapp for o in queryset for sciapp in o.scienceapplication_set.all()])

        return render(
            request,
            "admin/export_data.html",
            context={
              "export": tsv,
            }
        )

    @admin.action(description="Export key data as TSV")
    def export_key_data_tsv(self, request, queryset):
        column_getters = [
          # name, lambda o: value
          ("Proposal ID", lambda o: o.id),
          ("Rank", lambda o: o.tac_rank),
          ("Priority", lambda o: o.tac_priority),
          ("Title", lambda o: o.title),
          ("PI Name", lambda o: " ".join([o.pi.first_name, o.pi.last_name]) if o.pi is not None else ""),
          ("PI Institution", lambda o: o.pi.profile.institution if (o.pi is not None and o.pi.profile is not None) else ""),
          ("PI Email", lambda o: o.pi.email if o.pi is not None else ""),
          ("Tags", lambda o: "|".join(o.tags))
        ]

        timeallocation_semesters_start = {}
        for o in queryset:
            for tr in o.timeallocation_set.all():
                timeallocation_semesters_start[tr.semester.id] = tr.semester.start

        timeallocation_semesters = [y[0] for y in sorted(timeallocation_semesters_start.items(), key=lambda x: x[1])]

        def timeallocation_by_inst_type(o, inst_type, semester):
            for ta in o.timeallocation_set.filter(semester__id=semester):
                if ta.instrument_types != [inst_type]:
                    continue
                yield ta

        def get_queue_time(o, inst_type, semester):
            ret = 0
            for ta in timeallocation_by_inst_type(o, inst_type, semester):
                ret += ta.std_allocation
            return ret

        def get_rr_time(o, inst_type, semester):
            ret = 0
            for ta in timeallocation_by_inst_type(o, inst_type, semester):
                ret += ta.rr_allocation
            return ret

        def get_tc_time(o, inst_type, semester):
            ret = 0
            for ta in timeallocation_by_inst_type(o, inst_type, semester):
                ret += ta.tc_allocation
            return ret

        for semester in timeallocation_semesters:
            for inst_type in settings.ADMIN_EXPORT_INSTRUMENT_TYPES:
                column_getters.extend([
                  (f"{semester} {inst_type} Queue", lambda o, inst_type=inst_type, semester=semester: get_queue_time(o, inst_type, semester)),
                  (f"{semester} {inst_type} RR", lambda o, inst_type=inst_type, semester=semester: get_rr_time(o, inst_type, semester)),
                  (f"{semester} {inst_type} TC", lambda o, inst_type=inst_type, semester=semester: get_tc_time(o, inst_type, semester)),
                ])

        rows = []
        for o in queryset:
            cols = []
            for cg in column_getters:
                cols.append(str(cg[1](o)))
            rows.append("\t".join(cols))

        headers = "\t".join([cg[0] for cg in column_getters])
        tsv = "\n".join([headers, "\n".join(rows)])

        return render(
            request,
            "admin/export_data.html",
            context={
              "export": tsv,
            }
        )

    @admin.action(description='Make proposals Public')
    def makepublic_selected(self, request, queryset):
        proposals = list(queryset)
        for proposal in proposals:
            proposal.public = True
        public = bulk_update_with_history(proposals, Proposal, ['public'], default_user=request.user)
        self.message_user(request, 'Successfully made {} proposal(s) public'.format(public))

    @admin.action(description='Rollover time allocation for selected proposals')
    def rollover_selected(self, request, queryset):
        now = datetime.now(timezone.utc)
        currentsemester = Semester.objects.filter(start__lte=now, end__gte=now).first()
        nextsemester = Semester.objects.filter(start__gte=currentsemester.end).order_by('start').first()
        if 'apply' in request.POST:
            for obj in queryset:
                allocations = obj.timeallocation_set.filter(semester=currentsemester)
                if obj.timeallocation_set.filter(semester=nextsemester).exists():
                    continue
                for allocation in allocations:
                    newtime = TimeAllocation.objects.create(semester=nextsemester, proposal=obj, instrument_types=allocation.instrument_types)
                    newtime.std_allocation = max(allocation.std_allocation - allocation.std_time_used,0)
                    newtime.rr_allocation = max(allocation.rr_allocation - allocation.rr_time_used,0)
                    newtime.tc_allocation = max(allocation.tc_allocation - allocation.tc_time_used,0)
                    newtime.realtime_allocation = max(allocation.realtime_allocation - allocation.realtime_time_used, 0)
                    newtime.ipp_limit = newtime.std_allocation/10
                    newtime.ipp_time_available = newtime.ipp_limit/2
                    newtime.save()

            self.message_user(request, 'Successfully rolled over time for {} proposal(s)'.format(queryset.count()))
            return HttpResponseRedirect(request.get_full_path())

        proposals = []
        rejects = []
        updated = []
        for obj in queryset:
            if not obj.timeallocation_set.filter(semester=currentsemester).exists():
                rejects.append(obj)
            elif obj.timeallocation_set.filter(semester=nextsemester).exists():
                updated.append(obj)
            else:
                proposals.append(obj)
        return render(request, 'admin/rollover_selected.html', context={'proposals':proposals, 'rejects':rejects, 'updated':updated, 'nextsemester':nextsemester, 'currentsemester':currentsemester})

    @action(label="Import Proposals from CSV")
    def import_proposals_csv(self, request, _queryset):
        return ImportCSVView.as_view(admin=self)(request)


def import_csv_data(csv_file, semester, sca) -> int:
    reader = csv.DictReader(io.TextIOWrapper(csv_file))
    created = 0
    invited_emails = []
    available_instrument_types = configdb.get_instrument_types()
    try:
        for row in reader:
            # Check if instrument types are correct or raise exception
            instrument_types=[it.upper() for it in row["instrument_types"].replace(" ", "").split(",")]
            for instrument_type in instrument_types:
                if instrument_type not in available_instrument_types:
                    raise RuntimeError(f"instrument_type {instrument_type} is not one of the available instrument types on this system")
            # Create base proposal
            proposal = Proposal.objects.create(
                id=row["proposal_id"],
                title=row["title"],
                abstract=row["abstract"],
                sca=sca,
            )

            # Attempt to add PI membership
            pi_email = row["pi_email"]
            if pi_email:
                try:
                    user = User.objects.get(email__iexact=pi_email)
                    Membership.objects.create(user=user, proposal=proposal, role="PI")
                except User.DoesNotExist:
                    pi_invite = ProposalInvite.objects.create(proposal=proposal, email=pi_email, role="PI")
                    # Defer the email until the import transaction commits so a failed import sends no invitations
                    transaction.on_commit(pi_invite.send_invitation, robust=True)
                    invited_emails.append(pi_email)

            coi_emails = row["cois_email"].replace(" ", "").split(";")
            for email in coi_emails:
                if email:
                    try:
                        user = User.objects.get(email__iexact=email)
                        Membership.objects.create(user=user, proposal=proposal, role="CI")
                    except User.DoesNotExist:
                        coi_invite = ProposalInvite.objects.create(proposal=proposal, email=email, role="CI")
                        transaction.on_commit(coi_invite.send_invitation, robust=True)
                        invited_emails.append(email)

            # Create a TimeAllocation
            tc = float(row["time_critical_time"]) if row["time_critical_time"] else 0.0
            std = float(row["normal_time"]) if row["normal_time"] else 0.0
            TimeAllocation.objects.create(
                proposal=proposal,
                semester=semester,
                tc_allocation=tc,
                std_allocation=std,
                instrument_types=instrument_types,
            )
            created += 1
    except Exception as e:
        raise RuntimeError(f"Error occured on row {created + 1}") from e
    return created, invited_emails


class ImportCSVForm(forms.Form):
    csv_file = forms.FileField(label="CSV File", required=True)
    semester = forms.ModelChoiceField(
        queryset=Semester.objects.filter(end__gte=datetime.now(timezone.utc)), label="Semester", required=True
    )
    sca = forms.ModelChoiceField(
        queryset=ScienceCollaborationAllocation.objects.all(), label="SCA", required=True
    )


class ImportCSVView(FormView):
    form_class = ImportCSVForm
    template_name = "admin/generic_form.html"
    admin = None

    def form_valid(self, form):
        try:
            with transaction.atomic():
                num_imported, invited_emails = import_csv_data(
                    form.files["csv_file"], form.cleaned_data["semester"], form.cleaned_data["sca"]
                )
        except Exception as e:
            original_error_msg = f". Caused by: {str(e.__cause__)}" if e.__cause__ else ""
            self.admin.message_user(
                self.request, f"Error importing csv: {str(e)}{original_error_msg}", level="error"
            )
            return redirect("admin:proposals_proposal_changelist")
        message = f"Successfully imported {num_imported} proposals."
        if invited_emails:
            message += f" The following users did not have accounts and were sent proposal invitations: {', '.join(invited_emails)}"
        self.admin.message_user(
            self.request, message
        )
        return redirect("admin:proposals_proposal_changelist")


class MembershipAdmin(SimpleHistoryAdmin):
    list_display = ('proposal', 'proposal_title', 'user', 'role')
    list_filter = ('role',)
    search_fields = ['proposal__id', 'user__username', 'user__email', 'proposal__title']
    raw_id_fields = ['user', 'proposal']

    def proposal_title(self, obj):
        return obj.proposal.title


class ProposalInviteAdmin(admin.ModelAdmin):
    search_fields = ['proposal__id', 'email']
    model = ProposalInvite
    raw_id_fields = ['proposal']


class ProposalNotificationAdmin(admin.ModelAdmin):
    search_fields = ['proposal__id', 'user__username', 'user__email']
    model = ProposalNotification
    raw_id_fields = ['proposal', 'user']


class TimeAllocationInstrumentTypesFilter(admin.SimpleListFilter):
    title = "Instrument Type"
    parameter_name = "instrument_type"

    def lookups(self, request, model_admin):
        inst_types = TimeAllocation.objects.values_list("instrument_types", flat=True)
        inst_types = [(inst, inst) for sublist in inst_types for inst in sublist if inst]
        return sorted(set(inst_types))

    def queryset(self, request, queryset):
        lookup_value = self.value()
        if lookup_value:
            queryset = queryset.filter(instrument_types__contains=[lookup_value])
        return queryset

class TimeAllocationAdmin(SimpleHistoryAdmin):
    list_display = ['semester', 'proposal', 'instrument_types']
    list_filter = [TimeAllocationInstrumentTypesFilter, 'semester', 'proposal']
    autocomplete_fields = ['semester', 'proposal']

    form = TimeAllocationForm

    def get_readonly_fields(self, request, obj=None):
        if obj:
            return self.readonly_fields + ('proposal',)
        return self.readonly_fields

    def get_deleted_objects(self, objs, request):
        # Listing time allocations as protected makes the delete view and the delete selected action refuse to delete them
        deleted_objects, model_count, perms_needed, protected = super().get_deleted_objects(objs, request)
        for time_allocation in objs:
            if time_allocation.change_affects_requests(time_allocation.semester, []):
                protected.append(f'{time_allocation} is in use by requests')
        return deleted_objects, model_count, perms_needed, protected

admin.site.register(Semester, SemesterAdmin)
admin.site.register(ScienceCollaborationAllocation, ScienceCollaborationAllocationAdmin)
admin.site.register(Proposal, ProposalAdmin)
admin.site.register(Membership, MembershipAdmin)
admin.site.register(ProposalInvite, ProposalInviteAdmin)
admin.site.register(ProposalNotification, ProposalNotificationAdmin)
admin.site.register(TimeAllocation, TimeAllocationAdmin)
