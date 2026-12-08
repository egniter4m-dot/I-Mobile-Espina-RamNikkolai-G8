import json
import re
from datetime import date, timedelta
from decimal import Decimal
from pathlib import Path
from unittest import mock

from django.conf import settings
from django.db import IntegrityError, connection, transaction
from django.template.loader import render_to_string
from django.test import Client, TestCase, override_settings
from django.test.utils import CaptureQueriesContext
from django.urls import reverse
from django.utils import timezone

from accounts.models import HealthPlan, User

from .models import ActivitySession, GpsRoutePoint, SessionStatus, estimate_calories
from .utils import haversine_km, route_distance_km


def make_user(username, role="MEMBER", weight="70.00"):
    user = User.objects.create_user(
        username=username, email=f"{username}@example.com", password="pw12345!!", role=role, full_name=f"User {username}",
        date_of_birth=date(2000, 1, 1), gender="Male", height_cm=Decimal("170"), current_weight=Decimal(weight), fitness_goal="Weight Loss",
    )
    HealthPlan.regenerate_for(user)
    return user


def completed(user, minutes=30, km="3.00", kind="Walking", days_ago=1, notes=""):
    start = timezone.now() - timedelta(days=days_ago, minutes=minutes)
    s = ActivitySession(user=user, activity_type=kind, start_time=start, status=SessionStatus.COMPLETED, notes=notes)
    s.apply_results(distance_km=Decimal(km), duration_seconds=minutes * 60, end_time=start + timedelta(minutes=minutes))
    s.save()
    return s


def in_progress(user, started_minutes_ago=5, kind="Walking"):
    return ActivitySession.objects.create(user=user, activity_type=kind, start_time=timezone.now() - timedelta(minutes=started_minutes_ago))


# Tests create many users; PBKDF2 (the production hasher) is deliberately slow, so tests use a fast one.
FAST_HASHER = override_settings(PASSWORD_HASHERS=["django.contrib.auth.hashers.MD5PasswordHasher"])


@FAST_HASHER
class BaseCase(TestCase):
    def setUp(self):
        self.member = make_user("member1")
        self.other = make_user("member2")
        self.admin = make_user("admin1", role="ADMIN")
        self.client.force_login(self.member)


# ------------------------------------------------------------------ pure helpers / model rules
class HelperTests(TestCase):
    def test_haversine_known_distance(self):
        # 1 degree of latitude is ~111.2 km
        self.assertAlmostEqual(haversine_km(0, 0, 1, 0), 111.19, delta=0.1)

    def test_route_distance_sums_segments(self):
        self.assertEqual(route_distance_km([(0, 0), (0, 0)]), Decimal("0.00"))
        self.assertGreater(route_distance_km([(10.0, 123.0), (10.01, 123.0), (10.02, 123.0)]), Decimal("2.0"))

    def test_calorie_formula(self):
        # Jogging MET 7 x 70 kg x 0.5 h = 245 kcal
        self.assertEqual(estimate_calories("Jogging", Decimal("70"), 1800), Decimal("245.00"))


class ModelRuleTests(BaseCase):
    def test_db_blocks_second_in_progress_session(self):
        in_progress(self.member)
        with self.assertRaises(IntegrityError), transaction.atomic():
            in_progress(self.member)

    def test_different_users_can_each_have_one(self):
        in_progress(self.member)
        in_progress(self.other)  # no error

    def test_db_rejects_bad_activity_type(self):
        with self.assertRaises(IntegrityError), transaction.atomic():
            ActivitySession.objects.create(user=self.member, activity_type="Flying", status="Completed")

    def test_db_rejects_out_of_range_gps(self):
        s = in_progress(self.member)
        with self.assertRaises(IntegrityError), transaction.atomic():
            GpsRoutePoint.objects.create(session=s, latitude=Decimal("91"), longitude=Decimal("0"))

    def test_deleting_session_cascades_to_route_points(self):
        s = in_progress(self.member)
        GpsRoutePoint.objects.create(session=s, latitude=10, longitude=123)
        s.delete()
        self.assertEqual(GpsRoutePoint.objects.count(), 0)


# ------------------------------------------------------------------ access control (Account Feature integration)
class AccessTests(BaseCase):
    def test_anonymous_redirected_to_login(self):
        self.client.logout()
        for name in ("activity_list", "activity_start", "activity_manual", "admin_activity_list"):
            r = self.client.get(reverse(name))
            self.assertRedirects(r, f"{reverse('login')}?next={reverse(name)}", msg_prefix=name)

    def test_anonymous_cannot_open_detail_or_post_point(self):
        s = in_progress(self.member)
        self.client.logout()
        self.assertEqual(self.client.get(reverse("activity_detail", args=[s.pk])).status_code, 302)
        self.assertEqual(self.client.post(reverse("activity_point", args=[s.pk]), "{}", content_type="application/json").status_code, 302)

    def test_member_cannot_open_admin_page(self):
        r = self.client.get(reverse("admin_activity_list"))
        self.assertRedirects(r, reverse("member_dashboard"))

    def test_admin_cannot_use_member_pages(self):
        self.client.force_login(self.admin)
        self.assertRedirects(self.client.get(reverse("activity_start")), reverse("admin_dashboard"))
        self.assertRedirects(self.client.get(reverse("activity_list")), reverse("admin_dashboard"))

    def test_member_gets_404_on_another_members_session(self):
        theirs = completed(self.other)
        for name in ("activity_detail", "activity_edit", "activity_delete"):
            self.assertEqual(self.client.get(reverse(name, args=[theirs.pk])).status_code, 404, name)
        for name in ("activity_finish", "activity_cancel", "activity_point"):
            self.assertEqual(self.client.post(reverse(name, args=[theirs.pk])).status_code, 404, name)
        self.assertEqual(self.client.post(reverse("activity_delete", args=[theirs.pk])).status_code, 404)
        self.assertTrue(ActivitySession.objects.filter(pk=theirs.pk).exists())

    def test_list_only_shows_own_sessions(self):
        mine, theirs = completed(self.member, notes="MINE-ONLY"), completed(self.other, notes="THEIRS-ONLY")
        body = self.client.get(reverse("activity_list")).content.decode()
        self.assertIn(reverse("activity_detail", args=[mine.pk]), body)
        self.assertNotIn(reverse("activity_detail", args=[theirs.pk]), body)

    def test_state_changing_views_reject_get(self):
        s = in_progress(self.member)
        for name in ("activity_finish", "activity_cancel", "activity_point"):
            self.assertEqual(self.client.get(reverse(name, args=[s.pk])).status_code, 405, name)


# ------------------------------------------------------------------ CREATE: live tracker
class StartFinishTests(BaseCase):
    def test_start_creates_in_progress_session_for_logged_in_user(self):
        r = self.client.post(reverse("activity_start"), {"activity_type": "Jogging", "notes": "Run"})
        s = ActivitySession.objects.get(user=self.member)
        self.assertRedirects(r, reverse("activity_detail", args=[s.pk]))
        self.assertEqual((s.status, s.activity_type), (SessionStatus.IN_PROGRESS, "Jogging"))

    def test_cannot_start_second_session(self):
        in_progress(self.member)
        r = self.client.post(reverse("activity_start"), {"activity_type": "Walking"})
        self.assertEqual(r.status_code, 302)  # bounced to the existing session
        self.assertEqual(ActivitySession.objects.filter(user=self.member).count(), 1)

    def test_start_rejects_invalid_type(self):
        r = self.client.post(reverse("activity_start"), {"activity_type": "Flying"})
        self.assertEqual(r.status_code, 200)
        self.assertContains(r, "Select a valid choice")
        self.assertFalse(ActivitySession.objects.exists())

    def test_finish_computes_results(self):
        s = in_progress(self.member, started_minutes_ago=30, kind="Jogging")
        r = self.client.post(reverse("activity_finish", args=[s.pk]), {"distance_km": "3.50", "notes": "Nice"})
        self.assertRedirects(r, reverse("activity_detail", args=[s.pk]))
        s.refresh_from_db()
        self.assertEqual(s.status, SessionStatus.COMPLETED)
        self.assertEqual(s.distance_km, Decimal("3.50"))
        self.assertAlmostEqual(s.duration_seconds, 1800, delta=5)
        self.assertEqual(s.steps_estimated, int(Decimal("3.50") * 1312))
        self.assertAlmostEqual(float(s.calories_burned), 245.0, delta=1.0)  # 7 x 70 x 0.5h
        self.assertEqual(s.notes, "Nice")
        self.assertIsNotNone(s.end_time)

    def test_finish_under_one_minute_is_rejected(self):
        s = in_progress(self.member, started_minutes_ago=0)
        r = self.client.post(reverse("activity_finish", args=[s.pk]), {"distance_km": "0.05"})
        self.assertEqual(r.status_code, 200)
        self.assertContains(r, "at least 1 minute")
        s.refresh_from_db()
        self.assertTrue(s.is_in_progress)

    def test_finish_rejects_impossible_speed(self):
        s = in_progress(self.member, started_minutes_ago=10, kind="Walking")
        r = self.client.post(reverse("activity_finish", args=[s.pk]), {"distance_km": "20"})
        self.assertContains(r, "faster than a realistic")
        s.refresh_from_db()
        self.assertTrue(s.is_in_progress)

    def test_finish_requires_distance(self):
        s = in_progress(self.member, started_minutes_ago=10)
        r = self.client.post(reverse("activity_finish", args=[s.pk]), {"distance_km": ""})
        self.assertContains(r, "Enter the distance")

    def test_finish_rejects_negative_and_huge_distance(self):
        s = in_progress(self.member, started_minutes_ago=10)
        for bad in ("-1", "0", "101", "abc"):
            r = self.client.post(reverse("activity_finish", args=[s.pk]), {"distance_km": bad})
            self.assertEqual(r.status_code, 200, bad)
            s.refresh_from_db()
            self.assertTrue(s.is_in_progress, bad)

    def test_cancel_marks_cancelled_and_excludes_from_totals(self):
        s = in_progress(self.member)
        self.client.post(reverse("activity_cancel", args=[s.pk]))
        s.refresh_from_db()
        self.assertEqual(s.status, SessionStatus.CANCELLED)
        self.assertEqual(self.client.get(reverse("activity_list")).context["totals"]["sessions"], 0)
        # a new session is allowed once the old one is cancelled
        self.client.post(reverse("activity_start"), {"activity_type": "Walking"})
        self.assertEqual(ActivitySession.objects.filter(user=self.member).count(), 2)

    def test_cannot_finish_completed_session(self):
        s = completed(self.member)
        self.client.post(reverse("activity_finish", args=[s.pk]), {"distance_km": "1"})
        s.refresh_from_db()
        self.assertEqual(s.distance_km, Decimal("3.00"))


# ------------------------------------------------------------------ GPS endpoint
class GpsPointTests(BaseCase):
    def post_point(self, session, payload):
        return self.client.post(reverse("activity_point", args=[session.pk]), json.dumps(payload), content_type="application/json")

    def test_saves_points_and_returns_running_distance(self):
        s = in_progress(self.member)
        self.assertEqual(self.post_point(s, {"latitude": 10.0, "longitude": 123.0}).json()["points"], 1)
        data = self.post_point(s, {"latitude": 10.01, "longitude": 123.0}).json()
        self.assertTrue(data["ok"])
        self.assertEqual(data["points"], 2)
        self.assertAlmostEqual(float(data["distance_km"]), 1.11, delta=0.02)

    def test_rejects_bad_payloads(self):
        s = in_progress(self.member)
        for payload in ({}, {"latitude": "x", "longitude": 1}, {"latitude": 95, "longitude": 0}, {"latitude": 0, "longitude": 181}):
            self.assertIn(self.post_point(s, payload).status_code, (400,), payload)
        self.assertEqual(s.route_points.count(), 0)
        self.assertEqual(self.client.post(reverse("activity_point", args=[s.pk]), "not json", content_type="application/json").status_code, 400)

    def test_rejects_points_for_finished_session(self):
        s = completed(self.member)
        self.assertEqual(self.post_point(s, {"latitude": 10, "longitude": 123}).status_code, 409)

    def test_detail_prefills_finish_distance_from_gps(self):
        s = in_progress(self.member, started_minutes_ago=20)
        self.post_point(s, {"latitude": 10.0, "longitude": 123.0})
        self.post_point(s, {"latitude": 10.01, "longitude": 123.0})
        r = self.client.get(reverse("activity_detail", args=[s.pk]))
        self.assertContains(r, 'value="1.11"')


# ------------------------------------------------------------------ CREATE (manual) / UPDATE
class ManualAndEditTests(BaseCase):
    def payload(self, **over):
        start = (timezone.localtime() - timedelta(hours=3)).strftime("%Y-%m-%dT%H:%M")
        data = {"activity_type": "Walking", "start_time": start, "duration_minutes": "45", "distance_km": "3.20", "notes": "Evening"}
        data.update(over)
        return data

    def test_manual_log_saves_for_current_user_with_results(self):
        r = self.client.post(reverse("activity_manual"), self.payload())
        s = ActivitySession.objects.get(user=self.member)
        self.assertRedirects(r, reverse("activity_detail", args=[s.pk]))
        self.assertEqual((s.status, s.duration_seconds, s.distance_km), (SessionStatus.COMPLETED, 2700, Decimal("3.20")))
        self.assertEqual(s.calories_burned, estimate_calories("Walking", Decimal("70.00"), 2700))
        self.assertEqual(s.end_time - s.start_time, timedelta(minutes=45))

    def test_validation_errors(self):
        future = (timezone.localtime() + timedelta(days=1)).strftime("%Y-%m-%dT%H:%M")
        bad_cases = {
            "future start": self.payload(start_time=future),
            "ends in future": self.payload(start_time=(timezone.localtime() - timedelta(minutes=10)).strftime("%Y-%m-%dT%H:%M"), duration_minutes="60"),
            "zero duration": self.payload(duration_minutes="0"),
            "too long": self.payload(duration_minutes="721"),
            "zero distance": self.payload(distance_km="0"),
            "too far": self.payload(distance_km="101"),
            "impossible pace": self.payload(distance_km="30"),
            "missing start": self.payload(start_time=""),
            "bad type": self.payload(activity_type="Swimming"),
        }
        for label, data in bad_cases.items():
            r = self.client.post(reverse("activity_manual"), data)
            self.assertEqual(r.status_code, 200, label)
            self.assertTrue(r.context["form"].errors, label)
        self.assertFalse(ActivitySession.objects.exists())

    def test_edit_recalculates_and_keeps_owner(self):
        s = completed(self.member, minutes=30, km="2.00", kind="Walking")
        r = self.client.post(reverse("activity_edit", args=[s.pk]), self.payload(activity_type="Jogging", duration_minutes="30", distance_km="4.00", notes="Edited"))
        self.assertRedirects(r, reverse("activity_detail", args=[s.pk]))
        s.refresh_from_db()
        self.assertEqual((s.activity_type, s.distance_km, s.notes, s.user_id), ("Jogging", Decimal("4.00"), "Edited", self.member.pk))
        self.assertEqual(s.calories_burned, estimate_calories("Jogging", Decimal("70.00"), 1800))

    def test_edit_form_is_prefilled(self):
        s = completed(self.member, minutes=40, km="2.50")
        r = self.client.get(reverse("activity_edit", args=[s.pk]))
        self.assertContains(r, 'value="40"')
        self.assertContains(r, 'value="2.50"')

    def test_cannot_edit_in_progress_session(self):
        s = in_progress(self.member)
        r = self.client.get(reverse("activity_edit", args=[s.pk]))
        self.assertRedirects(r, reverse("activity_detail", args=[s.pk]))


# ------------------------------------------------------------------ READ / filters
class ListTests(BaseCase):
    def test_totals_and_filters(self):
        completed(self.member, minutes=30, km="3.00", kind="Walking")
        completed(self.member, minutes=30, km="4.00", kind="Jogging")
        cancelled = in_progress(self.member)
        cancelled.status = SessionStatus.CANCELLED
        cancelled.save()
        r = self.client.get(reverse("activity_list"))
        self.assertEqual(r.context["totals"]["sessions"], 2)
        self.assertEqual(r.context["totals"]["distance_km"], Decimal("7.00"))
        self.assertEqual(len(r.context["page"]), 3)
        self.assertEqual(len(self.client.get(reverse("activity_list"), {"type": "Jogging"}).context["page"]), 1)
        self.assertEqual(len(self.client.get(reverse("activity_list"), {"status": "Cancelled"}).context["page"]), 1)
        self.assertEqual(len(self.client.get(reverse("activity_list"), {"type": "bogus"}).context["page"]), 3)  # ignored

    def test_pagination(self):
        for i in range(10):
            completed(self.member, days_ago=i + 1)
        self.assertEqual(len(self.client.get(reverse("activity_list")).context["page"]), 8)
        self.assertEqual(len(self.client.get(reverse("activity_list"), {"page": 2}).context["page"]), 2)

    def test_empty_state(self):
        self.assertContains(self.client.get(reverse("activity_list")), "No activities yet")


# ------------------------------------------------------------------ DELETE
class DeleteTests(BaseCase):
    def test_get_shows_confirmation_and_does_not_delete(self):
        s = completed(self.member)
        self.assertContains(self.client.get(reverse("activity_delete", args=[s.pk])), "Delete this activity?")
        self.assertTrue(ActivitySession.objects.filter(pk=s.pk).exists())

    def test_post_deletes_own_session(self):
        s = completed(self.member)
        r = self.client.post(reverse("activity_delete", args=[s.pk]))
        self.assertRedirects(r, reverse("activity_list"))
        self.assertFalse(ActivitySession.objects.filter(pk=s.pk).exists())

    def test_can_delete_in_progress_session_to_unblock_start(self):
        s = in_progress(self.member)
        self.client.post(reverse("activity_delete", args=[s.pk]))
        self.assertFalse(ActivitySession.objects.exists())


# ------------------------------------------------------------------ ADMIN role
class AdminTests(BaseCase):
    def setUp(self):
        super().setUp()
        self.client.force_login(self.admin)

    def test_admin_sees_every_members_sessions_and_can_filter(self):
        a, b = completed(self.member), completed(self.other)
        r = self.client.get(reverse("admin_activity_list"))
        self.assertEqual(len(r.context["page"]), 2)
        r = self.client.get(reverse("admin_activity_list"), {"member": self.other.pk})
        self.assertEqual([s.pk for s in r.context["page"]], [b.pk])

    def test_admin_can_view_but_not_edit_or_finish(self):
        s = completed(self.member)
        self.assertEqual(self.client.get(reverse("activity_detail", args=[s.pk])).status_code, 200)
        self.assertRedirects(self.client.get(reverse("activity_edit", args=[s.pk])), reverse("admin_dashboard"))

    def test_admin_can_delete_any_session(self):
        s = completed(self.member)
        r = self.client.post(reverse("activity_delete", args=[s.pk]))
        self.assertRedirects(r, reverse("admin_activity_list"))
        self.assertFalse(ActivitySession.objects.filter(pk=s.pk).exists())


# =====================================================================================================
# PD3 HARDENING TESTS
# Each class maps to a section of the PD3 report. Names state what is proved.
# =====================================================================================================
def local_stamp(dt):
    """Format an aware datetime the way the <input type=datetime-local> sends it (local time, minute precision)."""
    return timezone.localtime(dt).strftime("%Y-%m-%dT%H:%M")


def manual_payload(minutes_ago_start=180, **over):
    start = timezone.localtime().replace(second=0, microsecond=0) - timedelta(minutes=minutes_ago_start)
    data = {"activity_type": "Walking", "start_time": local_stamp(start), "duration_minutes": "45", "distance_km": "3.20", "notes": "x"}
    data.update(over)
    return data


# ------------------------------------------------------------------ 2.1 validation and business rules
class ValidationAndBusinessRuleTests(BaseCase):
    def test_valid_manual_log_is_saved_and_redirects(self):
        r = self.client.post(reverse("activity_manual"), manual_payload())
        s = ActivitySession.objects.get(user=self.member)
        self.assertRedirects(r, reverse("activity_detail", args=[s.pk]))  # Post/Redirect/Get
        self.assertEqual(s.status, SessionStatus.COMPLETED)

    def test_invalid_manual_log_shows_errors_and_saves_nothing(self):
        r = self.client.post(reverse("activity_manual"), manual_payload(distance_km="-3", duration_minutes="0"))
        self.assertEqual(r.status_code, 200)
        self.assertTrue(r.context["form"].errors)
        self.assertContains(r, "text-danger")  # the error is rendered to the user
        self.assertFalse(ActivitySession.objects.exists())

    def test_duplicate_submission_is_rejected_as_overlap(self):
        data = manual_payload()
        self.assertEqual(self.client.post(reverse("activity_manual"), data).status_code, 302)
        r = self.client.post(reverse("activity_manual"), data)  # double click / resubmit
        self.assertEqual(r.status_code, 200)
        self.assertIn("start_time", r.context["form"].errors)
        self.assertEqual(ActivitySession.objects.filter(user=self.member).count(), 1)

    def test_partial_overlap_with_another_activity_is_rejected(self):
        self.client.post(reverse("activity_manual"), manual_payload())  # 3h ago, 45 min
        r = self.client.post(reverse("activity_manual"), manual_payload(minutes_ago_start=160, activity_type="Jogging"))
        self.assertIn("start_time", r.context["form"].errors)
        self.assertEqual(ActivitySession.objects.count(), 1)

    def test_back_to_back_activities_are_allowed(self):
        self.client.post(reverse("activity_manual"), manual_payload(minutes_ago_start=180))  # ends 135 min ago
        r = self.client.post(reverse("activity_manual"), manual_payload(minutes_ago_start=135, duration_minutes="30", distance_km="2.00"))
        self.assertEqual(r.status_code, 302)
        self.assertEqual(ActivitySession.objects.count(), 2)

    def test_manual_log_overlapping_a_running_session_is_rejected(self):
        in_progress(self.member, started_minutes_ago=60)
        r = self.client.post(reverse("activity_manual"), manual_payload(minutes_ago_start=120, duration_minutes="90", distance_km="4.00"))
        self.assertIn("start_time", r.context["form"].errors)

    def test_other_members_activities_never_cause_an_overlap_error(self):
        theirs = completed(self.other, minutes=45, days_ago=0)
        start = timezone.localtime().replace(second=0, microsecond=0) - timedelta(minutes=180)
        ActivitySession.objects.filter(pk=theirs.pk).update(start_time=start, end_time=start + timedelta(minutes=45))
        self.assertEqual(self.client.post(reverse("activity_manual"), manual_payload(minutes_ago_start=180)).status_code, 302)

    def test_start_time_older_than_a_year_is_rejected(self):
        r = self.client.post(reverse("activity_manual"), manual_payload(minutes_ago_start=60 * 24 * 400))
        self.assertIn("start_time", r.context["form"].errors)
        self.assertContains(r, "365 days ago")
        self.assertFalse(ActivitySession.objects.exists())

    def test_editing_an_old_record_without_moving_its_start_is_allowed(self):
        old = completed(self.member, minutes=30, km="3.00", days_ago=400)
        data = manual_payload(start_time=local_stamp(old.start_time), duration_minutes="30", distance_km="3.00", notes="fixed typo")
        r = self.client.post(reverse("activity_edit", args=[old.pk]), data)
        self.assertRedirects(r, reverse("activity_detail", args=[old.pk]))
        old.refresh_from_db()
        self.assertEqual(old.notes, "fixed typo")

    def test_editing_into_another_activity_is_rejected_but_not_against_itself(self):
        a = completed(self.member, minutes=45, days_ago=0)
        ActivitySession.objects.filter(pk=a.pk).update(start_time=timezone.now() - timedelta(minutes=300), end_time=timezone.now() - timedelta(minutes=255))
        b = completed(self.member, minutes=45, days_ago=0)
        ActivitySession.objects.filter(pk=b.pk).update(start_time=timezone.now() - timedelta(minutes=120), end_time=timezone.now() - timedelta(minutes=75))
        clash = self.client.post(reverse("activity_edit", args=[b.pk]), manual_payload(minutes_ago_start=290))
        self.assertIn("start_time", clash.context["form"].errors)
        same = self.client.post(reverse("activity_edit", args=[b.pk]), manual_payload(minutes_ago_start=120))
        self.assertEqual(same.status_code, 302)  # its own old time slot never counts as a clash

    def test_finish_with_non_numeric_negative_or_zero_distance_is_rejected(self):
        s = in_progress(self.member, started_minutes_ago=10)
        for bad in ("abc", "-2", "0", "0.001", "1e9"):
            r = self.client.post(reverse("activity_finish", args=[s.pk]), {"distance_km": bad})
            self.assertEqual(r.status_code, 200, bad)
        s.refresh_from_db()
        self.assertTrue(s.is_in_progress)

    def test_admin_member_filter_survives_hostile_values(self):
        """Regression: ?member=<superscript two> used to crash with a 500 (str.isdigit vs int)."""
        self.client.force_login(self.admin)
        completed(self.member)
        for value in ("\u00b2", "\u0663", "9" * 40, "-1", "1;DROP TABLE users", "", " 5 "):
            r = self.client.get(reverse("admin_activity_list"), {"member": value})
            self.assertEqual(r.status_code, 200, repr(value))
        self.assertEqual(len(self.client.get(reverse("admin_activity_list"), {"member": self.member.pk}).context["page"]), 1)

    def test_malformed_page_parameters_do_not_crash(self):
        for page in ("abc", "-4", "99999", "1.5", ""):
            self.assertEqual(self.client.get(reverse("activity_list"), {"page": page}).status_code, 200, page)


# ------------------------------------------------------------------ PD2 issues
class Pd2IssueRegressionTests(BaseCase):
    def post_point(self, session, **payload):
        return self.client.post(reverse("activity_point", args=[session.pk]), json.dumps(payload), content_type="application/json")

    def test_iss01_fix_with_80m_accuracy_is_recorded(self):
        s = in_progress(self.member)
        data = self.post_point(s, latitude=10.0, longitude=123.0, accuracy=80).json()
        self.assertTrue(data["saved"])
        self.assertEqual(s.route_points.count(), 1)

    def test_iss01_fix_with_very_weak_signal_is_declined_without_an_error(self):
        s = in_progress(self.member)
        r = self.post_point(s, latitude=10.0, longitude=123.0, accuracy=400)
        self.assertEqual(r.status_code, 200)
        self.assertEqual((r.json()["ok"], r.json()["saved"], r.json()["reason"]), (True, False, "weak_signal"))
        self.assertEqual(s.route_points.count(), 0)

    def test_iss05_standing_still_adds_no_distance(self):
        s = in_progress(self.member)
        self.post_point(s, latitude=10.0, longitude=123.0, accuracy=8)
        for i in range(30):  # ~1 m of noise around the same spot
            self.post_point(s, latitude=10.0 + (i % 3) * 0.00001, longitude=123.0, accuracy=8)
        self.assertEqual(s.route_points.count(), 1)
        self.assertEqual(self.post_point(s, latitude=10.0, longitude=123.0, accuracy=8).json()["distance_km"], "0.00")

    def test_iss05_real_movement_is_still_counted(self):
        s = in_progress(self.member)
        self.post_point(s, latitude=10.0, longitude=123.0, accuracy=8)
        data = self.post_point(s, latitude=10.01, longitude=123.0, accuracy=8).json()
        self.assertTrue(data["saved"])
        self.assertAlmostEqual(float(data["distance_km"]), 1.11, delta=0.02)

    def test_bad_accuracy_values_are_rejected_with_400(self):
        s = in_progress(self.member)
        for bad in ("abc", -5, True, [1], float("nan")):
            body = json.dumps({"latitude": 10, "longitude": 123, "accuracy": bad})
            r = self.client.post(reverse("activity_point", args=[s.pk]), body, content_type="application/json")
            self.assertEqual(r.status_code, 400, repr(bad))
        self.assertEqual(s.route_points.count(), 0)

    def test_iss02_session_running_over_12_hours_can_be_finished_and_is_capped(self):
        s = in_progress(self.member, started_minutes_ago=13 * 60)
        r = self.client.post(reverse("activity_finish", args=[s.pk]), {"distance_km": "20"}, follow=True)
        s.refresh_from_db()
        self.assertEqual(s.status, SessionStatus.COMPLETED)
        self.assertEqual(s.duration_seconds, 12 * 3600)
        self.assertEqual(s.end_time - s.start_time, timedelta(hours=12))
        self.assertIn("saved as 12 hours", " ".join(str(m) for m in r.context["messages"]))

    def test_iss02_overdue_session_page_warns_before_finishing(self):
        s = in_progress(self.member, started_minutes_ago=13 * 60)
        self.assertContains(self.client.get(reverse("activity_detail", args=[s.pk])), "more than 12 hours")

    def test_iss03_page_script_checks_secure_context(self):
        s = in_progress(self.member)
        self.assertContains(self.client.get(reverse("activity_detail", args=[s.pk])), "isSecureContext")

    def test_iss04_live_preview_svg_is_present_for_a_running_session(self):
        s = in_progress(self.member)
        r = self.client.get(reverse("activity_detail", args=[s.pk]))
        self.assertContains(r, 'id="route-svg"')
        self.assertContains(r, 'id="route-data"')


# ------------------------------------------------------------------ 2.1 error pages
class ErrorPageTests(BaseCase):
    def test_nonexistent_record_ids_return_the_custom_404_page(self):
        missing = 999999
        for name in ("activity_detail", "activity_edit", "activity_delete"):
            r = self.client.get(reverse(name, args=[missing]))
            self.assertEqual(r.status_code, 404, name)
            self.assertTemplateUsed(r, "404.html")
            self.assertContains(r, "couldn't find that page", status_code=404)
        for name in ("activity_finish", "activity_cancel", "activity_point"):
            self.assertEqual(self.client.post(reverse(name, args=[missing])).status_code, 404, name)

    def test_absurdly_large_ids_return_404_not_500(self):
        for pk in (2**63, 2**70, 10**30):
            self.assertEqual(self.client.get(reverse("activity_detail", args=[pk])).status_code, 404, pk)

    def test_unknown_url_uses_the_custom_404_and_not_djangos_default(self):
        r = self.client.get("/definitely/not/a/page/")
        self.assertEqual(r.status_code, 404)
        self.assertTemplateUsed(r, "404.html")
        self.assertNotContains(r, "<title>Not Found</title>", status_code=404)

    def test_404_page_also_renders_for_anonymous_visitors(self):
        self.client.logout()
        self.assertContains(Client().get("/nope/"), "couldn't find that page", status_code=404)

    def test_server_error_shows_the_custom_500_page_without_leaking_details(self):
        self.client.raise_request_exception = False
        with mock.patch("activities.views.user_totals", side_effect=RuntimeError("secret internal detail")):
            with self.assertLogs("django.request", level="ERROR"):  # the error is logged server-side
                r = self.client.get(reverse("activity_list"))
        self.assertEqual(r.status_code, 500)
        self.assertTemplateUsed(r, "500.html")
        self.assertContains(r, "went wrong on our side", status_code=500)
        self.assertNotContains(r, "secret internal detail", status_code=500)
        self.assertNotContains(r, "Traceback", status_code=500)

    def test_500_template_renders_with_no_context_at_all(self):
        """Django renders 500.html with no request/context; it must not depend on user, request, url tags or a base layout."""
        html = render_to_string("500.html")
        self.assertIn("went wrong on our side", html)
        source = (Path(settings.BASE_DIR) / "templates" / "500.html").read_text()
        for forbidden in ("{{", "{%", "extends"):
            self.assertNotIn(forbidden, source, forbidden)

    def test_csrf_failure_shows_a_friendly_page(self):
        client = Client(enforce_csrf_checks=True)
        client.force_login(self.member)
        r = client.post(reverse("activity_start"), {"activity_type": "Walking"})
        self.assertContains(r, "could not be verified", status_code=403)
        self.assertFalse(ActivitySession.objects.exists())


# ------------------------------------------------------------------ 2.2 security and access control
class SecurityTests(BaseCase):
    def every_activity_url(self, pk):
        return [reverse(n) for n in ("activity_list", "activity_start", "activity_manual", "admin_activity_list")] + [
            reverse(n, args=[pk]) for n in ("activity_detail", "activity_point", "activity_finish", "activity_cancel", "activity_edit", "activity_delete")
        ]

    def test_login_required_on_every_core_feature_url_for_get_and_post(self):
        s = in_progress(self.member)
        self.client.logout()
        for url in self.every_activity_url(s.pk):
            for method in (self.client.get, self.client.post):
                r = method(url)
                self.assertEqual(r.status_code, 302, url)
                self.assertTrue(r["Location"].startswith(reverse("login")), url)
        self.assertTrue(ActivitySession.objects.filter(pk=s.pk, status=SessionStatus.IN_PROGRESS).exists())

    def test_member_cannot_reach_admin_only_page_and_is_told_why(self):
        r = self.client.get(reverse("admin_activity_list"), follow=True)
        self.assertRedirects(r, reverse("member_dashboard"))
        self.assertIn("don't have permission", " ".join(str(m) for m in r.context["messages"]))

    def test_admin_cannot_perform_member_actions(self):
        self.client.force_login(self.admin)
        s = in_progress(self.member)
        self.assertRedirects(self.client.post(reverse("activity_start"), {"activity_type": "Walking"}), reverse("admin_dashboard"))
        self.assertRedirects(self.client.post(reverse("activity_manual"), manual_payload()), reverse("admin_dashboard"))
        for name in ("activity_finish", "activity_cancel", "activity_point"):
            self.assertEqual(self.client.post(reverse(name, args=[s.pk]), {"distance_km": "1"}).status_code, 302, name)
        s.refresh_from_db()
        self.assertTrue(s.is_in_progress)
        self.assertEqual(ActivitySession.objects.count(), 1)

    def test_idor_member_cannot_modify_another_members_record_with_valid_data(self):
        theirs = completed(self.other, minutes=30, km="3.00", notes="THEIRS")
        r = self.client.post(reverse("activity_edit", args=[theirs.pk]), manual_payload(notes="HACKED", distance_km="2.00", duration_minutes="30"))
        self.assertEqual(r.status_code, 404)
        self.assertEqual(self.client.post(reverse("activity_delete", args=[theirs.pk])).status_code, 404)
        theirs.refresh_from_db()
        self.assertEqual((theirs.notes, theirs.distance_km, theirs.user_id), ("THEIRS", Decimal("3.00"), self.other.pk))

    def test_idor_blocks_gps_points_into_another_members_running_session(self):
        theirs = in_progress(self.other)
        r = self.client.post(reverse("activity_point", args=[theirs.pk]), json.dumps({"latitude": 1, "longitude": 1}), content_type="application/json")
        self.assertEqual(r.status_code, 404)
        self.assertEqual(theirs.route_points.count(), 0)

    def test_delete_is_post_only_get_shows_confirmation_and_deletes_nothing(self):
        s = completed(self.member)
        r = self.client.get(reverse("activity_delete", args=[s.pk]))
        self.assertTemplateUsed(r, "activities/confirm_delete.html")
        self.assertTrue(ActivitySession.objects.filter(pk=s.pk).exists())
        for method in (self.client.put, self.client.delete, self.client.patch):
            self.assertEqual(method(reverse("activity_delete", args=[s.pk])).status_code, 405)
        self.assertTrue(ActivitySession.objects.filter(pk=s.pk).exists())

    def test_edit_get_changes_nothing_and_other_methods_are_refused(self):
        s = completed(self.member, km="3.00")
        self.assertEqual(self.client.get(reverse("activity_edit", args=[s.pk]), {"distance_km": "9", "notes": "x"}).status_code, 200)
        self.assertEqual(self.client.put(reverse("activity_edit", args=[s.pk])).status_code, 405)
        s.refresh_from_db()
        self.assertEqual((s.distance_km, s.notes), (Decimal("3.00"), ""))

    def test_read_pages_refuse_post(self):
        self.assertEqual(self.client.post(reverse("activity_list")).status_code, 405)
        s = completed(self.member)
        self.assertEqual(self.client.post(reverse("activity_detail", args=[s.pk])).status_code, 405)

    def test_csrf_is_enforced_on_every_state_changing_post(self):
        client = Client(enforce_csrf_checks=True)
        client.force_login(self.member)
        running, done = in_progress(self.member), completed(self.member)
        targets = [
            reverse("activity_manual"), reverse("activity_edit", args=[done.pk]), reverse("activity_delete", args=[done.pk]),
            reverse("activity_finish", args=[running.pk]), reverse("activity_cancel", args=[running.pk]),
            reverse("activity_point", args=[running.pk]),
        ]
        for url in targets:
            self.assertEqual(client.post(url, manual_payload()).status_code, 403, url)
        self.assertTrue(ActivitySession.objects.filter(pk=done.pk).exists())
        running.refresh_from_db()
        self.assertTrue(running.is_in_progress)

    def test_every_post_form_in_every_template_contains_a_csrf_token(self):
        forms_found = 0
        for path in (Path(settings.BASE_DIR) / "templates").rglob("*.html"):
            for form in re.findall(r"<form\b[^>]*method=[\"']post[\"'].*?</form>", path.read_text(), re.S | re.I):
                forms_found += 1
                self.assertIn("{% csrf_token %}", form, f"{path.name} has a POST form without a CSRF token")
        self.assertGreaterEqual(forms_found, 8)

    def test_no_raw_sql_or_unsafe_output_anywhere_in_the_project(self):
        root, offenders = Path(settings.BASE_DIR), []
        patterns = [r"\|\s*safe\b", r"mark_safe", r"\.raw\(", r"\.extra\(", r"cursor\(\)", r"RawSQL", r"\{%\s*autoescape\s+off"]
        for path in list(root.glob("*/**/*.py")) + list(root.glob("templates/**/*.html")):
            if path.name.startswith("test") or "migrations" in path.parts:
                continue
            text = path.read_text()
            offenders += [f"{path.relative_to(root)}: {pat}" for pat in patterns if re.search(pat, text)]
        self.assertEqual(offenders, [])

    def test_env_file_is_gitignored_and_secrets_are_not_hardcoded(self):
        root = Path(settings.BASE_DIR)
        self.assertIn(".env", (root / ".gitignore").read_text().split())
        source = (root / "config" / "settings.py").read_text()
        self.assertIn('os.getenv("SECRET_KEY"', source)
        self.assertIn('_env_bool("DEBUG"', source)
        self.assertNotRegex(source, r"SECRET_KEY\s*=\s*[\"'][^\"']+[\"']")
        self.assertTrue(settings.SECRET_KEY)

    def test_debug_is_off_under_test_so_custom_error_pages_are_used(self):
        self.assertFalse(settings.DEBUG)


# ------------------------------------------------------------------ 2.3 data integrity
class DataIntegrityTests(BaseCase):
    def test_database_rejects_session_that_ends_before_it_starts(self):
        now = timezone.now()
        with self.assertRaises(IntegrityError), transaction.atomic():
            ActivitySession.objects.create(user=self.member, activity_type="Walking", status="Cancelled", start_time=now, end_time=now - timedelta(hours=1))

    def test_database_rejects_duration_over_12_hours(self):
        now = timezone.now()
        with self.assertRaises(IntegrityError), transaction.atomic():
            ActivitySession.objects.create(user=self.member, activity_type="Walking", status="Completed", start_time=now - timedelta(days=1),
                                           end_time=now, duration_seconds=12 * 3600 + 1)

    def test_database_rejects_completed_session_without_end_time(self):
        with self.assertRaises(IntegrityError), transaction.atomic():
            ActivitySession.objects.create(user=self.member, activity_type="Walking", status="Completed")

    def test_database_rejects_negative_distance_and_calories(self):
        now = timezone.now()
        for field in ("distance_km", "calories_burned"):
            with self.assertRaises(IntegrityError), transaction.atomic():
                ActivitySession.objects.create(user=self.member, activity_type="Walking", status="Cancelled", start_time=now, end_time=now, **{field: Decimal("-1")})

    def test_foreign_keys_declare_cascade_and_deleting_a_member_removes_their_data(self):
        for model, field in ((ActivitySession, "user"), (GpsRoutePoint, "session")):
            self.assertEqual(model._meta.get_field(field).remote_field.on_delete.__name__, "CASCADE")
        s = in_progress(self.member)
        GpsRoutePoint.objects.create(session=s, latitude=1, longitude=1)
        self.member.delete()
        self.assertEqual((ActivitySession.objects.count(), GpsRoutePoint.objects.count()), (0, 0))

    def test_finishing_twice_is_refused_and_keeps_the_first_result(self):
        s = in_progress(self.member, started_minutes_ago=30, kind="Jogging")
        url = reverse("activity_finish", args=[s.pk])
        self.client.post(url, {"distance_km": "3.00"})
        r = self.client.post(url, {"distance_km": "9.00"}, follow=True)  # double submit / second tab
        s.refresh_from_db()
        self.assertEqual(s.distance_km, Decimal("3.00"))
        self.assertIn("Only an activity in progress", " ".join(str(m) for m in r.context["messages"]))

    def test_invalid_state_transitions_are_refused(self):
        done = completed(self.member)
        r = self.client.post(reverse("activity_cancel", args=[done.pk]), follow=True)
        done.refresh_from_db()
        self.assertEqual(done.status, SessionStatus.COMPLETED)
        self.assertIn("Only an activity in progress", " ".join(str(m) for m in r.context["messages"]))
        running = in_progress(self.member)
        self.assertEqual(self.client.get(reverse("activity_edit", args=[running.pk])).status_code, 302)  # cannot edit a running session

    def test_route_points_cannot_exceed_the_cap_and_only_for_running_sessions(self):
        with mock.patch("activities.views.MAX_POINTS_PER_SESSION", 2):
            s = in_progress(self.member)
            for i in range(3):
                r = self.client.post(reverse("activity_point", args=[s.pk]), json.dumps({"latitude": 10 + i * 0.01, "longitude": 123}), content_type="application/json")
        self.assertEqual((s.route_points.count(), r.status_code), (2, 409))

    def test_deleting_a_session_removes_its_route_points_through_the_view(self):
        s = in_progress(self.member)
        GpsRoutePoint.objects.create(session=s, latitude=1, longitude=1)
        self.client.post(reverse("activity_delete", args=[s.pk]))
        self.assertEqual(GpsRoutePoint.objects.count(), 0)

    def test_every_successful_post_redirects_so_refresh_cannot_resubmit(self):
        running = in_progress(self.member)
        done = completed(self.member, days_ago=3)
        cases = [
            (reverse("activity_manual"), manual_payload()),
            (reverse("activity_edit", args=[done.pk]), manual_payload(minutes_ago_start=600)),
            (reverse("activity_finish", args=[running.pk]), {"distance_km": "0.20"}),
            (reverse("activity_delete", args=[done.pk]), {}),
        ]
        for url, data in cases:
            self.assertEqual(self.client.post(url, data).status_code, 302, url)
        self.assertEqual(self.client.post(reverse("activity_start"), {"activity_type": "Walking"}).status_code, 302)
        s = ActivitySession.objects.get(status=SessionStatus.IN_PROGRESS)
        self.assertEqual(self.client.post(reverse("activity_cancel", args=[s.pk])).status_code, 302)

    def test_admin_list_query_count_does_not_grow_with_rows(self):
        """select_related('user'): 3 rows and 9 rows must cost the same number of queries (no N+1)."""
        self.client.force_login(self.admin)
        for i in range(3):
            completed(self.member, days_ago=i + 1)
        with CaptureQueriesContext(connection) as few:
            self.client.get(reverse("admin_activity_list"))
        for i in range(6):
            completed(self.other, days_ago=i + 10)
        with CaptureQueriesContext(connection) as many:
            self.client.get(reverse("admin_activity_list"))
        self.assertEqual(len(few), len(many))

    def test_member_list_and_detail_query_counts_are_constant(self):
        for i in range(2):
            completed(self.member, days_ago=i + 1)
        with CaptureQueriesContext(connection) as few:
            self.client.get(reverse("activity_list"))
        for i in range(5):
            completed(self.member, days_ago=i + 10)
        with CaptureQueriesContext(connection) as many:
            self.client.get(reverse("activity_list"))
        self.assertEqual(len(few), len(many))


# ------------------------------------------------------------------ 2.1 messages for every action
class UserFeedbackMessageTests(BaseCase):
    def messages(self, response):
        return [(m.level_tag, str(m)) for m in response.context["messages"]]

    def assertMessage(self, response, level, text):
        self.assertTrue(any(lv == level and text in msg for lv, msg in self.messages(response)), self.messages(response))

    def test_every_create_update_delete_and_status_change_reports_success(self):
        r = self.client.post(reverse("activity_start"), {"activity_type": "Walking"}, follow=True)
        self.assertMessage(r, "success", "started")
        s = ActivitySession.objects.get()
        self.assertMessage(self.client.post(reverse("activity_cancel", args=[s.pk]), follow=True), "success", "cancelled")
        self.assertMessage(self.client.post(reverse("activity_manual"), manual_payload(), follow=True), "success", "Activity logged")
        done = ActivitySession.objects.get(status="Completed")
        self.assertMessage(self.client.post(reverse("activity_edit", args=[done.pk]), manual_payload(), follow=True), "success", "updated")
        self.assertMessage(self.client.post(reverse("activity_delete", args=[done.pk]), follow=True), "success", "deleted")
        running = in_progress(self.member, started_minutes_ago=20)
        self.assertMessage(self.client.post(reverse("activity_finish", args=[running.pk]), {"distance_km": "1.0"}, follow=True), "success", "Great work")

    def test_every_failed_action_reports_an_error(self):
        self.assertMessage(self.client.post(reverse("activity_start"), {"activity_type": "Flying"}), "error", "fix the highlighted")
        self.assertMessage(self.client.post(reverse("activity_manual"), manual_payload(distance_km="0")), "error", "fix the highlighted")
        running = in_progress(self.member, started_minutes_ago=20)
        self.assertMessage(self.client.post(reverse("activity_finish", args=[running.pk]), {"distance_km": "abc"}), "error", "Could not finish")
        done = completed(self.member)
        self.assertMessage(self.client.post(reverse("activity_edit", args=[done.pk]), manual_payload(duration_minutes="0")), "error", "fix the highlighted")


# ------------------------------------------------------------------ 2.3 transactions and row locks
class RowLockTests(BaseCase):
    """A deterministic stand-in for a race test: every request that changes state must lock the rows it depends on
    (SELECT ... FOR UPDATE inside transaction.atomic), so two tabs / a double click are serialised by PostgreSQL."""

    def locking_selects(self, method, url, data=None, **extra):
        with CaptureQueriesContext(connection) as ctx:
            method(url, data or {}, **extra)
        return [q["sql"] for q in ctx.captured_queries if "FOR UPDATE" in q["sql"]]

    def assertLocks(self, sql_list, table):
        self.assertTrue(any(f'"{table}"' in sql for sql in sql_list), f"no FOR UPDATE on {table}: {sql_list}")

    def test_finish_cancel_gps_point_and_delete_lock_the_session_row(self):
        running = in_progress(self.member, started_minutes_ago=20)
        point = json.dumps({"latitude": 10, "longitude": 123})
        self.assertLocks(self.locking_selects(self.client.post, reverse("activity_point", args=[running.pk]), point, content_type="application/json"), "activity_sessions")
        self.assertLocks(self.locking_selects(self.client.post, reverse("activity_finish", args=[running.pk]), {"distance_km": "1.0"}), "activity_sessions")
        other = in_progress(self.member, started_minutes_ago=5)  # finished above, so a new one is allowed
        self.assertLocks(self.locking_selects(self.client.post, reverse("activity_cancel", args=[other.pk])), "activity_sessions")
        self.assertLocks(self.locking_selects(self.client.post, reverse("activity_delete", args=[other.pk])), "activity_sessions")

    def test_manual_log_and_edit_lock_the_members_row_so_the_overlap_rule_cannot_be_raced(self):
        self.assertLocks(self.locking_selects(self.client.post, reverse("activity_manual"), manual_payload()), "users")
        done = ActivitySession.objects.get(user=self.member)
        self.assertLocks(self.locking_selects(self.client.post, reverse("activity_edit", args=[done.pk]), manual_payload()), "users")

    def test_read_only_pages_take_no_locks(self):
        s = completed(self.member)
        self.assertEqual(self.locking_selects(self.client.get, reverse("activity_list")), [])
        self.assertEqual(self.locking_selects(self.client.get, reverse("activity_detail", args=[s.pk])), [])
        self.assertEqual(self.locking_selects(self.client.get, reverse("activity_delete", args=[s.pk])), [])  # confirmation page only


# ------------------------------------------------------------------ standard features: account / dashboard access
class AccountDashboardAccessTests(BaseCase):
    def test_anonymous_users_are_sent_to_login_for_every_account_page(self):
        self.client.logout()
        for name in ("dashboard", "member_dashboard", "admin_dashboard", "profile"):
            r = self.client.get(reverse(name))
            self.assertRedirects(r, f"{reverse('login')}?next={reverse(name)}", msg_prefix=name)

    def test_each_role_lands_on_its_own_dashboard(self):
        self.assertRedirects(self.client.get(reverse("dashboard")), reverse("member_dashboard"))
        self.assertEqual(self.client.get(reverse("member_dashboard")).status_code, 200)
        self.client.force_login(self.admin)
        self.assertRedirects(self.client.get(reverse("dashboard")), reverse("admin_dashboard"))
        self.assertEqual(self.client.get(reverse("admin_dashboard")).status_code, 200)

    def test_wrong_role_dashboard_is_blocked_server_side(self):
        self.assertRedirects(self.client.get(reverse("admin_dashboard")), reverse("member_dashboard"))  # member -> admin page
        self.client.force_login(self.admin)
        self.assertRedirects(self.client.get(reverse("member_dashboard")), reverse("admin_dashboard"))  # admin -> member page

    def test_profile_only_ever_shows_and_edits_the_logged_in_users_own_record(self):
        r = self.client.get(reverse("profile"))
        self.assertEqual(r.context["profile_user"].pk, self.member.pk)
        self.assertContains(r, self.member.username)
        self.assertNotContains(r, self.other.email)
        # a forged id / role / username in the POST body is ignored
        data = {"full_name": "Changed Name", "email": self.member.email, "date_of_birth": "2000-01-01", "gender": "Male",
                "height_cm": "170", "current_weight": "70", "fitness_goal": "Weight Loss",
                "id": self.other.pk, "pk": self.other.pk, "role": "ADMIN", "username": "hacker", "is_staff": "on"}
        self.assertEqual(self.client.post(reverse("profile"), data).status_code, 302)
        self.member.refresh_from_db(); self.other.refresh_from_db()
        self.assertEqual((self.member.full_name, self.member.role, self.member.username, self.member.is_staff), ("Changed Name", "MEMBER", "member1", False))
        self.assertEqual(self.other.full_name, "User member2")

    def test_logout_is_post_only(self):
        self.assertEqual(self.client.get(reverse("logout")).status_code, 405)
        self.assertIn("_auth_user_id", self.client.session)
        self.assertRedirects(self.client.post(reverse("logout")), reverse("login"))
        self.assertNotIn("_auth_user_id", self.client.session)

    def test_member_dashboard_query_count_does_not_grow_with_activity_history(self):
        completed(self.member)
        with CaptureQueriesContext(connection) as few:
            self.client.get(reverse("member_dashboard"))
        for i in range(8):
            completed(self.member, days_ago=i + 2)
        with CaptureQueriesContext(connection) as many:
            self.client.get(reverse("member_dashboard"))
        self.assertEqual(len(few), len(many))
