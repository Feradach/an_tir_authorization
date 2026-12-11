
from datetime import date, timedelta
from io import StringIO
import os
from pathlib import Path
import tempfile
from types import SimpleNamespace
from unittest.mock import patch

from dateutil.relativedelta import relativedelta
from django.core import mail
from django.core.exceptions import ValidationError
from django.core.files.uploadedfile import SimpleUploadedFile
from django.core.management import call_command, CommandError
from django.db import IntegrityError
from django.test import TestCase, override_settings
from django.utils import timezone
from django.urls import reverse

from authorizations.models import (
    Authorization,
    AuthorizationAuditEntry,
    AuthorizationNote,
    AuthorizationStatus,
    AuthorizationValidityInterval,
    AuthorizationPortalSetting,
    Branch,
    BranchMarshal,
    Discipline,
    Person,
    ReportValue,
    ReportingPeriod,
    Sanction,
    MembershipRosterEntry,
    Title,
    LegacyAuthorizationRecoveryEntry,
    User,
    UserNote,
    WaiverRecord,
    SupportingDocument,
    SupportingDocumentAuthorization,
    SupportingDocumentPerson,
    WeaponStyle,
)
from authorizations.permissions import validate_reject_authorization
from authorizations.reporting import EQUESTRIAN_TYPE_ORDER, QUARTERLY_DISCIPLINE_MAP, REGION_ORDER, build_current_report_snapshot
from authorizations.views import CreateAuthorizationForm, CreatePersonForm, _apply_profile_form_to_user_and_person
from authorizations.changelog import unreleased_has_displayable_entries
from authorizations.management.commands.populate_restore_validity_intervals import (
    Command as PopulateRestoreValidityIntervalsCommand,
    IntervalCandidate,
)
from authorizations.management.commands.catch_up_validity_intervals import Command as CatchUpValidityIntervalsCommand


class AdditionalCoverageBase(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.status_active, _ = AuthorizationStatus.objects.get_or_create(name='Active')
        cls.status_pending, _ = AuthorizationStatus.objects.get_or_create(name='Awaiting Second Marshal Concurrence')
        cls.status_regional, _ = AuthorizationStatus.objects.get_or_create(name='Awaiting Regional Marshal Approval')
        cls.status_kingdom, _ = AuthorizationStatus.objects.get_or_create(name='Awaiting Kingdom Authorization Officer Review')
        cls.status_pending_waiver, _ = AuthorizationStatus.objects.get_or_create(name='Awaiting Waiver')
        cls.status_needs_concurrence, _ = AuthorizationStatus.objects.get_or_create(name='Awaiting Fighter Concurrence')
        cls.status_pending_background_check, _ = AuthorizationStatus.objects.get_or_create(name='Awaiting Background Check')
        cls.status_revoked, _ = AuthorizationStatus.objects.get_or_create(name='Revoked')
        cls.status_rejected, _ = AuthorizationStatus.objects.get_or_create(name='Rejected')

        cls.branch_an_tir = Branch.objects.create(name='An Tir', type='Kingdom')
        cls.region_summits = Branch.objects.create(name='Summits', type='Region', region=cls.branch_an_tir)
        cls.region_tir_righ = Branch.objects.create(name='Tir Righ', type='Region', region=cls.branch_an_tir)
        cls.branch_gd = Branch.objects.create(name='Barony of Glyn Dwfn', type='Barony', region=cls.region_summits)
        cls.branch_lg = Branch.objects.create(name='Barony of Lions Gate', type='Barony', region=cls.region_tir_righ)
        cls.branch_other = Branch.objects.create(name='Nowhere Other', type='Other', region=cls.region_summits)

        cls.discipline_armored = Discipline.objects.create(name='Armored Combat')
        cls.discipline_rapier = Discipline.objects.create(name='Rapier Combat')
        cls.discipline_youth_armored = Discipline.objects.create(name='Youth Armored')
        cls.discipline_auth_officer = Discipline.objects.create(name='Authorization Officer')
        cls.discipline_earl_marshal = Discipline.objects.create(name='Earl Marshal')
        cls.discipline_seneschal, _ = Discipline.objects.get_or_create(name='Seneschal')

        cls.style_sm_armored = WeaponStyle.objects.create(name='Senior Marshal', discipline=cls.discipline_armored)
        cls.style_jm_armored = WeaponStyle.objects.create(name='Junior Marshal', discipline=cls.discipline_armored)
        cls.style_weapon_armored = WeaponStyle.objects.create(name='Weapon & Shield', discipline=cls.discipline_armored)
        cls.style_polearm_armored = WeaponStyle.objects.create(name='Polearm', discipline=cls.discipline_armored)
        cls.style_single_rapier = WeaponStyle.objects.create(name='Single Sword', discipline=cls.discipline_rapier)

    def setUp(self):
        self._membership_seed = 300000

    def _next_membership(self):
        self._membership_seed += 1
        return str(self._membership_seed)

    def make_person(
        self,
        username,
        sca_name,
        *,
        branch=None,
        membership='auto',
        membership_expiration='auto',
        is_minor=False,
        birthday=None,
        parent=None,
        email=None,
        waiver_expiration=None,
        background_check_expiration=None,
    ):
        if membership == 'auto':
            membership = self._next_membership()
        if membership_expiration == 'auto':
            membership_expiration = date.today() + relativedelta(years=1)

        user = User.objects.create_user(
            username=username,
            password='StrongPass!123',
            email=email or f'{username}@example.com',
            first_name=sca_name.split()[0],
            last_name='Tester',
            membership=membership,
            membership_expiration=membership_expiration,
            birthday=birthday,
            state_province='Oregon',
            country='United States',
            waiver_expiration=waiver_expiration,
            background_check_expiration=background_check_expiration,
            address='123 Main St',
            city='Portland',
            postal_code='97201',
            phone_number='(503) 555-1212',
        )
        person = Person.objects.create(
            user=user,
            sca_name=sca_name,
            branch=branch or self.branch_gd,
            parent=parent,
        )
        return user, person

    def grant_authorization(self, person, style, *, status=None, marshal=None, expiration=None, concurring_fighter=None):
        return Authorization.objects.create(
            person=person,
            style=style,
            status=status or self.status_active,
            marshal=marshal or person,
            expiration=expiration or (date.today() + relativedelta(years=1)),
            concurring_fighter=concurring_fighter,
        )

    def appoint(self, person, branch, discipline):
        return BranchMarshal.objects.create(
            person=person,
            branch=branch,
            discipline=discipline,
            start_date=date.today() - timedelta(days=1),
            end_date=date.today() + relativedelta(years=1),
        )

    def login(self, user):
        self.client.login(username=user.username, password='StrongPass!123')

    def messages_for(self, response):
        return [m.message for m in response.context['messages']]


class PopulateTestValidityIntervalsCommandTests(AdditionalCoverageBase):
    def test_dry_run_reports_intervals_without_creating_them(self):
        _, person = self.make_person('interval_dry_run', 'Interval Dry Run')
        self.grant_authorization(
            person,
            self.style_weapon_armored,
            status=self.status_pending,
            expiration=date(2028, 6, 1),
        )
        out = StringIO()

        call_command('populate_test_validity_intervals', stdout=out)

        self.assertEqual(AuthorizationValidityInterval.objects.count(), 0)
        self.assertIn('Intervals generated from current authorizations: 1', out.getvalue())
        self.assertIn('Dry run only.', out.getvalue())

    def test_write_creates_four_year_two_year_and_effective_end_intervals(self):
        _, adult_person = self.make_person('interval_adult', 'Interval Adult')
        _, minor_person = self.make_person(
            'interval_minor',
            'Interval Minor',
            birthday=date.today() - relativedelta(years=15),
        )
        _, senior_person = self.make_person(
            'interval_senior',
            'Interval Senior',
            membership_expiration=date(2027, 1, 31),
        )
        youth_style = WeaponStyle.objects.create(
            name='Lion - Weapon & Shield',
            discipline=self.discipline_youth_armored,
        )
        adult_authorization = self.grant_authorization(
            adult_person,
            self.style_weapon_armored,
            status=self.status_pending,
            expiration=date(2028, 6, 1),
        )
        minor_authorization = self.grant_authorization(
            minor_person,
            self.style_polearm_armored,
            status=self.status_pending,
            expiration=date(2028, 7, 1),
        )
        youth_authorization = self.grant_authorization(
            adult_person,
            youth_style,
            status=self.status_pending,
            expiration=date(2028, 8, 1),
        )
        senior_authorization = self.grant_authorization(
            senior_person,
            self.style_sm_armored,
            status=self.status_pending,
            expiration=date(2028, 9, 1),
        )
        out = StringIO()

        call_command('populate_test_validity_intervals', '--write', stdout=out)

        adult_interval = AuthorizationValidityInterval.objects.get(authorization=adult_authorization)
        minor_interval = AuthorizationValidityInterval.objects.get(authorization=minor_authorization)
        youth_interval = AuthorizationValidityInterval.objects.get(authorization=youth_authorization)
        senior_interval = AuthorizationValidityInterval.objects.get(authorization=senior_authorization)
        self.assertEqual(adult_interval.start_date, date(2024, 6, 1))
        self.assertEqual(adult_interval.end_date, date(2028, 6, 1))
        self.assertEqual(minor_interval.start_date, date(2026, 7, 1))
        self.assertEqual(minor_interval.end_date, date(2028, 7, 1))
        self.assertEqual(youth_interval.start_date, date(2026, 8, 1))
        self.assertEqual(youth_interval.end_date, date(2028, 8, 1))
        self.assertEqual(senior_interval.start_date, date(2024, 9, 1))
        self.assertEqual(senior_interval.end_date, date(2027, 1, 31))
        self.assertEqual(adult_interval.source, 'manual_repair')
        self.assertIn('Created 4 authorization validity interval(s).', out.getvalue())

    def test_write_estimates_start_when_effective_end_precedes_stored_expiration_start(self):
        _, person = self.make_person(
            'interval_effective_before_start',
            'Interval Effective Before Start',
            membership_expiration=date(2028, 10, 12),
        )
        authorization = self.grant_authorization(
            person,
            WeaponStyle.objects.create(name='Senior Marshal', discipline=self.discipline_rapier),
            status=self.status_pending,
            expiration=date(2036, 12, 8),
        )
        out = StringIO()

        call_command('populate_test_validity_intervals', '--write', stdout=out)

        interval = AuthorizationValidityInterval.objects.get(authorization=authorization)
        self.assertEqual(interval.start_date, date(2024, 10, 12))
        self.assertEqual(interval.end_date, date(2028, 10, 12))
        self.assertIn('Adjusted effective expiration before calculated start: 1', out.getvalue())

    def test_write_refuses_existing_intervals_without_replace(self):
        _, person = self.make_person('interval_existing', 'Interval Existing')
        authorization = self.grant_authorization(
            person,
            self.style_weapon_armored,
            status=self.status_pending,
            expiration=date(2028, 6, 1),
        )
        AuthorizationValidityInterval.objects.create(
            authorization=authorization,
            start_date=date(2024, 6, 1),
            end_date=date(2028, 6, 1),
            source='manual_repair',
        )

        with self.assertRaises(CommandError):
            call_command('populate_test_validity_intervals', '--write')


class AuthorizationValidityIntervalSyncTests(AdditionalCoverageBase):
    def test_active_authorization_create_adds_interval(self):
        _, person = self.make_person('interval_sync_create', 'Interval Sync Create')

        authorization = self.grant_authorization(
            person,
            self.style_weapon_armored,
            expiration=date(2028, 6, 1),
        )

        interval = AuthorizationValidityInterval.objects.get(authorization=authorization)
        self.assertEqual(interval.start_date, date(2024, 6, 1))
        self.assertEqual(interval.end_date, date(2028, 6, 1))
        self.assertEqual(interval.source, 'portal_authorization')

    def test_pending_authorization_create_does_not_add_interval(self):
        _, person = self.make_person('interval_sync_pending', 'Interval Sync Pending')

        authorization = self.grant_authorization(
            person,
            self.style_weapon_armored,
            status=self.status_pending,
            expiration=date(2028, 6, 1),
        )

        self.assertFalse(AuthorizationValidityInterval.objects.filter(authorization=authorization).exists())

    def test_active_renewal_extends_overlapping_interval(self):
        _, person = self.make_person('interval_sync_extend', 'Interval Sync Extend')
        authorization = self.grant_authorization(
            person,
            self.style_weapon_armored,
            expiration=date(2028, 6, 1),
        )

        authorization.expiration = date(2030, 6, 1)
        authorization.save()

        intervals = list(AuthorizationValidityInterval.objects.filter(authorization=authorization).order_by('start_date'))
        self.assertEqual(len(intervals), 1)
        self.assertEqual(intervals[0].start_date, date(2024, 6, 1))
        self.assertEqual(intervals[0].end_date, date(2030, 6, 1))

    def test_active_renewal_after_lapse_adds_new_interval(self):
        _, person = self.make_person('interval_sync_lapse', 'Interval Sync Lapse')
        authorization = self.grant_authorization(
            person,
            self.style_weapon_armored,
            expiration=date(2024, 6, 1),
        )

        authorization.expiration = date(2030, 6, 1)
        authorization.save()

        intervals = list(AuthorizationValidityInterval.objects.filter(authorization=authorization).order_by('start_date'))
        self.assertEqual(len(intervals), 2)
        self.assertEqual((intervals[0].start_date, intervals[0].end_date), (date(2020, 6, 1), date(2024, 6, 1)))
        self.assertEqual((intervals[1].start_date, intervals[1].end_date), (date(2026, 6, 1), date(2030, 6, 1)))

    def test_membership_expiration_update_extends_marshal_interval(self):
        _, person = self.make_person(
            'interval_sync_membership_extend',
            'Interval Sync Membership Extend',
            membership_expiration=date.today() + relativedelta(years=1),
        )
        authorization = self.grant_authorization(
            person,
            self.style_sm_armored,
            expiration=date.today() + relativedelta(years=4),
        )
        original_interval = AuthorizationValidityInterval.objects.get(authorization=authorization)

        person.user.membership_expiration = date.today() + relativedelta(years=2)
        person.user.save(update_fields=['membership_expiration', 'updated_at'])

        interval = AuthorizationValidityInterval.objects.get(authorization=authorization)
        self.assertEqual(interval.start_date, original_interval.start_date)
        self.assertEqual(interval.end_date, date.today() + relativedelta(years=2))

    def test_membership_expiration_update_does_not_extend_marshal_past_authorization_expiration(self):
        _, person = self.make_person(
            'interval_sync_membership_cap',
            'Interval Sync Membership Cap',
            membership_expiration=date(2029, 1, 31),
        )
        authorization = self.grant_authorization(
            person,
            self.style_sm_armored,
            expiration=date(2030, 1, 31),
        )

        person.user.membership_expiration = date(2035, 1, 31)
        person.user.save(update_fields=['membership_expiration', 'updated_at'])

        interval = AuthorizationValidityInterval.objects.get(authorization=authorization)
        self.assertEqual(interval.end_date, date(2030, 1, 31))

    def test_membership_expiration_update_corrects_existing_interval_past_authorization_expiration(self):
        _, person = self.make_person(
            'interval_sync_membership_correct',
            'Interval Sync Membership Correct',
            membership_expiration=date(2029, 1, 31),
        )
        authorization = self.grant_authorization(
            person,
            self.style_sm_armored,
            expiration=date(2030, 1, 31),
        )
        AuthorizationValidityInterval.objects.filter(authorization=authorization).update(end_date=date(2035, 1, 31))

        person.user.membership_expiration = date(2035, 1, 31)
        person.user.save(update_fields=['membership_expiration', 'updated_at'])

        interval = AuthorizationValidityInterval.objects.get(authorization=authorization)
        self.assertEqual(interval.end_date, date(2030, 1, 31))

    def test_membership_expiration_update_backwards_shortens_marshal_interval(self):
        _, person = self.make_person(
            'interval_sync_membership_backward',
            'Interval Sync Membership Backward',
            membership_expiration=date(2035, 1, 31),
        )
        authorization = self.grant_authorization(
            person,
            self.style_sm_armored,
            expiration=date(2030, 1, 31),
        )

        person.user.membership_expiration = date(2028, 1, 31)
        person.user.save(update_fields=['membership_expiration', 'updated_at'])

        interval = AuthorizationValidityInterval.objects.get(authorization=authorization)
        self.assertEqual(interval.end_date, date(2028, 1, 31))

    def test_membership_expiration_update_after_gap_adds_new_interval(self):
        _, person = self.make_person(
            'interval_sync_membership_gap',
            'Interval Sync Membership Gap',
            membership_expiration=date.today() - relativedelta(months=1),
        )
        authorization = self.grant_authorization(
            person,
            self.style_sm_armored,
            expiration=date.today() + relativedelta(years=2),
        )

        person.user.membership_expiration = date.today() + relativedelta(years=1)
        person.user.save(update_fields=['membership_expiration', 'updated_at'])

        intervals = list(AuthorizationValidityInterval.objects.filter(authorization=authorization).order_by('start_date'))
        self.assertEqual(len(intervals), 2)
        self.assertEqual(intervals[1].start_date, date.today())
        self.assertEqual(intervals[1].end_date, date.today() + relativedelta(years=1))

    def test_prerequisite_expiration_update_after_gap_adds_dependent_interval(self):
        _, person = self.make_person('interval_sync_prereq_gap', 'Interval Sync Prereq Gap')
        dagger = WeaponStyle.objects.create(name='Dagger', discipline=self.discipline_rapier)
        single_sword = self.grant_authorization(
            person,
            self.style_single_rapier,
            expiration=date.today() - relativedelta(days=10),
        )
        dependent = self.grant_authorization(
            person,
            dagger,
            expiration=date.today() + relativedelta(years=4),
        )
        AuthorizationValidityInterval.objects.filter(authorization=dependent).delete()
        AuthorizationValidityInterval.objects.create(
            authorization=dependent,
            start_date=date.today() - relativedelta(years=4, days=10),
            end_date=date.today() - relativedelta(days=10),
            source='manual_repair',
        )

        single_sword.expiration = date.today() + relativedelta(years=4)
        single_sword.save()

        intervals = list(AuthorizationValidityInterval.objects.filter(authorization=dependent).order_by('start_date'))
        self.assertEqual(len(intervals), 2)
        self.assertEqual(intervals[1].start_date, date.today())
        self.assertEqual(intervals[1].end_date, dependent.expiration)

    def test_prerequisite_expiration_update_backwards_shortens_dependent_interval(self):
        _, person = self.make_person('interval_sync_prereq_backward', 'Interval Sync Prereq Backward')
        dagger = WeaponStyle.objects.create(name='Backward Dagger', discipline=self.discipline_rapier)
        single_sword = self.grant_authorization(
            person,
            self.style_single_rapier,
            expiration=date(2030, 1, 31),
        )
        dependent = self.grant_authorization(
            person,
            dagger,
            expiration=date(2030, 1, 31),
        )

        single_sword.expiration = date(2028, 1, 31)
        single_sword.save()

        interval = AuthorizationValidityInterval.objects.get(authorization=dependent)
        self.assertEqual(interval.end_date, date(2028, 1, 31))


class PopulateRestoreValidityIntervalsCommandTests(TestCase):
    def test_effective_expiration_shortens_marshal_interval_to_membership(self):
        command = PopulateRestoreValidityIntervalsCommand()

        expiration = command._effective_expiration(
            expiration=date(2028, 9, 1),
            style_name='Senior Marshal',
            discipline_name='Armored Combat',
            membership_expiration=date(2027, 1, 31),
            background_check_expiration=None,
            snapshot_date=date(2026, 6, 5),
        )

        self.assertEqual(expiration, date(2027, 1, 31))

    def test_current_candidate_starts_on_snapshot_when_calculated_start_is_future_but_effectively_current(self):
        command = PopulateRestoreValidityIntervalsCommand()
        person = SimpleNamespace(
            is_current_minor=False,
            user=SimpleNamespace(
                membership_expiration=date(2026, 7, 25),
                background_check_expiration=None,
            ),
        )
        style = SimpleNamespace(
            name='Senior Marshal',
            discipline=SimpleNamespace(name='Rapier Combat'),
        )

        candidate = command._candidate_from_authorization(
            authorization_id=11220,
            person=person,
            style=style,
            expiration=date(2035, 11, 13),
            snapshot_date=date(2026, 6, 10),
            source='portal_authorization',
            note='test note',
        )

        self.assertIsInstance(candidate, IntervalCandidate)
        self.assertEqual(candidate.start_date, date(2026, 6, 10))
        self.assertEqual(candidate.end_date, date(2026, 7, 25))

    def test_current_candidate_skips_when_effective_expiration_is_before_snapshot(self):
        command = PopulateRestoreValidityIntervalsCommand()
        person = SimpleNamespace(
            is_current_minor=False,
            user=SimpleNamespace(
                membership_expiration=date(2026, 6, 9),
                background_check_expiration=None,
            ),
        )
        style = SimpleNamespace(
            name='Senior Marshal',
            discipline=SimpleNamespace(name='Rapier Combat'),
        )

        candidate = command._candidate_from_authorization(
            authorization_id=11220,
            person=person,
            style=style,
            expiration=date(2035, 11, 13),
            snapshot_date=date(2026, 6, 10),
            source='portal_authorization',
            note='test note',
        )

        self.assertEqual(candidate, 'effective_expiration_before_start')

    def test_raw_candidate_starts_on_snapshot_when_calculated_start_is_future_but_effectively_current(self):
        command = PopulateRestoreValidityIntervalsCommand()
        row = {
            'id': 11220,
            'expiration': date(2035, 11, 13),
            'style_name': 'Senior Marshal',
            'discipline_name': 'Rapier Combat',
            'is_minor': False,
            'birthday': None,
            'country': 'United States',
            'state_province': 'Washington',
            'membership_expiration': date(2026, 7, 25),
            'background_check_expiration': None,
        }

        candidate = command._candidate_from_raw_row(
            row,
            date(2026, 6, 10),
            target_authorization_id=11220,
        )

        self.assertIsInstance(candidate, IntervalCandidate)
        self.assertEqual(candidate.start_date, date(2026, 6, 10))
        self.assertEqual(candidate.end_date, date(2026, 7, 25))

    def test_merge_candidates_extends_overlapping_intervals_and_keeps_gaps(self):
        command = PopulateRestoreValidityIntervalsCommand()
        candidates = [
            IntervalCandidate(1, date(2021, 5, 1), date(2025, 5, 1), 'legacy_import', 'legacy'),
            IntervalCandidate(1, date(2024, 5, 1), date(2028, 5, 1), 'portal_authorization', 'current'),
            IntervalCandidate(2, date(2021, 5, 1), date(2025, 5, 1), 'legacy_import', 'legacy'),
            IntervalCandidate(2, date(2025, 6, 1), date(2029, 6, 1), 'portal_authorization', 'current'),
        ]

        merged, counts = command._merge_candidates(candidates)

        self.assertEqual(
            [(interval.authorization_id, interval.start_date, interval.end_date) for interval in merged],
            [
                (1, date(2021, 5, 1), date(2028, 5, 1)),
                (2, date(2021, 5, 1), date(2025, 5, 1)),
                (2, date(2025, 6, 1), date(2029, 6, 1)),
            ],
        )
        self.assertEqual(counts['extended_interval'], 1)
        self.assertEqual(counts['created_interval'], 3)

    def test_raw_candidate_can_attach_reviewed_drift_to_target_authorization(self):
        command = PopulateRestoreValidityIntervalsCommand()
        row = {
            'id': 10,
            'expiration': date(2028, 6, 1),
            'style_name': 'Weapon & Shield',
            'discipline_name': 'Armored Combat',
            'is_minor': False,
            'birthday': None,
            'country': 'United States',
            'state_province': 'Oregon',
            'membership_expiration': None,
            'background_check_expiration': None,
        }

        candidate = command._candidate_from_raw_row(
            row,
            date(2025, 5, 9),
            target_authorization_id=99,
            target_drifted=True,
        )

        self.assertEqual(candidate.authorization_id, 99)
        self.assertEqual(candidate.start_date, date(2024, 6, 1))
        self.assertEqual(candidate.end_date, date(2028, 6, 1))
        self.assertIn('manually reviewed', candidate.note)


class CatchUpValidityIntervalsCommandTests(TestCase):
    def test_action_for_identifies_unchanged_created_and_gap_interval(self):
        command = CatchUpValidityIntervalsCommand()
        existing = [
            SimpleNamespace(start_date=date(2024, 1, 1), end_date=date(2028, 1, 1), source='legacy_import'),
        ]

        self.assertEqual(command._action_for(existing, existing), 'unchanged')
        self.assertEqual(command._action_for([], existing), 'created')
        self.assertEqual(
            command._action_for(
                existing,
                existing + [SimpleNamespace(start_date=date(2028, 2, 1), end_date=date(2032, 2, 1), source='portal_authorization')],
            ),
            'added_gap_interval',
        )

    def test_requires_since_or_all(self):
        with self.assertRaises(CommandError):
            call_command('catch_up_validity_intervals')


class RepairMergedAccountHistoryCommandTests(AdditionalCoverageBase):
    def _merged_pair(self, source_username='repair_merge_source', survivor_username='repair_merge_survivor'):
        survivor_user, survivor_person = self.make_person(survivor_username, 'Repair Merge Shared')
        source_user, source_person = self.make_person(source_username, 'Repair Merge Shared')
        source_user.merged_into = survivor_user
        source_user.merged_at = timezone.now()
        source_user.is_active = False
        source_user.save()
        return source_user, source_person, survivor_user, survivor_person

    def test_dry_run_reports_repair_without_changing_rows(self):
        source_user, source_person, survivor_user, survivor_person = self._merged_pair(
            'repair_merge_dry_source',
            'repair_merge_dry_survivor',
        )
        source_auth = self.grant_authorization(source_person, self.style_weapon_armored)
        UserNote.objects.create(
            person=source_person,
            created_by=source_user,
            note_type='officer_note',
            note='Source note still on tombstoned account.',
        )
        out = StringIO()

        call_command('repair_merged_account_history', stdout=out)

        source_auth.refresh_from_db()
        self.assertEqual(source_auth.person, source_person)
        self.assertTrue(UserNote.objects.filter(person=source_person, created_by=source_user).exists())
        self.assertIn('Merged source accounts found: 1', out.getvalue())
        self.assertIn(f'source_user_id={source_user.id} -> survivor_user_id={survivor_user.id}', out.getvalue())
        self.assertIn('Dry run only.', out.getvalue())

    def test_apply_reattaches_surviving_source_history_to_survivor(self):
        source_user, source_person, survivor_user, survivor_person = self._merged_pair()
        survivor_auth = self.grant_authorization(
            survivor_person,
            self.style_weapon_armored,
            marshal=source_person,
        )
        source_auth = self.grant_authorization(
            source_person,
            self.style_weapon_armored,
            marshal=source_person,
        )
        source_auth.updated_at = timezone.now() + timedelta(minutes=1)
        source_auth.save(update_fields=['updated_at'])
        source_only_auth = self.grant_authorization(
            source_person,
            self.style_polearm_armored,
            marshal=source_person,
        )

        AuthorizationValidityInterval.objects.create(
            authorization=survivor_auth,
            start_date=date(2024, 1, 1),
            end_date=date(2024, 12, 31),
            source='legacy_import',
            created_by=source_user,
            note='Loser interval still exists.',
        )
        AuthorizationValidityInterval.objects.create(
            authorization=source_auth,
            start_date=date(2025, 1, 1),
            end_date=date(2025, 12, 31),
            source='legacy_import',
            created_by=source_user,
            note='Winner interval still exists.',
        )
        AuthorizationNote.objects.create(
            authorization=survivor_auth,
            created_by=source_user,
            action='marshal_proposed',
            note='Loser note still exists.',
        )
        UserNote.objects.create(
            person=source_person,
            created_by=source_user,
            note_type='officer_note',
            note='Source user note still exists.',
        )
        AuthorizationAuditEntry.objects.create(
            authorization=survivor_auth,
            person=source_person,
            style=self.style_weapon_armored,
            event_type='created',
            changed_by=source_user,
            before_person=source_person,
            after_person=source_person,
            before_marshal=source_person,
            after_marshal=source_person,
            before_created_by=source_user,
            after_created_by=source_user,
        )
        document = SupportingDocument.objects.create(
            document_type=SupportingDocument.DocumentType.BACKGROUND_CHECK,
            file=SimpleUploadedFile('repair-merged-history-bg.pdf', b'repair merged history bg'),
            uploaded_by=source_user,
            reviewed_by=source_user,
            reviewed_at=timezone.now(),
        )
        duplicate_document = SupportingDocument.objects.create(
            document_type=SupportingDocument.DocumentType.BACKGROUND_CHECK,
            file=SimpleUploadedFile('repair-merged-history-dupe-bg.pdf', b'repair merged history duplicate bg'),
            uploaded_by=source_user,
        )
        SupportingDocumentPerson.objects.create(document=document, person=source_person)
        SupportingDocumentPerson.objects.create(document=duplicate_document, person=source_person)
        SupportingDocumentPerson.objects.create(document=duplicate_document, person=survivor_person)
        SupportingDocumentAuthorization.objects.create(document=document, authorization=survivor_auth)
        WaiverRecord.objects.create(
            covered_user=source_user,
            signer_user=source_user,
            recorded_by=source_user,
            source=WaiverRecord.Source.PAPER_WAIVER,
            waiver_type=WaiverRecord.WaiverType.ADULT,
            resulting_waiver_expiration=date.today() + relativedelta(years=1),
        )
        LegacyAuthorizationRecoveryEntry.objects.create(
            person=source_person,
            style=self.style_weapon_armored,
            marshal=source_person,
            second_marshal=source_person,
            concurring_officer=source_person,
            auth_date=date(2025, 5, 1),
            expiration=date(2029, 5, 1),
            authorization=survivor_auth,
            previous_marshal=source_person,
            previous_concurring_fighter=source_person,
            created_by=source_user,
        )
        Sanction.objects.create(
            person=source_person,
            discipline=self.discipline_armored,
            style=self.style_weapon_armored,
            start_date=date.today(),
            end_date=date.today() + timedelta(days=30),
            issue_note='Source sanction still exists.',
            issued_by=source_user,
            created_by=source_user,
            updated_by=source_user,
        )
        BranchMarshal.objects.create(
            person=source_person,
            branch=self.branch_gd,
            discipline=self.discipline_armored,
            start_date=date.today() - timedelta(days=1),
            end_date=date.today() + timedelta(days=30),
            created_by=source_user,
            updated_by=source_user,
        )
        out = StringIO()

        call_command('repair_merged_account_history', '--apply', stdout=out)

        source_auth.refresh_from_db()
        source_only_auth.refresh_from_db()
        self.assertEqual(source_auth.person, survivor_person)
        self.assertEqual(source_auth.marshal, survivor_person)
        self.assertEqual(source_only_auth.person, survivor_person)
        self.assertFalse(Authorization.objects.filter(pk=survivor_auth.pk).exists())

        interval_dates = set(
            AuthorizationValidityInterval.objects.filter(authorization=source_auth)
            .values_list('start_date', 'end_date')
        )
        self.assertIn((date(2024, 1, 1), date(2024, 12, 31)), interval_dates)
        self.assertIn((date(2025, 1, 1), date(2025, 12, 31)), interval_dates)
        self.assertTrue(
            AuthorizationNote.objects.filter(
                authorization=source_auth,
                created_by=survivor_user,
            ).exists()
        )
        self.assertTrue(UserNote.objects.filter(person=survivor_person, created_by=survivor_user).exists())
        self.assertTrue(
            AuthorizationAuditEntry.objects.filter(
                authorization=source_auth,
                person=survivor_person,
                changed_by=survivor_user,
                before_person=survivor_person,
                after_person=survivor_person,
            ).exists()
        )
        self.assertEqual(SupportingDocumentPerson.objects.filter(document=document, person=survivor_person).count(), 1)
        self.assertEqual(
            SupportingDocumentPerson.objects.filter(document=duplicate_document, person=survivor_person).count(),
            1,
        )
        self.assertTrue(
            SupportingDocumentAuthorization.objects.filter(document=document, authorization=source_auth).exists()
        )
        document.refresh_from_db()
        self.assertEqual(document.uploaded_by, survivor_user)
        self.assertEqual(document.reviewed_by, survivor_user)
        self.assertTrue(
            WaiverRecord.objects.filter(
                covered_user=survivor_user,
                signer_user=survivor_user,
                recorded_by=survivor_user,
            ).exists()
        )
        self.assertTrue(
            LegacyAuthorizationRecoveryEntry.objects.filter(
                person=survivor_person,
                marshal=survivor_person,
                second_marshal=survivor_person,
                concurring_officer=survivor_person,
                previous_marshal=survivor_person,
                previous_concurring_fighter=survivor_person,
                authorization=source_auth,
                created_by=survivor_user,
            ).exists()
        )
        self.assertTrue(
            Sanction.objects.filter(
                person=survivor_person,
                issued_by=survivor_user,
                created_by=survivor_user,
                updated_by=survivor_user,
            ).exists()
        )
        self.assertTrue(
            BranchMarshal.objects.filter(
                person=survivor_person,
                created_by=survivor_user,
                updated_by=survivor_user,
            ).exists()
        )
        self.assertIn('Merged account history repair complete.', out.getvalue())


class ActivatePendingWaiverAuthorizationsCommandTests(AdditionalCoverageBase):
    def test_dry_run_reports_matching_authorizations_without_changing_status(self):
        user, person = self.make_person(
            'pending_waiver_repair_dry_run',
            'Pending Waiver Repair Dry Run',
            waiver_expiration=date.today() + timedelta(days=30),
        )
        authorization = self.grant_authorization(
            person,
            self.style_weapon_armored,
            status=self.status_pending_waiver,
        )
        out = StringIO()

        call_command('activate_pending_waiver_authorizations', stdout=out)

        authorization.refresh_from_db()
        self.assertEqual(authorization.status, self.status_pending_waiver)
        self.assertIn('Found 1 waiver-blocked authorization', out.getvalue())
        self.assertIn(f'authorization_id={authorization.id} person_id={person.pk} user_id={user.id}', out.getvalue())
        self.assertIn('status Awaiting Waiver', out.getvalue())
        self.assertIn('Dry run only.', out.getvalue())

    def test_apply_activates_only_authorizations_for_current_waivers(self):
        _, current_person = self.make_person(
            'pending_waiver_repair_apply',
            'Pending Waiver Repair Apply',
            waiver_expiration=date.today() + timedelta(days=30),
        )
        _, expired_person = self.make_person(
            'pending_waiver_repair_expired',
            'Pending Waiver Repair Expired',
            waiver_expiration=date.today() - timedelta(days=1),
        )
        _, no_waiver_person = self.make_person(
            'pending_waiver_repair_none',
            'Pending Waiver Repair None',
            waiver_expiration=None,
        )
        current_authorization = self.grant_authorization(
            current_person,
            self.style_weapon_armored,
            status=self.status_pending_waiver,
        )
        expired_authorization = self.grant_authorization(
            expired_person,
            self.style_weapon_armored,
            status=self.status_pending_waiver,
        )
        no_waiver_authorization = self.grant_authorization(
            no_waiver_person,
            self.style_weapon_armored,
            status=self.status_pending_waiver,
        )
        out = StringIO()

        call_command('activate_pending_waiver_authorizations', '--apply', stdout=out)

        current_authorization.refresh_from_db()
        expired_authorization.refresh_from_db()
        no_waiver_authorization.refresh_from_db()
        self.assertEqual(current_authorization.status, self.status_active)
        self.assertEqual(expired_authorization.status, self.status_pending_waiver)
        self.assertEqual(no_waiver_authorization.status, self.status_pending_waiver)
        self.assertTrue(AuthorizationValidityInterval.objects.filter(authorization=current_authorization).exists())
        self.assertFalse(AuthorizationValidityInterval.objects.filter(authorization=expired_authorization).exists())
        self.assertFalse(AuthorizationValidityInterval.objects.filter(authorization=no_waiver_authorization).exists())
        self.assertIn('Marked 1 authorization(s) Active.', out.getvalue())

    def test_apply_activates_legacy_needs_waiver_authorizations(self):
        needs_waiver_status = AuthorizationStatus.objects.create(name='Needs Waiver')
        _, current_person = self.make_person(
            'needs_waiver_repair_apply',
            'Needs Waiver Repair Apply',
            waiver_expiration=date.today() + timedelta(days=30),
        )
        authorization = self.grant_authorization(
            current_person,
            self.style_weapon_armored,
            status=needs_waiver_status,
        )
        out = StringIO()

        call_command('activate_pending_waiver_authorizations', '--apply', stdout=out)

        authorization.refresh_from_db()
        self.assertEqual(authorization.status, self.status_active)
        self.assertTrue(AuthorizationValidityInterval.objects.filter(authorization=authorization).exists())
        self.assertIn('Marked 1 authorization(s) Active.', out.getvalue())

    def test_dry_run_does_not_match_kingdom_equestrian_waiver_review(self):
        needs_kingdom_waiver_status = AuthorizationStatus.objects.create(name='Needs Kingdom Equestrian Waiver')
        _, current_person = self.make_person(
            'kingdom_waiver_repair_skip',
            'Kingdom Waiver Repair Skip',
            waiver_expiration=date.today() + timedelta(days=30),
        )
        authorization = self.grant_authorization(
            current_person,
            self.style_weapon_armored,
            status=needs_kingdom_waiver_status,
        )
        out = StringIO()

        call_command('activate_pending_waiver_authorizations', '--apply', stdout=out)

        authorization.refresh_from_db()
        self.assertEqual(authorization.status, needs_kingdom_waiver_status)
        self.assertFalse(AuthorizationValidityInterval.objects.filter(authorization=authorization).exists())
        self.assertIn('No waiver-blocked authorizations were found', out.getvalue())


class ProfileFormWaiverActivationTests(AdditionalCoverageBase):
    def test_profile_update_roster_waiver_activates_pending_waiver_authorizations(self):
        actor_user, _ = self.make_person('profile_waiver_actor', 'Profile Waiver Actor')
        target_user, target_person = self.make_person(
            'profile_waiver_target',
            'Profile Waiver Target',
            membership=None,
            membership_expiration=None,
            waiver_expiration=None,
        )
        authorization = self.grant_authorization(
            target_person,
            self.style_weapon_armored,
            status=self.status_pending_waiver,
        )
        membership_expiration = date.today() + relativedelta(years=2)
        MembershipRosterEntry.objects.create(
            membership_number='77997799',
            first_name=target_user.first_name,
            last_name=target_user.last_name,
            membership_expiration=membership_expiration,
            has_society_waiver=True,
        )
        profile_form = SimpleNamespace(cleaned_data={
            'email': target_user.email,
            'username': target_user.username,
            'first_name': target_user.first_name,
            'last_name': target_user.last_name,
            'membership': '77997799',
            'membership_expiration': membership_expiration,
            'address': target_user.address,
            'address2': target_user.address2,
            'city': target_user.city,
            'state_province': target_user.state_province,
            'postal_code': target_user.postal_code,
            'country': target_user.country,
            'phone_number': target_user.phone_number,
            'birthday': target_user.birthday,
            'background_check_expiration': target_user.background_check_expiration,
            'sca_name': target_person.sca_name,
            'title': target_person.title,
            'branch': target_person.branch,
            'parent_id': target_person.parent,
            'parent_sca_name': target_person.parent_sca_name,
            'parent_first_name': target_person.parent_first_name,
            'parent_last_name': target_person.parent_last_name,
        })

        _apply_profile_form_to_user_and_person(profile_form, target_user, target_person, actor_user)

        target_user.refresh_from_db()
        authorization.refresh_from_db()
        self.assertEqual(target_user.waiver_expiration, membership_expiration)
        self.assertEqual(authorization.status, self.status_active)


class AddAuthorizationSecurityTests(AdditionalCoverageBase):
    def test_basket_rejects_sanctioned_style_and_processes_styles_on_both_sides(self):
        acting_user, acting_person = self.make_person('basket_marshal', 'Basket Marshal')
        self.grant_authorization(acting_person, self.style_sm_armored)
        target_user, target_person = self.make_person('basket_target', 'Basket Target')
        third_style = WeaponStyle.objects.create(name='Two-Handed', discipline=self.discipline_armored)
        Sanction.objects.create(
            person=target_person,
            discipline=self.discipline_armored,
            style=self.style_polearm_armored,
            start_date=date.today(),
            end_date=date.today() + timedelta(days=30),
            issue_note='Style-specific sanction.',
            issued_by=acting_user,
        )
        self.client.force_login(acting_user)

        response = self.client.post(
            reverse('fighter', kwargs={'person_id': target_user.id}),
            {
                'action': 'add_authorization',
                'discipline': self.discipline_armored.id,
                'weapon_styles': [self.style_weapon_armored.id, self.style_polearm_armored.id, third_style.id],
            },
            follow=True,
        )

        self.assertCountEqual(
            Authorization.objects.filter(person=target_person).values_list('style_id', 'status_id'),
            [
                (self.style_weapon_armored.id, self.status_needs_concurrence.id),
                (third_style.id, self.status_needs_concurrence.id),
            ],
        )
        self.assertIn(
            'Polearm (Armored Combat) was skipped. '
            'Cannot issue an authorization while a sanction is active for this style or discipline.',
            self.messages_for(response),
        )

    def test_basket_reports_unavailable_and_unauthorized_styles_and_keeps_valid_style(self):
        acting_user, acting_person = self.make_person('basket_scoped_marshal', 'Basket Scoped Marshal')
        self.grant_authorization(acting_person, self.style_sm_armored)
        target_user, target_person = self.make_person('basket_scoped_target', 'Basket Scoped Target')
        self.client.force_login(acting_user)

        response = self.client.post(
            reverse('fighter', kwargs={'person_id': target_user.id}),
            {
                'action': 'add_authorization',
                'discipline': self.discipline_rapier.id,
                'weapon_styles': ['invalid', '999999', self.style_single_rapier.id, self.style_weapon_armored.id],
            },
            follow=True,
        )

        self.assertCountEqual(
            Authorization.objects.filter(person=target_person).values_list('style_id', flat=True),
            [self.style_weapon_armored.id],
        )
        feedback = self.messages_for(response)
        self.assertIn('An invalid authorization selection was skipped.', feedback)
        self.assertIn('Authorization selection 999999 is no longer available.', feedback)
        self.assertTrue(any(message.startswith('Single Sword (Rapier Combat) was skipped.') for message in feedback))

    def test_basket_checks_witness_eligibility_for_each_discipline(self):
        officer_user, officer = self.make_person('basket_officer', 'Basket Officer')
        self.appoint(officer, self.branch_an_tir, self.discipline_auth_officer)
        marshal_user, marshal = self.make_person('basket_dual_marshal', 'Basket Dual Marshal')
        self.grant_authorization(marshal, self.style_sm_armored)
        rapier_marshal = WeaponStyle.objects.create(name='Senior Marshal', discipline=self.discipline_rapier)
        self.grant_authorization(marshal, rapier_marshal)
        waiver_expiration = date.today() + relativedelta(years=1)
        witness_user, witness = self.make_person('basket_witness', 'Basket Witness', waiver_expiration=waiver_expiration)
        self.grant_authorization(witness, self.style_weapon_armored, marshal=marshal)
        target_user, target = self.make_person('basket_witness_target', 'Basket Witness Target', waiver_expiration=waiver_expiration)
        self.client.force_login(officer_user)

        response = self.client.post(
            reverse('fighter', kwargs={'person_id': target_user.id}),
            {
                'action': 'add_authorization',
                'discipline': self.discipline_rapier.id,
                'weapon_styles': [self.style_weapon_armored.id, self.style_single_rapier.id],
                'marshal_id': marshal_user.id,
                'concurring_fighter_id': witness_user.id,
            },
            follow=True,
        )

        applied = Authorization.objects.get(person=target, style=self.style_weapon_armored)
        self.assertEqual(applied.status, self.status_active)
        self.assertEqual(applied.concurring_fighter, witness)
        self.assertFalse(Authorization.objects.filter(person=target, style=self.style_single_rapier).exists())
        self.assertIn(
            f'Single Sword (Rapier Combat) was skipped. {witness.sca_name} was not authorized in '
            f'Rapier Combat on {date.today().isoformat()} and cannot concur.',
            self.messages_for(response),
        )

    def test_non_authorization_officer_cannot_spoof_marshal_id(self):
        acting_user, acting_person = self.make_person('addauth_actor', 'AddAuth Actor')
        self.grant_authorization(acting_person, self.style_sm_armored)

        selected_user, selected_person = self.make_person('addauth_selected', 'AddAuth Selected')
        target_user, target_person = self.make_person('addauth_target', 'AddAuth Target')

        self.login(acting_user)
        response = self.client.post(
            reverse('fighter', kwargs={'person_id': target_user.id}),
            {
                'action': 'add_authorization',
                'discipline': str(self.discipline_armored.id),
                'weapon_styles': [str(self.style_weapon_armored.id)],
                'marshal_id': str(selected_user.id),
            },
            follow=True,
        )

        messages = self.messages_for(response)
        self.assertIn('You are not allowed to specify an authorizing marshal.', messages)
        self.assertFalse(
            Authorization.objects.filter(person=target_person, style=self.style_weapon_armored).exists()
        )

    def test_authorization_officer_selected_marshal_must_be_senior_in_discipline(self):
        ao_user, ao_person = self.make_person('addauth_ao', 'AddAuth AO')
        self.appoint(ao_person, self.branch_an_tir, self.discipline_auth_officer)

        selected_user, selected_person = self.make_person('addauth_not_senior', 'Not Senior')
        target_user, target_person = self.make_person('addauth_target2', 'AddAuth Target2')

        self.login(ao_user)
        response = self.client.post(
            reverse('fighter', kwargs={'person_id': target_user.id}),
            {
                'action': 'add_authorization',
                'discipline': str(self.discipline_armored.id),
                'weapon_styles': [str(self.style_weapon_armored.id)],
                'marshal_id': str(selected_user.id),
            },
            follow=True,
        )

        messages = self.messages_for(response)
        self.assertTrue(any('is not a senior marshal in Armored Combat' in m for m in messages))
        self.assertFalse(
            Authorization.objects.filter(person=target_person, style=self.style_weapon_armored).exists()
        )

    def test_authorization_officer_can_set_marshal_id_when_selected_is_senior(self):
        ao_user, ao_person = self.make_person('addauth_ao_ok', 'AddAuth AO OK')
        self.appoint(ao_person, self.branch_an_tir, self.discipline_auth_officer)

        selected_user, selected_person = self.make_person('addauth_senior', 'Selected Senior')
        self.grant_authorization(selected_person, self.style_sm_armored)

        target_user, target_person = self.make_person('addauth_target3', 'AddAuth Target3', waiver_expiration=date.today() + relativedelta(years=1))
        # Keep concurrence from kicking in by giving target an existing active auth in the same discipline.
        self.grant_authorization(target_person, self.style_polearm_armored, status=self.status_active, marshal=selected_person)

        self.login(ao_user)
        response = self.client.post(
            reverse('fighter', kwargs={'person_id': target_user.id}),
            {
                'action': 'add_authorization',
                'discipline': str(self.discipline_armored.id),
                'weapon_styles': [str(self.style_weapon_armored.id)],
                'marshal_id': str(selected_user.id),
            },
            follow=True,
        )

        created = Authorization.objects.get(person=target_person, style=self.style_weapon_armored)
        self.assertEqual(created.marshal, selected_person)
        self.assertEqual(created.status, self.status_active)
        self.assertEqual(response.status_code, 200)

    def test_staff_authorization_officer_cannot_authorize_without_senior_marshal_status(self):
        staff_user, staff_person = self.make_person('addauth_staff_ao', 'AddAuth Staff AO')
        staff_user.is_staff = True
        staff_user.save()
        target_user, target_person = self.make_person(
            'addauth_staff_ao_target',
            'AddAuth Staff AO Target',
            waiver_expiration=date.today() + relativedelta(years=1),
        )
        # Keep concurrence from kicking in by giving target an existing active auth in the same discipline.
        self.grant_authorization(target_person, self.style_polearm_armored, status=self.status_active, marshal=staff_person)

        self.login(staff_user)
        response = self.client.post(
            reverse('fighter', kwargs={'person_id': target_user.id}),
            {
                'action': 'add_authorization',
                'discipline': str(self.discipline_armored.id),
                'weapon_styles': [str(self.style_weapon_armored.id)],
            },
            follow=True,
        )

        self.assertEqual(response.status_code, 200)
        self.assertFalse(Authorization.objects.filter(person=target_person, style=self.style_weapon_armored).exists())
        self.assertContains(
            response,
            'AddAuth Staff AO is not a senior marshal in Armored Combat and cannot authorize authorizations.',
        )

    def test_staff_authorization_officer_form_shows_all_authorization_disciplines(self):
        staff_user, _ = self.make_person('addauth_staff_form_ao', 'AddAuth Staff Form AO')
        staff_user.is_staff = True
        staff_user.save()

        form = CreateAuthorizationForm(user=staff_user)

        self.assertIn(self.discipline_armored, form.fields['discipline'].queryset)
        self.assertNotIn(self.discipline_auth_officer, form.fields['discipline'].queryset)

    def test_marshal_authorization_requires_current_membership(self):
        acting_user, acting_person = self.make_person('addauth_membership_actor', 'Membership Actor')
        self.grant_authorization(acting_person, self.style_sm_armored)

        target_user, target_person = self.make_person(
            'addauth_membership_target',
            'Membership Target',
            membership=None,
            membership_expiration=None,
        )

        self.login(acting_user)
        response = self.client.post(
            reverse('fighter', kwargs={'person_id': target_user.id}),
            {
                'action': 'add_authorization',
                'discipline': str(self.discipline_armored.id),
                'weapon_styles': [str(self.style_jm_armored.id)],
            },
            follow=True,
        )

        messages = self.messages_for(response)
        self.assertIn('Must be a current member to be authorized as a marshal.', messages)
        self.assertFalse(
            Authorization.objects.filter(person=target_person, style=self.style_jm_armored).exists()
        )

    def test_non_marshal_authorization_goes_pending_waiver_when_no_waiver(self):
        acting_user, acting_person = self.make_person('addauth_waiver_actor', 'Waiver Actor')
        self.grant_authorization(acting_person, self.style_sm_armored)

        target_user, target_person = self.make_person(
            'addauth_waiver_target',
            'Waiver Target',
            membership=None,
            membership_expiration=None,
            waiver_expiration=None,
        )
        self.grant_authorization(target_person, self.style_polearm_armored, status=self.status_active, marshal=acting_person)

        self.login(acting_user)
        response = self.client.post(
            reverse('fighter', kwargs={'person_id': target_user.id}),
            {
                'action': 'add_authorization',
                'discipline': str(self.discipline_armored.id),
                'weapon_styles': [str(self.style_weapon_armored.id)],
            },
            follow=True,
        )

        created = Authorization.objects.get(person=target_person, style=self.style_weapon_armored)
        self.assertEqual(created.status, self.status_pending_waiver)
        self.assertEqual(response.status_code, 200)

    def test_existing_non_marshal_update_clears_concurring_fighter_when_concurrence_not_required(self):
        acting_user, acting_person = self.make_person('addauth_clear_actor', 'Clear Actor')
        self.grant_authorization(acting_person, self.style_sm_armored)

        target_user, target_person = self.make_person(
            'addauth_clear_target',
            'Clear Target',
            waiver_expiration=date.today() + relativedelta(years=1),
        )
        _, concurring_person = self.make_person('addauth_clear_concur', 'Clear Concur')
        existing = self.grant_authorization(
            target_person,
            self.style_weapon_armored,
            status=self.status_active,
            marshal=acting_person,
            concurring_fighter=concurring_person,
        )

        self.login(acting_user)
        response = self.client.post(
            reverse('fighter', kwargs={'person_id': target_user.id}),
            {
                'action': 'add_authorization',
                'discipline': str(self.discipline_armored.id),
                'weapon_styles': [str(self.style_weapon_armored.id)],
            },
            follow=True,
        )

        existing.refresh_from_db()
        self.assertIsNone(existing.concurring_fighter)
        self.assertEqual(existing.status, self.status_active)
        self.assertEqual(response.status_code, 200)

    def test_pending_duplicate_is_rejected_in_add_authorization(self):
        acting_user, acting_person = self.make_person('addauth_pending_actor', 'Awaiting Second Marshal Concurrence Actor')
        self.grant_authorization(acting_person, self.style_sm_armored)
        target_user, target_person = self.make_person('addauth_pending_target', 'Awaiting Second Marshal Concurrence Target')
        self.grant_authorization(target_person, self.style_weapon_armored, status=self.status_pending, marshal=acting_person)

        self.login(acting_user)
        response = self.client.post(
            reverse('fighter', kwargs={'person_id': target_user.id}),
            {
                'action': 'add_authorization',
                'discipline': str(self.discipline_armored.id),
                'weapon_styles': [str(self.style_weapon_armored.id)],
            },
            follow=True,
        )

        messages = self.messages_for(response)
        self.assertIn('Cannot renew a pending authorization.', messages)

    def test_sanctioned_duplicate_is_rejected_in_add_authorization(self):
        acting_user, acting_person = self.make_person('addauth_sanctioned_actor', 'Sanctioned Actor')
        self.grant_authorization(acting_person, self.style_sm_armored)
        target_user, target_person = self.make_person('addauth_sanctioned_target', 'Sanctioned Target')
        Sanction.objects.create(
            person=target_person,
            discipline=self.discipline_armored,
            style=self.style_weapon_armored,
            start_date=date.today(),
            end_date=date.today() + relativedelta(days=30),
            issue_note='Sanctioned for add auth test.',
            issued_by=acting_user,
        )

        self.login(acting_user)
        response = self.client.post(
            reverse('fighter', kwargs={'person_id': target_user.id}),
            {
                'action': 'add_authorization',
                'discipline': str(self.discipline_armored.id),
                'weapon_styles': [str(self.style_weapon_armored.id)],
            },
            follow=True,
        )

        messages = self.messages_for(response)
        self.assertIn('Cannot issue an authorization while a sanction is active for this style or discipline.', messages)

    def test_earl_marshal_office_alone_cannot_issue_authorizations(self):
        earl_user, earl_person = self.make_person('addauth_earl_only', 'AddAuth Earl Only')
        self.appoint(earl_person, self.branch_an_tir, self.discipline_earl_marshal)
        target_user, target_person = self.make_person('addauth_target_earl_only', 'AddAuth Target Earl Only')

        self.login(earl_user)
        response = self.client.post(
            reverse('fighter', kwargs={'person_id': target_user.id}),
            {
                'action': 'add_authorization',
                'discipline': str(self.discipline_armored.id),
                'weapon_styles': [str(self.style_weapon_armored.id)],
            },
            follow=True,
        )

        messages = self.messages_for(response)
        self.assertTrue(any('is not a senior marshal in Armored Combat' in m for m in messages))
        self.assertFalse(
            Authorization.objects.filter(person=target_person, style=self.style_weapon_armored).exists()
        )

    def test_earl_marshal_can_issue_when_actually_senior_in_discipline(self):
        earl_user, earl_person = self.make_person('addauth_earl_senior', 'AddAuth Earl Senior')
        self.appoint(earl_person, self.branch_an_tir, self.discipline_earl_marshal)
        self.grant_authorization(earl_person, self.style_sm_armored)

        target_user, target_person = self.make_person(
            'addauth_target_earl_senior',
            'AddAuth Target Earl Senior',
            waiver_expiration=date.today() + relativedelta(years=1),
        )
        # Keep concurrence from triggering by ensuring target already has an active authorization in the discipline.
        self.grant_authorization(target_person, self.style_polearm_armored, status=self.status_active, marshal=earl_person)

        self.login(earl_user)
        response = self.client.post(
            reverse('fighter', kwargs={'person_id': target_user.id}),
            {
                'action': 'add_authorization',
                'discipline': str(self.discipline_armored.id),
                'weapon_styles': [str(self.style_weapon_armored.id)],
            },
            follow=True,
        )

        created = Authorization.objects.get(person=target_person, style=self.style_weapon_armored)
        self.assertEqual(created.marshal, earl_person)
        self.assertEqual(created.status, self.status_active)
        self.assertEqual(response.status_code, 200)


class AuthorizationOfficerSignOffFlagTests(AdditionalCoverageBase):
    def _set_sign_off(self, enabled: bool):
        AuthorizationPortalSetting.objects.update_or_create(
            pk=1,
            defaults={'require_kao_verification': enabled},
        )

    def test_retired_concurrence_bypass_command_is_unavailable(self):
        with self.assertRaises(CommandError):
            call_command('advance_fighter_concurrence_authorizations', '--write', stdout=StringIO())

    def test_sign_off_disabled_new_non_marshal_can_become_active(self):
        acting_user, acting_person = self.make_person('signoff_off_actor', 'Signoff Off Actor')
        self.grant_authorization(acting_person, self.style_sm_armored)

        target_user, target_person = self.make_person(
            'signoff_off_target',
            'Signoff Off Target',
            waiver_expiration=date.today() + relativedelta(years=1),
        )
        self.grant_authorization(target_person, self.style_polearm_armored, status=self.status_active, marshal=acting_person)

        self.login(acting_user)
        self._set_sign_off(False)
        response = self.client.post(
            reverse('fighter', kwargs={'person_id': target_user.id}),
            {
                'action': 'add_authorization',
                'discipline': str(self.discipline_armored.id),
                'weapon_styles': [str(self.style_weapon_armored.id)],
            },
            follow=True,
        )

        created = Authorization.objects.get(person=target_person, style=self.style_weapon_armored)
        self.assertEqual(created.status, self.status_active)
        self.assertEqual(response.status_code, 200)

    def test_sign_off_enabled_new_non_marshal_is_needs_kingdom_approval(self):
        acting_user, acting_person = self.make_person('signoff_on_actor', 'Signoff On Actor')
        self.grant_authorization(acting_person, self.style_sm_armored)

        target_user, target_person = self.make_person(
            'signoff_on_target',
            'Signoff On Target',
            waiver_expiration=date.today() + relativedelta(years=1),
        )
        self.grant_authorization(target_person, self.style_polearm_armored, status=self.status_active, marshal=acting_person)

        self.login(acting_user)
        self._set_sign_off(True)
        response = self.client.post(
            reverse('fighter', kwargs={'person_id': target_user.id}),
            {
                'action': 'add_authorization',
                'discipline': str(self.discipline_armored.id),
                'weapon_styles': [str(self.style_weapon_armored.id)],
            },
            follow=True,
        )

        created = Authorization.objects.get(person=target_person, style=self.style_weapon_armored)
        self.assertEqual(created.status, self.status_kingdom)
        self.assertEqual(response.status_code, 200)

    def test_sign_off_enabled_current_existing_non_marshal_update_stays_active(self):
        acting_user, acting_person = self.make_person('signoff_upd_actor', 'Signoff Upd Actor')
        self.grant_authorization(acting_person, self.style_sm_armored)

        target_user, target_person = self.make_person(
            'signoff_upd_target',
            'Signoff Upd Target',
            waiver_expiration=date.today() + relativedelta(years=1),
        )
        existing = self.grant_authorization(
            target_person,
            self.style_weapon_armored,
            status=self.status_active,
            marshal=acting_person,
        )
        original_expiration = existing.expiration

        self.login(acting_user)
        self._set_sign_off(True)
        response = self.client.post(
            reverse('fighter', kwargs={'person_id': target_user.id}),
            {
                'action': 'add_authorization',
                'discipline': str(self.discipline_armored.id),
                'weapon_styles': [str(self.style_weapon_armored.id)],
            },
            follow=True,
        )

        existing.refresh_from_db()
        self.assertEqual(existing.status, self.status_active)
        self.assertGreater(existing.expiration, original_expiration)
        self.assertNotEqual(existing.status, self.status_kingdom)
        self.assertEqual(response.status_code, 200)

    def test_sign_off_enabled_expired_existing_non_marshal_update_is_needs_kingdom_approval(self):
        acting_user, acting_person = self.make_person('signoff_exp_actor', 'Signoff Exp Actor')
        self.grant_authorization(acting_person, self.style_sm_armored)

        target_user, target_person = self.make_person(
            'signoff_exp_target',
            'Signoff Exp Target',
            waiver_expiration=date.today() + relativedelta(years=1),
        )
        existing = self.grant_authorization(
            target_person,
            self.style_weapon_armored,
            status=self.status_active,
            marshal=acting_person,
            expiration=date.today() - timedelta(days=1),
        )

        self.login(acting_user)
        self._set_sign_off(True)
        response = self.client.post(
            reverse('fighter', kwargs={'person_id': target_user.id}),
            {
                'action': 'add_authorization',
                'discipline': str(self.discipline_armored.id),
                'weapon_styles': [str(self.style_weapon_armored.id)],
            },
            follow=True,
        )

        existing.refresh_from_db()
        self.assertEqual(existing.status, self.status_kingdom)
        self.assertEqual(response.status_code, 200)

    def test_sign_off_enabled_requires_kao_for_final_approval(self):
        proposer_user, proposer_person = self.make_person('signoff_final_prop', 'Signoff Final Prop')
        approver_user, approver_person = self.make_person('signoff_final_non_kao', 'Signoff Final NonKAO')
        kao_user, kao_person = self.make_person('signoff_final_kao', 'Signoff Final KAO')
        target_user, target_person = self.make_person(
            'signoff_final_target',
            'Signoff Final Target',
            waiver_expiration=date.today() + relativedelta(years=1),
        )

        self.grant_authorization(proposer_person, self.style_sm_armored)
        self.grant_authorization(approver_person, self.style_sm_armored)
        self.appoint(kao_person, self.branch_an_tir, self.discipline_auth_officer)
        self.grant_authorization(target_person, self.style_polearm_armored, status=self.status_active, marshal=proposer_person)

        self._set_sign_off(True)
        self.login(proposer_user)
        self.client.post(
            reverse('fighter', kwargs={'person_id': target_user.id}),
            {
                'action': 'add_authorization',
                'discipline': str(self.discipline_armored.id),
                'weapon_styles': [str(self.style_weapon_armored.id)],
            },
            follow=True,
        )

        pending = Authorization.objects.get(person=target_person, style=self.style_weapon_armored)
        self.assertEqual(pending.status, self.status_kingdom)

        self.login(approver_user)
        non_kao_response = self.client.post(
            reverse('fighter', kwargs={'person_id': target_user.id}),
            {
                'action': 'approve_authorization',
                'authorization_id': str(pending.id),
            },
            follow=True,
        )
        self.assertIn(
            'Only the Kingdom Authorization Officer can approve this authorization.',
            self.messages_for(non_kao_response),
        )

        pending.refresh_from_db()
        self.assertEqual(pending.status, self.status_kingdom)

        self.login(kao_user)
        kao_response = self.client.post(
            reverse('fighter', kwargs={'person_id': target_user.id}),
            {
                'action': 'approve_authorization',
                'authorization_id': str(pending.id),
            },
            follow=True,
        )

        pending.refresh_from_db()
        self.assertEqual(pending.status, self.status_active)
        self.assertEqual(kao_response.status_code, 200)

    def test_sign_off_enabled_concurrence_flow_sets_needs_kingdom_approval(self):
        proposer_user, proposer_person = self.make_person('signoff_concur_prop', 'Signoff Concur Prop')
        target_user, target_person = self.make_person(
            'signoff_concur_target',
            'Signoff Concur Target',
            waiver_expiration=date.today() + relativedelta(years=1),
        )
        concurring_user, concurring_person = self.make_person('signoff_concur_helper', 'Signoff Concur Helper')

        self.grant_authorization(proposer_person, self.style_sm_armored)
        self.grant_authorization(concurring_person, self.style_weapon_armored)

        pending_a = self.grant_authorization(
            target_person,
            self.style_weapon_armored,
            status=self.status_needs_concurrence,
            marshal=proposer_person,
        )
        pending_b = self.grant_authorization(
            target_person,
            self.style_polearm_armored,
            status=self.status_needs_concurrence,
            marshal=proposer_person,
        )

        self.login(concurring_user)
        self._set_sign_off(True)
        response = self.client.post(
            reverse('fighter', kwargs={'person_id': target_user.id}),
            {
                'action': 'concur_authorization',
                'authorization_id': str(pending_a.id),
            },
            follow=True,
        )

        pending_a.refresh_from_db()
        pending_b.refresh_from_db()
        self.assertEqual(pending_a.status, self.status_kingdom)
        self.assertEqual(pending_b.status, self.status_needs_concurrence)
        self.assertEqual(pending_a.concurring_fighter, concurring_person)
        self.assertIsNone(pending_b.concurring_fighter)
        self.assertEqual(response.status_code, 200)

    def test_pending_background_check_rejection_ignores_submit_as(self):
        kao_user, kao_person = self.make_person('bg_reject_kao', 'BG Reject KAO')
        self.appoint(kao_person, self.branch_an_tir, self.discipline_auth_officer)
        submit_as_user, submit_as_person = self.make_person('bg_reject_submit_as', 'BG Reject SubmitAs')
        proposer_user, proposer_person = self.make_person('bg_reject_prop', 'BG Reject Prop')
        target_user, target_person = self.make_person('bg_reject_target', 'BG Reject Target')
        pending_auth = self.grant_authorization(
            target_person,
            self.style_jm_armored,
            status=self.status_pending_background_check,
            marshal=proposer_person,
        )

        self.login(kao_user)
        response = self.client.post(
            reverse('fighter', kwargs={'person_id': target_user.id}),
            {
                'action': 'reject_authorization',
                'bad_authorization_id': str(pending_auth.id),
                'submit_as_user_id': str(submit_as_user.id),
                'action_note': 'Background check was not accepted.',
            },
            follow=True,
        )

        pending_auth.refresh_from_db()
        self.assertEqual(response.status_code, 200)
        self.assertEqual(pending_auth.status, self.status_rejected)
        self.assertEqual(pending_auth.updated_by, kao_user)

    def test_equestrian_pending_background_check_can_be_rejected_by_keao(self):
        discipline_equestrian, _ = Discipline.objects.get_or_create(name='Equestrian')
        discipline_keao, _ = Discipline.objects.get_or_create(name='Equestrian Authorization Officer')
        style_eq_junior, _ = WeaponStyle.objects.get_or_create(
            name='Junior Marshal',
            discipline=discipline_equestrian,
        )
        keao_user, keao_person = self.make_person('bg_reject_keao', 'BG Reject KEAO')
        self.appoint(keao_person, self.branch_an_tir, discipline_keao)
        submit_as_user, submit_as_person = self.make_person('bg_reject_keao_submit_as', 'BG Reject KEAO SubmitAs')
        proposer_user, proposer_person = self.make_person('bg_reject_keao_prop', 'BG Reject KEAO Prop')
        target_user, target_person = self.make_person('bg_reject_keao_target', 'BG Reject KEAO Target')
        pending_auth = self.grant_authorization(
            target_person,
            style_eq_junior,
            status=self.status_pending_background_check,
            marshal=proposer_person,
        )

        self.login(keao_user)
        response = self.client.post(
            reverse('fighter', kwargs={'person_id': target_user.id}),
            {
                'action': 'reject_authorization',
                'bad_authorization_id': str(pending_auth.id),
                'submit_as_user_id': str(submit_as_user.id),
                'action_note': 'Background check was not accepted.',
            },
            follow=True,
        )

        pending_auth.refresh_from_db()
        self.assertEqual(response.status_code, 200)
        self.assertEqual(pending_auth.status, self.status_rejected)
        self.assertEqual(pending_auth.updated_by, keao_user)


class AuthorizationFormDisciplineTests(AdditionalCoverageBase):
    def test_earl_marshal_form_is_limited_to_actual_senior_disciplines(self):
        earl_user, earl_person = self.make_person('form_earl_only', 'Form Earl Only')
        self.appoint(earl_person, self.branch_an_tir, self.discipline_earl_marshal)

        form = CreateAuthorizationForm(user=earl_user)
        discipline_names = list(form.fields['discipline'].queryset.values_list('name', flat=True))
        self.assertNotIn('Armored Combat', discipline_names)

    def test_earl_marshal_form_includes_disciplines_where_user_is_senior(self):
        earl_user, earl_person = self.make_person('form_earl_senior', 'Form Earl Senior')
        self.appoint(earl_person, self.branch_an_tir, self.discipline_earl_marshal)
        self.grant_authorization(earl_person, self.style_sm_armored)

        form = CreateAuthorizationForm(user=earl_user)
        discipline_names = list(form.fields['discipline'].queryset.values_list('name', flat=True))
        self.assertIn('Armored Combat', discipline_names)

class PendingNoteFlowTests(AdditionalCoverageBase):
    def test_marshal_proposal_two_step_flow_sets_and_clears_pending_session(self):
        acting_user, acting_person = self.make_person('note_propose_actor', 'Note Propose Actor')
        self.grant_authorization(acting_person, self.style_sm_armored)
        target_user, target_person = self.make_person('note_propose_target', 'Note Propose Target')

        self.login(acting_user)

        first = self.client.post(
            reverse('fighter', kwargs={'person_id': target_user.id}),
            {
                'action': 'add_authorization',
                'discipline': str(self.discipline_armored.id),
                'weapon_styles': [str(self.style_jm_armored.id), str(self.style_weapon_armored.id)],
            },
            follow=True,
        )

        pending_key = f'pending_authorization_{target_user.id}'
        self.assertEqual(self.client.session[pending_key]['style_ids'], [str(self.style_jm_armored.id)])
        self.assertFalse(Authorization.objects.filter(person=target_person, style=self.style_jm_armored).exists())
        combat_auth = Authorization.objects.get(person=target_person, style=self.style_weapon_armored)
        self.assertEqual(combat_auth.status, self.status_needs_concurrence)
        self.assertIn('Eligibility verified. Please add a note to finalize the marshal promotion.', self.messages_for(first))

        second = self.client.post(
            reverse('fighter', kwargs={'person_id': target_user.id}),
            {
                'action': 'add_authorization',
                'discipline': str(self.discipline_armored.id),
                'pending_authorization': '1',
                'action_note': 'Marshal proposal note',
            },
            follow=True,
        )

        created = Authorization.objects.get(person=target_person, style=self.style_jm_armored)
        self.assertEqual(created.status, self.status_pending)
        self.assertTrue(
            AuthorizationNote.objects.filter(
                authorization=created,
                action='marshal_proposed',
                created_by=acting_user,
            ).exists()
        )
        self.assertNotIn(pending_key, self.client.session)
        combat_auth.refresh_from_db()
        self.assertEqual(combat_auth.status, self.status_needs_concurrence)
        self.assertEqual(second.status_code, 200)

    def test_approve_two_step_flow_requires_note_and_clears_pending_session(self):
        proposer_user, proposer_person = self.make_person('note_approve_proposer', 'Note Approve Proposer')
        approver_user, approver_person = self.make_person('note_approve_approver', 'Note Approve Approver')
        target_user, target_person = self.make_person('note_approve_target', 'Note Approve Target')

        self.grant_authorization(proposer_person, self.style_sm_armored)
        self.grant_authorization(approver_person, self.style_sm_armored)

        pending_auth = self.grant_authorization(
            target_person,
            self.style_jm_armored,
            status=self.status_pending,
            marshal=proposer_person,
        )

        self.login(approver_user)

        first = self.client.post(
            reverse('fighter', kwargs={'person_id': target_user.id}),
            {
                'action': 'approve_authorization',
                'authorization_id': str(pending_auth.id),
            },
            follow=True,
        )

        self.assertIn('pending_authorization_action', self.client.session)
        self.assertIn('Eligibility verified. Please add a note to finalize the marshal promotion.', self.messages_for(first))

        second = self.client.post(
            reverse('fighter', kwargs={'person_id': target_user.id}),
            {
                'action': 'approve_authorization',
                'authorization_id': str(pending_auth.id),
                'action_note': 'Approval note',
            },
            follow=True,
        )

        pending_auth.refresh_from_db()
        self.assertEqual(pending_auth.status, self.status_active)
        self.assertTrue(
            AuthorizationNote.objects.filter(
                authorization=pending_auth,
                action='marshal_concurred',
                created_by=approver_user,
            ).exists()
        )
        self.assertNotIn('pending_authorization_action', self.client.session)
        self.assertEqual(second.status_code, 200)

    def test_approve_two_step_flow_persists_submit_as_between_requests(self):
        ao_user, ao_person = self.make_person('note_approve_ao', 'Note Approve AO')
        self.appoint(ao_person, self.branch_an_tir, self.discipline_auth_officer)

        submit_as_user, submit_as_person = self.make_person('note_approve_submit_as', 'Note Approve SubmitAs')
        proposer_user, proposer_person = self.make_person('note_approve_prop_submit_as', 'Note Approve Proposer SubmitAs')
        target_user, target_person = self.make_person('note_approve_target_submit_as', 'Note Approve Target SubmitAs')

        self.grant_authorization(submit_as_person, self.style_sm_armored)
        self.grant_authorization(proposer_person, self.style_sm_armored)

        pending_auth = self.grant_authorization(
            target_person,
            self.style_jm_armored,
            status=self.status_pending,
            marshal=proposer_person,
        )

        self.login(ao_user)

        first = self.client.post(
            reverse('fighter', kwargs={'person_id': target_user.id}),
            {
                'action': 'approve_authorization',
                'authorization_id': str(pending_auth.id),
                'submit_as_user_id': str(submit_as_user.id),
            },
            follow=True,
        )

        self.assertIn('pending_authorization_action', self.client.session)
        self.assertEqual(
            self.client.session['pending_authorization_action'].get('submit_as_user_id'),
            submit_as_user.id,
        )
        self.assertIn('Eligibility verified. Please add a note to finalize the marshal promotion.', self.messages_for(first))

        # Mirror modal round-trip: note submitted without resending submit_as_user_id.
        second = self.client.post(
            reverse('fighter', kwargs={'person_id': target_user.id}),
            {
                'action': 'approve_authorization',
                'authorization_id': str(pending_auth.id),
                'action_note': 'Approval note',
            },
            follow=True,
        )

        pending_auth.refresh_from_db()
        self.assertEqual(pending_auth.status, self.status_active)
        self.assertTrue(
            AuthorizationNote.objects.filter(
                authorization=pending_auth,
                action='marshal_concurred',
                created_by=submit_as_user,
            ).exists()
        )
        self.assertNotIn('pending_authorization_action', self.client.session)
        self.assertEqual(second.status_code, 200)

    def test_reject_two_step_flow_requires_note_and_clears_pending_session(self):
        proposer_user, proposer_person = self.make_person('note_reject_proposer', 'Note Reject Proposer')
        regional_user, regional_person = self.make_person('note_reject_regional', 'Note Reject Regional')
        target_user, target_person = self.make_person('note_reject_target', 'Note Reject Target', branch=self.branch_gd)

        self.grant_authorization(proposer_person, self.style_sm_armored)
        self.grant_authorization(regional_person, self.style_sm_armored)
        self.appoint(regional_person, self.region_summits, self.discipline_armored)

        pending_auth = self.grant_authorization(
            target_person,
            self.style_jm_armored,
            status=self.status_pending,
            marshal=proposer_person,
        )

        self.login(regional_user)

        first = self.client.post(
            reverse('fighter', kwargs={'person_id': target_user.id}),
            {
                'action': 'reject_authorization',
                'bad_authorization_id': str(pending_auth.id),
            },
            follow=True,
        )

        self.assertIn('pending_authorization_action', self.client.session)
        self.assertIn('Eligibility verified. Please add a note to finalize the rejection.', self.messages_for(first))

        second = self.client.post(
            reverse('fighter', kwargs={'person_id': target_user.id}),
            {
                'action': 'reject_authorization',
                'bad_authorization_id': str(pending_auth.id),
                'action_note': 'Reject note',
            },
            follow=True,
        )

        pending_auth.refresh_from_db()
        self.assertEqual(pending_auth.status, self.status_rejected)
        self.assertTrue(
            AuthorizationNote.objects.filter(
                authorization=pending_auth,
                action='marshal_rejected',
                created_by=regional_user,
            ).exists()
        )
        self.assertNotIn('pending_authorization_action', self.client.session)
        self.assertEqual(second.status_code, 200)

    def test_reject_authorization_blocks_out_of_region_regional_marshal(self):
        proposer_user, proposer_person = self.make_person('note_reject_proposer_oob', 'Note Reject Proposer OOB')
        regional_user, regional_person = self.make_person('note_reject_other_region', 'Note Reject Other Region')
        target_user, target_person = self.make_person(
            'note_reject_target_oob',
            'Note Reject Target OOB',
            branch=self.branch_gd,
        )

        self.grant_authorization(proposer_person, self.style_sm_armored)
        self.appoint(regional_person, self.region_tir_righ, self.discipline_armored)

        pending_auth = self.grant_authorization(
            target_person,
            self.style_jm_armored,
            status=self.status_pending,
            marshal=proposer_person,
        )

        self.login(regional_user)
        response = self.client.post(
            reverse('fighter', kwargs={'person_id': target_user.id}),
            {
                'action': 'reject_authorization',
                'bad_authorization_id': str(pending_auth.id),
                'action_note': 'Reject note',
            },
            follow=True,
        )

        pending_auth.refresh_from_db()
        self.assertEqual(pending_auth.status, self.status_pending)
        self.assertIn(
            'You must be a regional marshal in the same region as the fighter to reject this authorization.',
            self.messages_for(response),
        )
        self.assertFalse(
            AuthorizationNote.objects.filter(
                authorization=pending_auth,
                action='marshal_rejected',
                created_by=regional_user,
            ).exists()
        )

    def test_issue_sanction_two_step_flow_requires_note_and_clears_pending_session(self):
        ao_user, ao_person = self.make_person('note_sanction_ao', 'Note Sanction AO')
        self.appoint(ao_person, self.branch_an_tir, self.discipline_auth_officer)
        target_user, target_person = self.make_person('note_sanction_target', 'Note Sanction Target')

        self.login(ao_user)

        first = self.client.post(
            reverse('issue_sanctions', kwargs={'person_id': target_user.id}),
            {
                'sanction_type': 'style',
                'style_id': str(self.style_weapon_armored.id),
                'sanction_end_date': (date.today() + relativedelta(days=45)).isoformat(),
            },
            follow=True,
        )

        pending_key = f'pending_sanction_issue_{target_user.id}'
        self.assertIn(pending_key, self.client.session)
        self.assertIn('Eligibility verified. Please add a note to finalize the sanction.', self.messages_for(first))

        second = self.client.post(
            reverse('issue_sanctions', kwargs={'person_id': target_user.id}),
            {
                'pending_sanction_issue': '1',
                'action_note': 'Issue sanction note',
            },
            follow=True,
        )

        sanction = Sanction.objects.get(person=target_person, style=self.style_weapon_armored, lifted_at__isnull=True)
        self.assertEqual(sanction.end_date, date.today() + relativedelta(days=45))
        self.assertIn((date.today() + relativedelta(days=45)).isoformat(), sanction.issue_note)
        self.assertNotIn(pending_key, self.client.session)
        self.assertEqual(second.status_code, 200)


class RejectValidationTests(AdditionalCoverageBase):
    def test_validate_reject_authorization_false_for_non_regional_user(self):
        requester_user, requester_person = self.make_person('reject_validate_plain', 'Reject Validate Plain')
        proposer_user, proposer_person = self.make_person('reject_validate_proposer', 'Reject Validate Proposer')
        target_user, target_person = self.make_person('reject_validate_target', 'Reject Validate Target')
        self.grant_authorization(proposer_person, self.style_sm_armored)
        pending_auth = self.grant_authorization(
            target_person,
            self.style_jm_armored,
            status=self.status_pending,
            marshal=proposer_person,
        )

        ok, msg = validate_reject_authorization(requester_user, pending_auth)

        self.assertFalse(ok)
        self.assertEqual(msg, 'You must be a regional marshal in the same region as the fighter to reject this authorization.')

    def test_validate_reject_authorization_true_for_regional_marshal(self):
        regional_user, regional_person = self.make_person('reject_validate_regional', 'Reject Validate Regional')
        proposer_user, proposer_person = self.make_person('reject_validate_prop2', 'Reject Validate Prop2')
        target_user, target_person = self.make_person('reject_validate_tgt2', 'Reject Validate Tgt2')

        self.grant_authorization(regional_person, self.style_sm_armored)
        self.appoint(regional_person, self.region_summits, self.discipline_armored)
        self.grant_authorization(proposer_person, self.style_sm_armored)
        pending_auth = self.grant_authorization(
            target_person,
            self.style_jm_armored,
            status=self.status_pending,
            marshal=proposer_person,
        )

        ok, msg = validate_reject_authorization(regional_user, pending_auth)

        self.assertTrue(ok)
        self.assertEqual(msg, 'OK')

    def test_validate_reject_authorization_false_for_wrong_region(self):
        regional_user, regional_person = self.make_person('reject_validate_other_region', 'Reject Validate Other Region')
        proposer_user, proposer_person = self.make_person('reject_validate_prop3', 'Reject Validate Prop3')
        target_user, target_person = self.make_person(
            'reject_validate_tgt3',
            'Reject Validate Tgt3',
            branch=self.branch_gd,
        )

        self.appoint(regional_person, self.region_tir_righ, self.discipline_armored)
        self.grant_authorization(proposer_person, self.style_sm_armored)
        pending_auth = self.grant_authorization(
            target_person,
            self.style_jm_armored,
            status=self.status_pending,
            marshal=proposer_person,
        )

        ok, msg = validate_reject_authorization(regional_user, pending_auth)

        self.assertFalse(ok)
        self.assertEqual(msg, 'You must be a regional marshal in the same region as the fighter to reject this authorization.')

class ConcurrenceFlowTests(AdditionalCoverageBase):
    def setUp(self):
        super().setUp()
        self.proposer_user, self.proposer_person = self.make_person('concur_proposer', 'Concur Proposer')
        self.target_user, self.target_person = self.make_person(
            'concur_target',
            'Concur Target',
            waiver_expiration=date.today() + relativedelta(years=1),
        )
        self.concurring_user, self.concurring_person = self.make_person('concur_helper', 'Concur Helper')
        self.unqualified_user, self.unqualified_person = self.make_person('concur_unqualified', 'Concur Unqualified')

        # Proposer can propose by virtue of senior marshal.
        self.grant_authorization(self.proposer_person, self.style_sm_armored)
        # Concurring user must be authorized in discipline.
        self.grant_authorization(self.concurring_person, self.style_weapon_armored)

        self.pending_a = self.grant_authorization(
            self.target_person,
            self.style_weapon_armored,
            status=self.status_needs_concurrence,
            marshal=self.proposer_person,
        )
        self.pending_b = self.grant_authorization(
            self.target_person,
            self.style_polearm_armored,
            status=self.status_needs_concurrence,
            marshal=self.proposer_person,
        )

    def test_concurrence_records_fighter_and_approves_selected_authorization_only(self):
        self.login(self.concurring_user)

        response = self.client.post(
            reverse('fighter', kwargs={'person_id': self.target_user.id}),
            {
                'action': 'concur_authorization',
                'authorization_id': str(self.pending_a.id),
            },
            follow=True,
        )

        self.pending_a.refresh_from_db()
        self.pending_b.refresh_from_db()

        self.assertEqual(self.pending_a.status, self.status_active)
        self.assertEqual(self.pending_b.status, self.status_needs_concurrence)
        self.assertEqual(self.pending_a.concurring_fighter, self.concurring_person)
        self.assertIsNone(self.pending_b.concurring_fighter)
        self.assertEqual(response.status_code, 200)

    def test_fighter_page_renders_separate_actions_for_pending_authorizations(self):
        self.login(self.concurring_user)

        response = self.client.get(reverse('fighter', kwargs={'person_id': self.target_user.id}))

        self.assertContains(response, 'Awaiting Fighter Concurrence')
        self.assertContains(response, f'name="authorization_id" value="{self.pending_a.id}"')
        self.assertContains(response, f'name="authorization_id" value="{self.pending_b.id}"')

    def test_fighter_cannot_concur_for_self(self):
        self.login(self.target_user)

        response = self.client.post(
            reverse('fighter', kwargs={'person_id': self.target_user.id}),
            {
                'action': 'concur_authorization',
                'authorization_id': str(self.pending_a.id),
            },
            follow=True,
        )

        self.assertIn('You do not have permission to concur with this authorization.', self.messages_for(response))

    def test_proposing_marshal_cannot_concur(self):
        self.login(self.proposer_user)

        response = self.client.post(
            reverse('fighter', kwargs={'person_id': self.target_user.id}),
            {
                'action': 'concur_authorization',
                'authorization_id': str(self.pending_a.id),
            },
            follow=True,
        )

        self.assertIn('You do not have permission to concur with this authorization.', self.messages_for(response))

    def test_user_without_authorization_in_discipline_cannot_concur(self):
        self.login(self.unqualified_user)

        response = self.client.post(
            reverse('fighter', kwargs={'person_id': self.target_user.id}),
            {
                'action': 'concur_authorization',
                'authorization_id': str(self.pending_a.id),
            },
            follow=True,
        )

        self.assertIn('You do not have permission to concur with this authorization.', self.messages_for(response))

    def test_authorization_officer_can_concur_as_selected_authorized_user(self):
        ao_user, ao_person = self.make_person('concur_submit_as_ao', 'Concur SubmitAs AO')
        self.appoint(ao_person, self.branch_an_tir, self.discipline_auth_officer)

        self.login(ao_user)
        response = self.client.post(
            reverse('fighter', kwargs={'person_id': self.target_user.id}),
            {
                'action': 'concur_authorization',
                'authorization_id': str(self.pending_a.id),
                'submit_as_user_id': str(self.concurring_user.id),
            },
            follow=True,
        )

        self.pending_a.refresh_from_db()
        self.pending_b.refresh_from_db()
        self.assertEqual(self.pending_a.status, self.status_active)
        self.assertEqual(self.pending_b.status, self.status_needs_concurrence)
        self.assertEqual(self.pending_a.concurring_fighter, self.concurring_person)
        self.assertIsNone(self.pending_b.concurring_fighter)
        self.assertEqual(response.status_code, 200)

    def test_authorization_officer_submit_as_unqualified_user_is_rejected(self):
        ao_user, ao_person = self.make_person('concur_submit_as_bad_ao', 'Concur SubmitAs Bad AO')
        self.appoint(ao_person, self.branch_an_tir, self.discipline_auth_officer)

        self.login(ao_user)
        response = self.client.post(
            reverse('fighter', kwargs={'person_id': self.target_user.id}),
            {
                'action': 'concur_authorization',
                'authorization_id': str(self.pending_a.id),
                'submit_as_user_id': str(self.unqualified_user.id),
            },
            follow=True,
        )

        self.pending_a.refresh_from_db()
        self.pending_b.refresh_from_db()
        self.assertEqual(self.pending_a.status, self.status_needs_concurrence)
        self.assertEqual(self.pending_b.status, self.status_needs_concurrence)
        self.assertIn('You do not have permission to concur with this authorization.', self.messages_for(response))

    def test_authorization_officer_can_see_concur_approve_button(self):
        ao_user, ao_person = self.make_person('concur_button_ao', 'Concur Button AO')
        self.appoint(ao_person, self.branch_an_tir, self.discipline_auth_officer)

        self.login(ao_user)
        response = self.client.get(reverse('fighter', kwargs={'person_id': self.target_user.id}))

        self.assertContains(response, 'value="concur_authorization"')
        self.assertContains(response, 'data-kao-submit-as="1"')

    def test_concurring_fighter_visible_only_to_authorization_officer(self):
        self.pending_a.status = self.status_active
        self.pending_a.concurring_fighter = self.concurring_person
        self.pending_a.save()

        ao_user, ao_person = self.make_person('concur_visibility_ao', 'Concur Visibility AO')
        self.appoint(ao_person, self.branch_an_tir, self.discipline_auth_officer)

        self.login(ao_user)
        ao_response = self.client.get(reverse('fighter', kwargs={'person_id': self.target_user.id}))
        self.assertContains(ao_response, 'Concurring Fighter:')
        self.assertContains(ao_response, self.concurring_person.sca_name)

        self.login(self.unqualified_user)
        non_ao_response = self.client.get(reverse('fighter', kwargs={'person_id': self.target_user.id}))
        self.assertNotContains(non_ao_response, 'Concurring Fighter:')


@override_settings(AUTHZ_TEST_FEATURES=False)
class ModelValidationAndConstraintTests(AdditionalCoverageBase):
    def test_authorization_audit_entry_created_on_authorization_create(self):
        user, person = self.make_person('audit_create_user', 'Audit Create User')
        auth = Authorization.objects.create(
            person=person,
            style=self.style_weapon_armored,
            status=self.status_active,
            marshal=person,
            expiration=date.today() + relativedelta(years=1),
            created_by=user,
            updated_by=user,
        )

        entry = AuthorizationAuditEntry.objects.get(authorization=auth)
        self.assertEqual(entry.event_type, 'created')
        self.assertEqual(entry.person, person)
        self.assertEqual(entry.style, self.style_weapon_armored)
        self.assertEqual(entry.changed_by, user)
        self.assertEqual(entry.after_status, self.status_active)
        self.assertEqual(entry.after_marshal, person)
        self.assertIn('status_id', entry.changed_fields)

    def test_authorization_audit_entry_records_before_and_after_on_update(self):
        user, person = self.make_person('audit_update_user', 'Audit Update User')
        auth = self.grant_authorization(person, self.style_weapon_armored)
        AuthorizationAuditEntry.objects.filter(authorization=auth).delete()

        auth.status = self.status_rejected
        auth.updated_by = user
        auth.save()

        entry = AuthorizationAuditEntry.objects.get(authorization=auth)
        self.assertEqual(entry.event_type, 'rejected')
        self.assertEqual(entry.changed_by, user)
        self.assertEqual(entry.before_status, self.status_active)
        self.assertEqual(entry.after_status, self.status_rejected)
        self.assertIn('status_id', entry.changed_fields)
        self.assertIn('updated_by_id', entry.changed_fields)

    def test_authorization_audit_ignores_noop_save(self):
        _, person = self.make_person('audit_noop_user', 'Audit Noop User')
        auth = self.grant_authorization(person, self.style_weapon_armored)
        AuthorizationAuditEntry.objects.filter(authorization=auth).delete()

        auth.save()

        self.assertFalse(AuthorizationAuditEntry.objects.filter(authorization=auth).exists())

    def test_authorization_audit_entry_is_immutable(self):
        _, person = self.make_person('audit_immutable_user', 'Audit Immutable User')
        auth = self.grant_authorization(person, self.style_weapon_armored)
        entry = AuthorizationAuditEntry.objects.get(authorization=auth)

        entry.summary = 'Changed summary'
        with self.assertRaises(ValidationError):
            entry.save()

        with self.assertRaises(ValidationError):
            entry.delete()

    def test_person_save_treats_missing_birthday_as_adult(self):
        user = User.objects.create_user(
            username='person_minor_no_bday',
            password='StrongPass!123',
            email='person_minor_no_bday@example.com',
            first_name='Minor',
            last_name='NoBday',
            membership=self._next_membership(),
            membership_expiration=date.today() + relativedelta(years=1),
            state_province='Oregon',
            country='United States',
            address='123 Main St',
            city='Portland',
            postal_code='97201',
            phone_number='(503) 555-1212',
            birthday=None,
        )

        person = Person.objects.create(user=user, sca_name='Minor No Birthday', branch=self.branch_gd)
        self.assertFalse(person.is_current_minor)

    def test_person_save_clears_parent_and_old_birthday_when_adult_20_or_older(self):
        parent_user, parent_person = self.make_person('person_parent', 'Person Parent')
        child_user, child_person = self.make_person(
            'person_child',
            'Person Child',
            is_minor=True,
            birthday=date.today() - relativedelta(years=20),
            parent=parent_person,
        )

        child_person.save()
        child_person.refresh_from_db()
        child_user.refresh_from_db()

        self.assertIsNone(child_person.parent)
        self.assertIsNone(child_user.birthday)

    def test_user_save_normalizes_partial_membership_fields_to_none(self):
        user = User.objects.create_user(
            username='user_partial_membership',
            password='StrongPass!123',
            email='user_partial_membership@example.com',
            first_name='Partial',
            last_name='Membership',
            membership='123456',
            membership_expiration=None,
            state_province='Oregon',
            country='United States',
            address='123 Main St',
            city='Portland',
            postal_code='97201',
            phone_number='(503) 555-1212',
        )
        user.refresh_from_db()

        self.assertIsNone(user.membership)
        self.assertIsNone(user.membership_expiration)

    def test_user_save_sets_waiver_to_at_least_membership_expiration_when_roster_waiver_is_yes(self):
        exp = date.today() + relativedelta(years=1)
        MembershipRosterEntry.objects.create(
            membership_number='123999',
            first_name='Waiver',
            last_name='FromMembership',
            membership_expiration=exp,
            has_society_waiver=True,
        )
        user = User.objects.create_user(
            username='user_waiver_from_membership',
            password='StrongPass!123',
            email='user_waiver_from_membership@example.com',
            first_name='Waiver',
            last_name='FromMembership',
            membership='123999',
            membership_expiration=exp,
            waiver_expiration=None,
            state_province='Oregon',
            country='United States',
            address='123 Main St',
            city='Portland',
            postal_code='97201',
            phone_number='(503) 555-1212',
        )
        user.refresh_from_db()
        self.assertEqual(user.waiver_expiration, exp)

    def test_user_save_does_not_set_waiver_from_membership_when_roster_waiver_not_yes(self):
        exp = date.today() + relativedelta(years=1)
        MembershipRosterEntry.objects.create(
            membership_number='123998',
            first_name='Waiver',
            last_name='NoMembershipWaiver',
            membership_expiration=exp,
            has_society_waiver=False,
        )
        user = User.objects.create_user(
            username='user_no_waiver_from_membership',
            password='StrongPass!123',
            email='user_no_waiver_from_membership@example.com',
            first_name='Waiver',
            last_name='NoMembershipWaiver',
            membership='123998',
            membership_expiration=exp,
            waiver_expiration=None,
            state_province='Oregon',
            country='United States',
            address='123 Main St',
            city='Portland',
            postal_code='97201',
            phone_number='(503) 555-1212',
        )
        user.refresh_from_db()
        self.assertIsNone(user.waiver_expiration)

    @override_settings(AUTHZ_TEST_FEATURES=True)
    def test_user_save_sets_waiver_from_membership_in_test_mode_without_roster_row(self):
        exp = date.today() + relativedelta(years=1)
        user = User.objects.create_user(
            username='user_test_mode_waiver_from_membership',
            password='StrongPass!123',
            email='user_test_mode_waiver_from_membership@example.com',
            first_name='TestMode',
            last_name='MembershipWaiver',
            membership='424242',
            membership_expiration=exp,
            waiver_expiration=None,
            state_province='Oregon',
            country='United States',
            address='123 Main St',
            city='Portland',
            postal_code='97201',
            phone_number='(503) 555-1212',
        )
        user.refresh_from_db()
        self.assertEqual(user.waiver_expiration, exp)

    def test_authorization_note_is_immutable(self):
        user, person = self.make_person('note_immutable_user', 'Note Immutable User')
        auth = self.grant_authorization(person, self.style_weapon_armored)
        note = AuthorizationNote.objects.create(
            authorization=auth,
            created_by=user,
            action='marshal_proposed',
            note='Original note',
        )

        note.note = 'Changed note'
        with self.assertRaises(ValidationError):
            note.save()

        with self.assertRaises(ValidationError):
            note.delete()

    def test_authorization_unique_constraint_prevents_duplicate_person_style(self):
        user, person = self.make_person('unique_auth_user', 'Unique Auth User')
        self.grant_authorization(person, self.style_weapon_armored)

        with self.assertRaises(IntegrityError):
            self.grant_authorization(person, self.style_weapon_armored)


class SearchFilteringAndPaginationTests(AdditionalCoverageBase):
    def test_table_view_paginates_by_authorization_rows(self):
        _, alpha = self.make_person('search_page_alpha', 'Alpha Search')
        _, bravo = self.make_person('search_page_bravo', 'Bravo Search')
        _, charlie = self.make_person('search_page_charlie', 'Charlie Search')

        self.grant_authorization(alpha, self.style_weapon_armored, status=self.status_active)
        self.grant_authorization(bravo, self.style_weapon_armored, status=self.status_active)
        self.grant_authorization(charlie, self.style_weapon_armored, status=self.status_active)

        response = self.client.get(reverse('search'), {'items_per_page': '1', 'page': '2'})

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.context['view_mode'], 'table')
        page_obj = response.context['page_obj']
        self.assertEqual(page_obj.paginator.count, 3)
        self.assertEqual(len(page_obj.object_list), 1)
        self.assertEqual(page_obj.object_list[0].person.sca_name, 'Bravo Search')

    def test_card_view_paginates_by_person_not_authorization(self):
        _, alpha = self.make_person('search_card_alpha', 'Alpha Card')
        _, zulu = self.make_person('search_card_zulu', 'Zulu Card')

        self.grant_authorization(alpha, self.style_weapon_armored, status=self.status_active)
        self.grant_authorization(alpha, self.style_polearm_armored, status=self.status_active)
        self.grant_authorization(zulu, self.style_weapon_armored, status=self.status_active)

        response = self.client.get(
            reverse('search'),
            {'view': 'card', 'items_per_page': '1', 'page': '2'},
        )

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.context['view_mode'], 'card')
        page_obj = response.context['page_obj']
        self.assertEqual(page_obj.paginator.count, 2)
        self.assertEqual(len(page_obj.object_list), 1)
        person = page_obj.object_list[0]
        self.assertEqual(person.sca_name, 'Zulu Card')
        self.assertTrue(hasattr(person, 'filtered_authorizations'))
        self.assertEqual(len(person.filtered_authorizations), 1)

    def test_email_filter_is_case_insensitive(self):
        _, target = self.make_person(
            'search_email_target',
            'Search Email Target',
            email='Mixed.Case@TestMail.org',
        )
        _, other = self.make_person(
            'search_email_other',
            'Search Email Other',
            email='other@testmail.org',
        )
        target_auth = self.grant_authorization(target, self.style_weapon_armored, status=self.status_active)
        self.grant_authorization(other, self.style_weapon_armored, status=self.status_active)

        response = self.client.get(reverse('search'), {'email': 'mixed.case@testmail.org'})

        self.assertEqual(response.status_code, 200)
        page_ids = [auth.id for auth in response.context['page_obj'].object_list]
        self.assertEqual(page_ids, [target_auth.id])

    def test_person_specific_empty_search_shows_fighter_record_fallback(self):
        _, target = self.make_person('search_empty_person', 'Search Empty Person')

        response = self.client.get(reverse('search'), {'sca_name': target.sca_name})

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.context['page_obj'].paginator.count, 1)
        self.assertEqual(response.context['page_obj'].paginator.num_pages, 1)
        fallback_results = response.context['person_fallback_results']
        self.assertEqual(len(fallback_results), 1)
        self.assertEqual(fallback_results[0]['person'], target)
        self.assertEqual(fallback_results[0]['match_status'], 'No authorizations on file.')
        self.assertContains(response, 'Fighter Records Matching This Search')
        self.assertContains(response, 'No authorizations on file.')
        self.assertContains(response, 'Download CSV')
        self.assertNotContains(response, '<td colspan="8">No authorizations found matching your criteria.</td>', html=True)

    def test_authorization_specific_filters_do_not_return_fighter_only_results(self):
        _, target = self.make_person('search_filtered_person', 'Search Filtered Person')
        authorization_filters = [
            {'discipline': self.discipline_rapier.name},
            {'style': self.style_weapon_armored.name},
            {'marshal': 'Some Marshal'},
            {'is_current': '1'},
            {'start_date': date.today().isoformat()},
            {'end_date': (date.today() + timedelta(days=30)).isoformat()},
        ]

        for authorization_filter in authorization_filters:
            with self.subTest(authorization_filter=authorization_filter):
                response = self.client.get(
                    reverse('search'),
                    {'sca_name': target.sca_name, **authorization_filter},
                )

                self.assertEqual(response.status_code, 200)
                self.assertEqual(response.context['page_obj'].paginator.count, 0)
                self.assertEqual(response.context['person_fallback_results'], [])
                self.assertNotContains(response, 'Fighter Records Matching This Search')
                self.assertNotContains(response, 'No authorizations match the selected filters.')

    def test_card_view_person_fallback_uses_card_layout(self):
        _, target = self.make_person('search_empty_card_person', 'Search Empty Card Person')

        response = self.client.get(reverse('search'), {'view': 'card', 'sca_name': target.sca_name})

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.context['page_obj'].paginator.count, 1)
        self.assertContains(response, 'class="card mb-3"')
        self.assertContains(response, 'No authorizations on file.')
        self.assertContains(response, 'View Fighter Page')
        self.assertNotContains(response, 'Fighter Records Matching This Search')
        self.assertNotContains(response, '<table class="table table-striped table-hover">', html=True)

    def test_branch_search_shows_fighter_only_results(self):
        _, target = self.make_person('search_branch_only_person', 'Search Branch Only Person')

        response = self.client.get(reverse('search'), {'branch': self.branch_gd.name})

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.context['page_obj'].paginator.count, 1)
        fallback_results = response.context['person_fallback_results']
        self.assertEqual(len(fallback_results), 1)
        self.assertEqual(fallback_results[0]['person'], target)
        self.assertEqual(fallback_results[0]['match_status'], 'No authorizations on file.')
        self.assertContains(response, 'Fighter Records Matching This Search')

    def test_authorization_and_fighter_only_results_use_separate_pages(self):
        for index in range(35):
            _, person = self.make_person(f'search_mixed_auth_{index:02}', f'Authorized {index:02}')
            self.grant_authorization(person, self.style_weapon_armored, status=self.status_active)
        fighter_only_people = []
        for index in range(4):
            _, person = self.make_person(f'search_mixed_empty_{index:02}', f'No Auth {index:02}')
            fighter_only_people.append(person)

        page_one = self.client.get(
            reverse('search'),
            {'branch': self.branch_gd.name, 'items_per_page': '25', 'page': '1'},
        )
        page_two = self.client.get(
            reverse('search'),
            {'branch': self.branch_gd.name, 'items_per_page': '25', 'page': '2'},
        )
        page_three = self.client.get(
            reverse('search'),
            {'branch': self.branch_gd.name, 'items_per_page': '25', 'page': '3'},
        )

        self.assertEqual(page_one.context['page_obj'].paginator.count, 39)
        self.assertEqual(page_one.context['page_obj'].paginator.num_pages, 3)
        self.assertEqual(len(page_one.context['page_obj'].object_list), 25)
        self.assertEqual(page_one.context['person_fallback_results'], [])

        self.assertEqual(len(page_two.context['page_obj'].object_list), 10)
        self.assertEqual(page_two.context['person_fallback_results'], [])

        self.assertEqual(page_three.context['page_obj'].object_list, [])
        self.assertEqual(
            [result['person'] for result in page_three.context['person_fallback_results']],
            fighter_only_people,
        )
        self.assertContains(page_three, 'Page 3 of 3')
        self.assertContains(page_three, 'Previous')
        self.assertContains(page_three, 'Download CSV')

    def test_person_search_distinguishes_nonmatching_authorizations_without_auth_filter(self):
        _, target = self.make_person('search_inactive_person', 'Search Inactive Person')
        inactive_status, _ = AuthorizationStatus.objects.get_or_create(name='Inactive')
        self.grant_authorization(target, self.style_weapon_armored, status=inactive_status)

        response = self.client.get(reverse('search'), {'sca_name': target.sca_name})

        fallback_results = response.context['person_fallback_results']
        self.assertEqual(len(fallback_results), 1)
        self.assertEqual(fallback_results[0]['person'], target)
        self.assertEqual(
            fallback_results[0]['match_status'],
            'No authorizations match the selected filters.',
        )

    def test_minor_filter_limits_results(self):
        _, minor = self.make_person(
            'search_minor_yes',
            'Search Minor Yes',
            is_minor=False,
            birthday=date.today() - relativedelta(years=13),
        )
        _, adult = self.make_person('search_minor_no', 'Search Minor No')
        minor_auth = self.grant_authorization(minor, self.style_weapon_armored, status=self.status_active)
        self.grant_authorization(adult, self.style_weapon_armored, status=self.status_active)

        response = self.client.get(reverse('search'), {'is_minor': 'True'})

        self.assertEqual(response.status_code, 200)
        page_ids = [auth.id for auth in response.context['page_obj'].object_list]
        self.assertEqual(page_ids, [minor_auth.id])


class CleanupMinorTransitionDataCommandTests(AdditionalCoverageBase):
    def _stale_adult_child(self):
        _, parent = self.make_person('cleanup_parent', 'Cleanup Parent')
        user, child = self.make_person(
            'cleanup_child',
            'Cleanup Child',
            is_minor=True,
            birthday=date.today() - relativedelta(years=15),
            parent=parent,
        )
        User.objects.filter(pk=user.pk).update(birthday=date.today() - relativedelta(years=20))
        Person.objects.filter(pk=child.pk).update(parent=parent)
        user.refresh_from_db()
        child.refresh_from_db()
        return user, child, parent

    def test_dry_run_reports_without_changing_records(self):
        user, child, parent = self._stale_adult_child()
        output = StringIO()

        call_command('cleanup_minor_transition_data', '--dry-run', stdout=output)

        user.refresh_from_db()
        child.refresh_from_db()
        self.assertIsNotNone(user.birthday)
        self.assertEqual(child.parent_id, parent.user_id)
        self.assertIn('Minor transition cleanup dry run', output.getvalue())
        self.assertIn(f'user_id={child.user_id}', output.getvalue())
        self.assertIn('No changes were applied', output.getvalue())

    def test_apply_clears_stale_adult_data(self):
        user, child, _ = self._stale_adult_child()

        call_command('cleanup_minor_transition_data', stdout=StringIO())

        user.refresh_from_db()
        child.refresh_from_db()
        self.assertIsNone(user.birthday)
        self.assertIsNone(child.parent_id)

    def test_apply_clears_stale_adult_parent_names(self):
        user, child, _ = self._stale_adult_child()
        Person.objects.filter(pk=child.pk).update(
            parent=None,
            parent_sca_name='Parent SCA',
            parent_first_name='Parent',
            parent_last_name='Name',
        )

        call_command('cleanup_minor_transition_data', stdout=StringIO())

        user.refresh_from_db()
        child.refresh_from_db()
        self.assertIsNone(user.birthday)
        self.assertEqual(child.parent_sca_name, '')
        self.assertEqual(child.parent_first_name, '')
        self.assertEqual(child.parent_last_name, '')

    def test_dry_run_can_email_report(self):
        _, child, _ = self._stale_adult_child()

        call_command(
            'cleanup_minor_transition_data',
            '--dry-run',
            '--email-to',
            'officer@example.com',
            stdout=StringIO(),
        )

        self.assertEqual(len(mail.outbox), 1)
        self.assertEqual(mail.outbox[0].to, ['officer@example.com'])
        self.assertIn('Minor transition cleanup dry run', mail.outbox[0].body)
        self.assertIn(f'user_id={child.user_id}', mail.outbox[0].body)


@override_settings(AUTHZ_TEST_FEATURES=True)
class UserSelfAppointmentEdgeTests(AdditionalCoverageBase):
    def setUp(self):
        super().setUp()
        self.owner_user, self.owner_person = self.make_person('self_owner_user', 'Self Owner')
        self.other_user, self.other_person = self.make_person('self_other_user', 'Self Other')
        self.ao_user, self.ao_person = self.make_person('self_ao_user', 'Self AO')
        self.appoint(self.ao_person, self.branch_an_tir, self.discipline_auth_officer)

    def test_owner_only_rule_applies_even_to_authorization_officer(self):
        self.login(self.ao_user)

        response = self.client.post(
            reverse('user_account', kwargs={'user_id': self.owner_user.id}),
            {
                'action': 'self_set_regional',
                'branch_id': str(self.region_summits.id),
                'discipline_id': str(self.discipline_armored.id),
            },
            follow=True,
        )

        self.assertIn('You can only change your own marshal appointment.', self.messages_for(response))
        self.assertFalse(
            BranchMarshal.objects.filter(
                person=self.owner_person,
                branch=self.region_summits,
                discipline=self.discipline_armored,
                end_date__gte=date.today(),
            ).exists()
        )

    def test_self_set_regional_rejects_other_branch_type(self):
        self.login(self.owner_user)

        response = self.client.post(
            reverse('user_account', kwargs={'user_id': self.owner_user.id}),
            {
                'action': 'self_set_regional',
                'branch_id': str(self.branch_other.id),
                'discipline_id': str(self.discipline_armored.id),
            },
            follow=True,
        )

        self.assertIn(
            'Selected branch type is not eligible for marshal appointments.',
            self.messages_for(response),
        )
        self.assertFalse(
            BranchMarshal.objects.filter(
                person=self.owner_person,
                branch=self.branch_other,
                discipline=self.discipline_armored,
                end_date__gte=date.today(),
            ).exists()
        )

    def test_self_set_regional_refreshes_existing_same_office(self):
        self.grant_authorization(self.owner_person, self.style_jm_armored, status=self.status_active)
        existing = BranchMarshal.objects.create(
            person=self.owner_person,
            branch=self.branch_gd,
            discipline=self.discipline_armored,
            start_date=date.today() - timedelta(days=200),
            end_date=date.today() + timedelta(days=5),
        )

        self.login(self.owner_user)
        response = self.client.post(
            reverse('user_account', kwargs={'user_id': self.owner_user.id}),
            {
                'action': 'self_set_regional',
                'branch_id': str(self.branch_gd.id),
                'discipline_id': str(self.discipline_armored.id),
            },
            follow=True,
        )

        existing.refresh_from_db()
        self.assertEqual(existing.end_date, date.today() + relativedelta(years=1))
        self.assertTrue(any('has been refreshed.' in m for m in self.messages_for(response)))
        self.assertEqual(
            BranchMarshal.objects.filter(
                person=self.owner_person,
                branch=self.branch_gd,
                discipline=self.discipline_armored,
                end_date__gte=date.today(),
            ).count(),
            1,
        )

    def test_self_set_regional_blocks_when_other_active_office_exists(self):
        self.grant_authorization(self.owner_person, self.style_jm_armored, status=self.status_active)
        BranchMarshal.objects.create(
            person=self.owner_person,
            branch=self.branch_lg,
            discipline=self.discipline_armored,
            start_date=date.today() - timedelta(days=10),
            end_date=date.today() + relativedelta(months=6),
        )

        self.login(self.owner_user)
        response = self.client.post(
            reverse('user_account', kwargs={'user_id': self.owner_user.id}),
            {
                'action': 'self_set_regional',
                'branch_id': str(self.branch_gd.id),
                'discipline_id': str(self.discipline_armored.id),
            },
            follow=True,
        )

        self.assertIn(
            'You already hold an active officer position. Please end it before setting a new one.',
            self.messages_for(response),
        )
        self.assertFalse(
            BranchMarshal.objects.filter(
                person=self.owner_person,
                branch=self.branch_gd,
                discipline=self.discipline_armored,
                end_date__gte=date.today(),
            ).exists()
        )

    def test_authorization_officer_discipline_must_use_an_tir_branch(self):
        self.login(self.owner_user)

        response = self.client.post(
            reverse('user_account', kwargs={'user_id': self.owner_user.id}),
            {
                'action': 'self_set_regional',
                'branch_id': str(self.region_summits.id),
                'discipline_id': str(self.discipline_auth_officer.id),
            },
            follow=True,
        )

        self.assertIn(
            'Authorization Officers must be appointed at the Kingdom level (An Tir).',
            self.messages_for(response),
        )
        self.assertFalse(
            BranchMarshal.objects.filter(
                person=self.owner_person,
                discipline=self.discipline_auth_officer,
                end_date__gte=date.today(),
            ).exists()
        )

    def test_seneschal_discipline_can_self_set_at_kingdom_without_marshal_authorization(self):
        self.login(self.owner_user)

        response = self.client.post(
            reverse('user_account', kwargs={'user_id': self.owner_user.id}),
            {
                'action': 'self_set_regional',
                'branch_id': str(self.branch_an_tir.id),
                'discipline_id': str(self.discipline_seneschal.id),
            },
            follow=True,
        )

        self.assertNotIn(
            'You must hold an active Senior Marshal in Seneschal.',
            self.messages_for(response),
        )
        self.assertTrue(
            BranchMarshal.objects.filter(
                person=self.owner_person,
                branch=self.branch_an_tir,
                discipline=self.discipline_seneschal,
                end_date__gte=date.today(),
            ).exists()
        )

    def test_seneschal_discipline_rejects_region_branch_type(self):
        self.login(self.owner_user)

        response = self.client.post(
            reverse('user_account', kwargs={'user_id': self.owner_user.id}),
            {
                'action': 'self_set_regional',
                'branch_id': str(self.region_summits.id),
                'discipline_id': str(self.discipline_seneschal.id),
            },
            follow=True,
        )

        self.assertIn(
            'Seneschal offices may only be appointed for kingdom, principality, or local branches.',
            self.messages_for(response),
        )
        self.assertFalse(
            BranchMarshal.objects.filter(
                person=self.owner_person,
                discipline=self.discipline_seneschal,
                end_date__gte=date.today(),
            ).exists()
        )


class CreatePersonFormEdgeTests(AdditionalCoverageBase):
    def form_payload(self, **overrides):
        payload = {
            'honeypot': '',
            'email': 'form.edge@example.com',
            'username': 'form_edge_user',
            'first_name': 'Form',
            'last_name': 'Edge',
            'membership': '',
            'membership_expiration': '',
            'address': '123 Main St',
            'address2': '',
            'city': 'Portland',
            'state_province': 'Oregon',
            'postal_code': '97201',
            'country': 'United States',
            'phone_number': '5035551212',
            'birthday': '',
            'sca_name': 'Form Edge',
            'title': '',
            'new_title': '',
            'new_title_rank': '',
            'branch': str(self.branch_gd.id),
            'is_minor': '',
            'parent_id': '',
            'background_check_expiration': '',
        }
        payload.update(overrides)
        return payload

    def test_new_title_without_rank_is_rejected(self):
        form = CreatePersonForm(data=self.form_payload(new_title='Custom Herald'))

        self.assertFalse(form.is_valid())
        self.assertIn('Creating a new title requires choosing a rank.', form.errors['__all__'])
        self.assertFalse(Title.objects.filter(name='Custom Herald').exists())

    def test_new_title_with_rank_creates_title(self):
        form = CreatePersonForm(
            data=self.form_payload(
                username='form_edge_user_with_title',
                email='form.edge.title@example.com',
                new_title='Custom Herald',
                new_title_rank='Grant of Arms',
            )
        )

        self.assertTrue(form.is_valid(), msg=form.errors.as_text())
        created_title = form.cleaned_data['title']
        self.assertEqual(created_title.name, 'Custom Herald')
        self.assertEqual(created_title.rank, 'Grant of Arms')
        self.assertTrue(Title.objects.filter(name='Custom Herald', rank='Grant of Arms').exists())

    def test_990_zip_code_is_within_an_tir(self):
        form = CreatePersonForm(
            data=self.form_payload(
                state_province='Washington',
                postal_code='99004',
            )
        )

        self.assertTrue(form.is_valid(), msg=form.errors.as_text())
        self.assertEqual(form.cleaned_data['postal_code'], '99004')

    def test_canadian_postal_code_spacing_and_case_are_normalized(self):
        form = CreatePersonForm(
            data=self.form_payload(
                state_province='British Columbia',
                postal_code='v8v  1a1',
                country='Canada',
            )
        )

        self.assertTrue(form.is_valid(), msg=form.errors.as_text())
        self.assertEqual(form.cleaned_data['postal_code'], 'V8V 1A1')

    def test_postal_code_must_match_state_or_province(self):
        form = CreatePersonForm(
            data=self.form_payload(
                state_province='British Columbia',
                postal_code='97201',
                country='Canada',
            )
        )

        self.assertFalse(form.is_valid())
        self.assertIn(
            'Postal code does not match the selected state/province.',
            form.errors['postal_code'],
        )

    def test_blank_postal_code_is_rejected(self):
        form = CreatePersonForm(data=self.form_payload(postal_code=''))

        self.assertFalse(form.is_valid())
        self.assertIn('Postal code is required.', form.errors['postal_code'])

    def test_blank_membership_normalizes_to_none(self):
        form = CreatePersonForm(
            data=self.form_payload(
                username='form_edge_blank_member',
                email='form.edge.blank@example.com',
                membership='   ',
            )
        )

        self.assertTrue(form.is_valid(), msg=form.errors.as_text())
        self.assertIsNone(form.cleaned_data['membership'])

    def test_membership_rejects_non_digits(self):
        form = CreatePersonForm(
            data=self.form_payload(
                username='form_edge_bad_member',
                email='form.edge.bad@example.com',
                membership='12AB34',
            )
        )

        self.assertFalse(form.is_valid())
        self.assertIn('Enter 1-20 digits.', form.errors['membership'])

    def test_membership_rejects_more_than_twenty_digits(self):
        form = CreatePersonForm(
            data=self.form_payload(
                username='form_edge_long_member',
                email='form.edge.long@example.com',
                membership='123456789012345678901',
            )
        )

        self.assertFalse(form.is_valid())
        self.assertIn('Ensure this value has at most 20 characters (it has 21).', form.errors['membership'])

    def test_duplicate_first_last_email_is_rejected(self):
        User.objects.create_user(
            username='form_edge_existing_identity',
            password='StrongPass!123',
            email='form.edge.dup@example.com',
            first_name='Form',
            last_name='Edge',
        )
        form = CreatePersonForm(
            data=self.form_payload(
                username='form_edge_dup_identity',
                email='form.edge.dup@example.com',
                first_name='Form',
                last_name='Edge',
            )
        )

        self.assertFalse(form.is_valid())
        self.assertTrue(
            any(
                'An account with this first name, last name, and email already exists.' in msg
                for msg in form.errors['__all__']
            )
        )

    def test_duplicate_first_last_email_is_case_insensitive(self):
        User.objects.create_user(
            username='form_edge_existing_identity_case',
            password='StrongPass!123',
            email='Case.Form.Edge@Example.com',
            first_name='Case',
            last_name='Match',
        )
        form = CreatePersonForm(
            data=self.form_payload(
                username='form_edge_dup_identity_case',
                email='case.form.edge@example.com',
                first_name='case',
                last_name='match',
            )
        )

        self.assertFalse(form.is_valid())
        self.assertTrue(
            any(
                'An account with this first name, last name, and email already exists.' in msg
                for msg in form.errors['__all__']
            )
        )


class UserModelConstraintTests(AdditionalCoverageBase):
    def test_unique_constraint_rejects_duplicate_first_last_email(self):
        User.objects.create_user(
            username='user_constraint_a',
            password='StrongPass!123',
            email='unique.constraint@example.com',
            first_name='Unique',
            last_name='Constraint',
        )

        with self.assertRaises(IntegrityError):
            User.objects.create_user(
                username='user_constraint_b',
                password='StrongPass!123',
                email='unique.constraint@example.com',
                first_name='Unique',
                last_name='Constraint',
            )


class ReportingModelsTests(TestCase):
    def test_reporting_period_derives_start_and_end_dates_from_quarter(self):
        period = ReportingPeriod.objects.create(
            year=2025,
            quarter=1,
            authorization_officer_name="Countess Example",
        )

        self.assertEqual(period.start_date, date(2025, 1, 1))
        self.assertEqual(period.end_date, date(2025, 3, 31))

    def test_reporting_period_rejects_invalid_quarter(self):
        period = ReportingPeriod(
            year=2025,
            quarter=5,
            authorization_officer_name="Countess Example",
        )

        with self.assertRaises(ValidationError):
            period.full_clean()

    def test_reporting_period_is_unique_for_year_and_quarter(self):
        ReportingPeriod.objects.create(
            year=2025,
            quarter=1,
            authorization_officer_name="Countess Example",
        )

        with self.assertRaises(IntegrityError):
            ReportingPeriod.objects.create(
                year=2025,
                quarter=1,
                authorization_officer_name="Duke Example",
            )

    def test_report_value_unique_constraint_prevents_duplicate_dimension_rows(self):
        period = ReportingPeriod.objects.create(
            year=2025,
            quarter=1,
            authorization_officer_name="Countess Example",
        )
        ReportValue.objects.create(
            reporting_period=period,
            report_family=ReportValue.ReportFamily.QUARTERLY_MARSHAL,
            region_name='',
            subject_name='Armored Combat',
            metric_name='Total Participants',
            value=651,
            display_order=1,
        )

        with self.assertRaises(IntegrityError):
            ReportValue.objects.create(
                reporting_period=period,
                report_family=ReportValue.ReportFamily.QUARTERLY_MARSHAL,
                region_name='',
                subject_name='Armored Combat',
                metric_name='Total Participants',
                value=652,
                display_order=2,
            )


class GenerateQuarterlyReportCommandTests(TestCase):
    def snapshot(self, value=17):
        return {
            ReportValue.ReportFamily.QUARTERLY_MARSHAL: [
                {
                    'region_name': '',
                    'subject_name': 'Armored Combat',
                    'metric_name': 'Total Participants',
                    'value': value,
                    'display_order': 1,
                }
            ],
            ReportValue.ReportFamily.REGIONAL_BREAKDOWN: [],
            ReportValue.ReportFamily.EQUESTRIAN: [],
        }

    def test_manual_generation_creates_period_and_values(self):
        output = StringIO()

        with patch(
            'authorizations.management.commands.generate_quarterly_report.build_current_report_snapshot',
            return_value=self.snapshot(),
        ) as build_snapshot:
            call_command(
                'generate_quarterly_report',
                '--year',
                '2026',
                '--quarter',
                '2',
                '--authorization-officer-name',
                'Officer Example',
                stdout=output,
            )

        period = ReportingPeriod.objects.get(year=2026, quarter=2)
        self.assertEqual(period.authorization_officer_name, 'Officer Example')
        self.assertEqual(period.report_values.count(), 1)
        self.assertEqual(period.report_values.get().value, 17)
        build_snapshot.assert_called_once_with(as_of=date(2026, 6, 30))
        self.assertIn('Generated stored report for Q2 2026', output.getvalue())

    def test_existing_report_fails_without_force(self):
        period = ReportingPeriod.objects.create(
            year=2026,
            quarter=2,
            authorization_officer_name='Original Officer',
        )
        ReportValue.objects.create(
            reporting_period=period,
            report_family=ReportValue.ReportFamily.QUARTERLY_MARSHAL,
            region_name='',
            subject_name='Armored Combat',
            metric_name='Total Participants',
            value=17,
            display_order=1,
        )

        with patch(
            'authorizations.management.commands.generate_quarterly_report.build_current_report_snapshot',
            return_value=self.snapshot(21),
        ) as build_snapshot:
            with self.assertRaisesMessage(CommandError, 'already has a stored report'):
                call_command('generate_quarterly_report', '--year', '2026', '--quarter', '2')

        build_snapshot.assert_not_called()
        period.refresh_from_db()
        self.assertEqual(period.authorization_officer_name, 'Original Officer')
        self.assertEqual(period.report_values.get().value, 17)

    def test_force_replaces_existing_report_for_that_period(self):
        period = ReportingPeriod.objects.create(
            year=2026,
            quarter=2,
            authorization_officer_name='Original Officer',
        )
        ReportValue.objects.create(
            reporting_period=period,
            report_family=ReportValue.ReportFamily.QUARTERLY_MARSHAL,
            region_name='',
            subject_name='Armored Combat',
            metric_name='Total Participants',
            value=17,
            display_order=1,
        )

        with patch(
            'authorizations.management.commands.generate_quarterly_report.build_current_report_snapshot',
            return_value=self.snapshot(21),
        ):
            call_command(
                'generate_quarterly_report',
                '--year',
                '2026',
                '--quarter',
                '2',
                '--authorization-officer-name',
                'Replacement Officer',
                '--force',
                stdout=StringIO(),
            )

        self.assertEqual(ReportingPeriod.objects.filter(year=2026, quarter=2).count(), 1)
        period.refresh_from_db()
        self.assertEqual(period.authorization_officer_name, 'Replacement Officer')
        self.assertEqual(list(period.report_values.values_list('value', flat=True)), [21])

    def test_scheduled_run_noops_when_today_is_not_quarter_end(self):
        class NonQuarterEndDate(date):
            @classmethod
            def today(cls):
                return cls(2026, 5, 28)

        output = StringIO()
        with patch('authorizations.management.commands.generate_quarterly_report.date', NonQuarterEndDate):
            with patch(
                'authorizations.management.commands.generate_quarterly_report.build_current_report_snapshot',
                return_value=self.snapshot(),
            ) as build_snapshot:
                call_command('generate_quarterly_report', stdout=output)

        build_snapshot.assert_not_called()
        self.assertFalse(ReportingPeriod.objects.exists())
        self.assertIn('is not the last day of a quarter', output.getvalue())


class CurrentReportSnapshotTests(TestCase):
    def test_minor_counts_use_snapshot_date(self):
        status_active, _ = AuthorizationStatus.objects.get_or_create(name='Active')
        branch_an_tir = Branch.objects.create(name='An Tir', type='Kingdom')
        for region_name in REGION_ORDER:
            Branch.objects.create(name=region_name, type='Region', region=branch_an_tir)
        local_branch = Branch.objects.create(
            name='Central Local',
            type='Barony',
            region=Branch.objects.get(name='Central'),
        )

        discipline_map = {
            discipline_name: Discipline.objects.create(name=discipline_name)
            for discipline_name, _ in QUARTERLY_DISCIPLINE_MAP
        }
        equestrian = discipline_map['Equestrian']
        for style_name in EQUESTRIAN_TYPE_ORDER:
            WeaponStyle.objects.create(name=style_name, discipline=equestrian)
        armored_style = WeaponStyle.objects.create(
            name='Weapon & Shield',
            discipline=discipline_map['Armored Combat'],
        )

        user = User.objects.create_user(
            username='historic_minor_report',
            password='StrongPass!123',
            email='historic_minor_report@example.com',
            first_name='Historic',
            last_name='Minor',
            birthday=date(2007, 7, 1),
            country='United States',
            state_province='Oregon',
        )
        person = Person.objects.create(user=user, sca_name='Historic Minor', branch=local_branch)
        Authorization.objects.create(
            person=person,
            style=armored_style,
            status=status_active,
            expiration=date(2030, 6, 30),
            marshal=person,
        )

        snapshot = build_current_report_snapshot(as_of=date(2025, 6, 30))

        minor_row = next(
            row for row in snapshot[ReportValue.ReportFamily.QUARTERLY_MARSHAL]
            if row['subject_name'] == 'Armored Combat' and row['metric_name'] == 'Minors Fighting'
        )
        self.assertEqual(minor_row['value'], 1)


class ReleaseReadinessTests(TestCase):
    def production_ready_settings(self, **overrides):
        production_settings = {
            'RELEASE_ENV': 'production',
            'DEBUG': False,
            'SECRET_KEY': 'production-secret-for-test',
            'ALLOWED_HOSTS': ['authorizations.thebusinessduck.com'],
            'CSRF_TRUSTED_ORIGINS': ['https://authorizations.thebusinessduck.com'],
            'SITE_URL': 'https://authorizations.thebusinessduck.com',
            'EMAIL_DELIVERY_MODE': 'gmail',
            'EMAIL_BACKEND': 'authorizations.email_backends.GmailAPIBackend',
            'DEFAULT_FROM_EMAIL': 'Antir Database <antir.authorization.database@gmail.com>',
            'SERVER_EMAIL': 'Antir Database <antir.authorization.database@gmail.com>',
            'GMAIL_TOKEN_FILE': 'etc/gmail-prod-token.json',
            'EMAIL_HOST': 'smtp.example.com',
            'EMAIL_HOST_USER': 'mailer@example.com',
            'EMAIL_HOST_PASSWORD': 'password',
            'ADMINS': [('Production Alerts', 'alerts@example.com')],
            'DATABASES': {
                'default': {
                    'ENGINE': 'django.db.backends.mysql',
                    'NAME': 'production_db',
                    'USER': 'production_user',
                    'PASSWORD': 'production_password',
                    'HOST': 'production-db.example.internal',
                    'PORT': '3306',
                }
            },
            'CACHES': {
                'default': {
                    'BACKEND': 'django.core.cache.backends.db.DatabaseCache',
                    'LOCATION': 'django_cache',
                }
            },
            'USE_X_FORWARDED_HOST': True,
            'SECURE_SSL_REDIRECT': True,
            'SECURE_HSTS_SECONDS': 31536000,
            'CSRF_COOKIE_SECURE': True,
            'SESSION_COOKIE_SECURE': True,
            'SECURE_CONTENT_TYPE_NOSNIFF': True,
            'MEDIA_ROOT': Path('/srv/an_tir/media'),
            'MIDDLEWARE': [
                'django.middleware.security.SecurityMiddleware',
                'whitenoise.middleware.WhiteNoiseMiddleware',
                'django.contrib.sessions.middleware.SessionMiddleware',
                'django.middleware.common.CommonMiddleware',
                'django.middleware.csrf.CsrfViewMiddleware',
                'django.contrib.auth.middleware.AuthenticationMiddleware',
                'django.contrib.messages.middleware.MessageMiddleware',
                'authorizations.middleware.MaintenanceLockMiddleware',
                'django.middleware.clickjacking.XFrameOptionsMiddleware',
            ],
        }
        production_settings.update(overrides)
        return production_settings

    def test_unreleased_scaffold_without_entries_is_empty(self):
        changelog = """
## [Unreleased]
### Added

### Changed
<!-- Add upcoming changes here. -->
### Fixed

## [1.1.1] - 2026-05-28
### Fixed
- Released item.
"""

        self.assertFalse(unreleased_has_displayable_entries(changelog))

    def test_unreleased_bullet_counts_as_displayable_entry(self):
        changelog = """
## [Unreleased]
### Fixed
- Upcoming fix.

## [1.1.1] - 2026-05-28
### Fixed
- Released item.
"""

        self.assertTrue(unreleased_has_displayable_entries(changelog))

    @override_settings(RELEASE_ENV='')
    def test_release_check_skips_non_production_environment(self):
        output = StringIO()

        call_command('check_release_ready', stdout=output)

        self.assertIn('Production release gates skipped.', output.getvalue())

    def test_release_check_allows_empty_unreleased_scaffold(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            changelog_path = Path(temp_dir) / 'CHANGELOG.md'
            changelog_path.write_text(
                """
## [Unreleased]
### Added
### Changed
### Fixed

## [1.1.1] - 2026-05-28
### Fixed
- Released item.
""",
                encoding='utf-8',
            )
            output = StringIO()
            with override_settings(BASE_DIR=Path(temp_dir), **self.production_ready_settings()):
                call_command('check_release_ready', stdout=output)

        self.assertIn('Release readiness check passed.', output.getvalue())

    def test_release_check_blocks_when_test_features_are_enabled(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            changelog_path = Path(temp_dir) / 'CHANGELOG.md'
            changelog_path.write_text(
                """
## [Unreleased]
### Added
### Changed
### Fixed

## [1.1.1] - 2026-05-28
### Fixed
- Released item.
""",
                encoding='utf-8',
            )
            output = StringIO()
            with override_settings(
                BASE_DIR=Path(temp_dir),
                **self.production_ready_settings(AUTHZ_TEST_FEATURES=True),
            ):
                with self.assertRaisesMessage(CommandError, 'AUTHZ_TEST_FEATURES must be disabled'):
                    call_command('check_release_ready', stdout=output)

    def test_release_check_blocks_unreleased_entries_in_production(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            changelog_path = Path(temp_dir) / 'CHANGELOG.md'
            changelog_path.write_text(
                """
## [Unreleased]
### Fixed
- Upcoming fix.

## [1.1.1] - 2026-05-28
### Fixed
- Released item.
""",
                encoding='utf-8',
            )
            with override_settings(BASE_DIR=Path(temp_dir), **self.production_ready_settings()):
                with self.assertRaisesMessage(CommandError, 'CHANGELOG.md has unreleased entries.'):
                    call_command('check_release_ready')

    def test_release_check_blocks_debug_in_production(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            (Path(temp_dir) / 'CHANGELOG.md').write_text('## [Unreleased]\n', encoding='utf-8')
            with override_settings(BASE_DIR=Path(temp_dir), **self.production_ready_settings(DEBUG=True)):
                with self.assertRaisesMessage(CommandError, 'DJANGO_DEBUG must be False'):
                    call_command('check_release_ready')

    def test_release_check_blocks_missing_csrf_origins_in_production(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            (Path(temp_dir) / 'CHANGELOG.md').write_text('## [Unreleased]\n', encoding='utf-8')
            with override_settings(
                BASE_DIR=Path(temp_dir),
                **self.production_ready_settings(CSRF_TRUSTED_ORIGINS=[]),
            ):
                with self.assertRaisesMessage(CommandError, 'CSRF_TRUSTED_ORIGINS must include'):
                    call_command('check_release_ready')

    def test_release_check_blocks_file_email_in_production(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            (Path(temp_dir) / 'CHANGELOG.md').write_text('## [Unreleased]\n', encoding='utf-8')
            with override_settings(
                BASE_DIR=Path(temp_dir),
                **self.production_ready_settings(
                    EMAIL_DELIVERY_MODE='file',
                    EMAIL_BACKEND='django.core.mail.backends.filebased.EmailBackend',
                ),
            ):
                with self.assertRaisesMessage(CommandError, 'EMAIL_DELIVERY_MODE must not be file'):
                    call_command('check_release_ready')

    def test_release_check_blocks_missing_gmail_token_when_using_gmail_mode(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            (Path(temp_dir) / 'CHANGELOG.md').write_text('## [Unreleased]\n', encoding='utf-8')
            with override_settings(
                BASE_DIR=Path(temp_dir),
                **self.production_ready_settings(GMAIL_TOKEN_FILE=''),
            ):
                with self.assertRaisesMessage(CommandError, 'GMAIL_TOKEN_FILE must be set'):
                    call_command('check_release_ready')

    def test_release_check_warns_for_unused_missing_gmail_token_when_using_smtp_mode(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            (Path(temp_dir) / 'CHANGELOG.md').write_text('## [Unreleased]\n', encoding='utf-8')
            output = StringIO()
            with override_settings(
                BASE_DIR=Path(temp_dir),
                **self.production_ready_settings(
                    EMAIL_DELIVERY_MODE='smtp',
                    EMAIL_BACKEND='django.core.mail.backends.smtp.EmailBackend',
                    GMAIL_TOKEN_FILE='',
                    EMAIL_HOST='smtp.example.com',
                    EMAIL_HOST_USER='mailer@example.com',
                    EMAIL_HOST_PASSWORD='password',
                ),
            ):
                with patch.dict(os.environ, {'GMAIL_TOKEN_FILE': ''}):
                    call_command('check_release_ready', stdout=output)

        self.assertIn('Warning: GMAIL_TOKEN_FILE is not set', output.getvalue())
        self.assertIn('Release readiness check passed.', output.getvalue())

    def test_release_check_blocks_missing_smtp_credentials_when_using_smtp_mode(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            (Path(temp_dir) / 'CHANGELOG.md').write_text('## [Unreleased]\n', encoding='utf-8')
            with override_settings(
                BASE_DIR=Path(temp_dir),
                **self.production_ready_settings(
                    EMAIL_DELIVERY_MODE='smtp',
                    EMAIL_BACKEND='django.core.mail.backends.smtp.EmailBackend',
                    EMAIL_HOST='',
                    EMAIL_HOST_USER='',
                    EMAIL_HOST_PASSWORD='',
                ),
            ):
                with self.assertRaisesMessage(CommandError, 'EMAIL_HOST must be set when EMAIL_DELIVERY_MODE=smtp'):
                    call_command('check_release_ready')

    def test_release_check_warns_for_unused_missing_smtp_credentials_when_using_gmail_mode(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            (Path(temp_dir) / 'CHANGELOG.md').write_text('## [Unreleased]\n', encoding='utf-8')
            output = StringIO()
            with override_settings(
                BASE_DIR=Path(temp_dir),
                **self.production_ready_settings(
                    EMAIL_HOST='',
                    EMAIL_HOST_USER='',
                    EMAIL_HOST_PASSWORD='',
                ),
            ):
                with patch.dict(
                    os.environ,
                    {'EMAIL_HOST': '', 'EMAIL_HOST_USER': '', 'EMAIL_HOST_PASSWORD': ''},
                ):
                    call_command('check_release_ready', stdout=output)

        self.assertIn('Warning: EMAIL_HOST, EMAIL_HOST_USER, EMAIL_HOST_PASSWORD not set', output.getvalue())
        self.assertIn('Release readiness check passed.', output.getvalue())

    @patch.dict(
        os.environ,
        {
            'EMAIL_HOST': 'smtp.gmail.com',
            'EMAIL_HOST_USER': 'antir.authorization.database@gmail.com',
            'EMAIL_HOST_PASSWORD': 'app-password',
        },
    )
    def test_release_check_does_not_warn_for_unused_smtp_credentials_when_env_has_values(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            (Path(temp_dir) / 'CHANGELOG.md').write_text('## [Unreleased]\n', encoding='utf-8')
            output = StringIO()
            with override_settings(
                BASE_DIR=Path(temp_dir),
                **self.production_ready_settings(
                    EMAIL_HOST='',
                    EMAIL_HOST_USER='',
                    EMAIL_HOST_PASSWORD='',
                ),
            ):
                call_command('check_release_ready', stdout=output)

        self.assertNotIn('EMAIL_HOST_USER, EMAIL_HOST_PASSWORD not set', output.getvalue())
        self.assertIn('Release readiness check passed.', output.getvalue())

    def test_release_check_blocks_sqlite_database_in_production(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            (Path(temp_dir) / 'CHANGELOG.md').write_text('## [Unreleased]\n', encoding='utf-8')
            with override_settings(
                BASE_DIR=Path(temp_dir),
                **self.production_ready_settings(
                    DATABASES={'default': {'ENGINE': 'django.db.backends.sqlite3', 'NAME': 'db.sqlite3'}},
                ),
            ):
                with self.assertRaisesMessage(CommandError, 'DB_ENGINE must not be SQLite'):
                    call_command('check_release_ready')

    def test_release_check_blocks_local_memory_cache_in_production(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            (Path(temp_dir) / 'CHANGELOG.md').write_text('## [Unreleased]\n', encoding='utf-8')
            with override_settings(
                BASE_DIR=Path(temp_dir),
                **self.production_ready_settings(
                    CACHES={'default': {'BACKEND': 'django.core.cache.backends.locmem.LocMemCache'}},
                ),
            ):
                with self.assertRaisesMessage(CommandError, 'DJANGO_CACHE_BACKEND must not use local-memory'):
                    call_command('check_release_ready')

    def test_release_check_blocks_insecure_site_url_in_production(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            (Path(temp_dir) / 'CHANGELOG.md').write_text('## [Unreleased]\n', encoding='utf-8')
            with override_settings(
                BASE_DIR=Path(temp_dir),
                **self.production_ready_settings(SITE_URL='http://authorizations.thebusinessduck.com'),
            ):
                with self.assertRaisesMessage(CommandError, 'SITE_URL must be a production HTTPS URL'):
                    call_command('check_release_ready')

    def test_release_check_blocks_missing_whitenoise_in_production(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            (Path(temp_dir) / 'CHANGELOG.md').write_text('## [Unreleased]\n', encoding='utf-8')
            with override_settings(
                BASE_DIR=Path(temp_dir),
                **self.production_ready_settings(MIDDLEWARE=['django.middleware.security.SecurityMiddleware']),
            ):
                with self.assertRaisesMessage(CommandError, 'USE_WHITENOISE must be True'):
                    call_command('check_release_ready')
