import json
from datetime import date, timedelta
from decimal import Decimal

from django.db import IntegrityError, transaction
from django.test import TestCase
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
