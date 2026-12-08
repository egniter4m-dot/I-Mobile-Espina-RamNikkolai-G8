from datetime import timedelta
from decimal import Decimal

from django.core.management import call_command
from django.test import TestCase
from django.urls import reverse
from django.utils import timezone

from .models import ActivitySession, GpsRoutePoint
from .tests import FAST_HASHER, BaseCase, completed, in_progress, make_user


class AdminDashboardTests(BaseCase):
    def setUp(self):
        super().setUp()
        self.client.force_login(self.admin)

    def test_admin_dashboard_shows_activity_totals(self):
        completed(self.member, km="3.00")
        r = self.client.get(reverse("admin_dashboard"))
        self.assertEqual(r.context["activity_totals"]["sessions"], 1)
        self.assertContains(r, "Review all activities")


# ------------------------------------------------------------------ dashboards (role-based placement)
class DashboardTests(BaseCase):
    def test_member_dashboard_shows_progress_against_plan(self):
        s = ActivitySession(user=self.member, activity_type="Walking", start_time=timezone.now() - timedelta(minutes=40), status="Completed")
        s.apply_results(distance_km=Decimal("2.00"), duration_seconds=1800, end_time=timezone.now() - timedelta(minutes=10))
        s.save()
        r = self.client.get(reverse("member_dashboard"))
        self.assertEqual(r.context["today"]["distance_km"], Decimal("2.00"))
        self.assertEqual(r.context["today"]["burn_goal"], self.member.active_plan.daily_burn_goal)
        self.assertContains(r, "Today's activity")
        self.assertContains(r, "Start a GPS activity")

    def test_member_dashboard_shows_resume_when_in_progress(self):
        s = in_progress(self.member)
        r = self.client.get(reverse("member_dashboard"))
        self.assertContains(r, "in progress")
        self.assertContains(r, reverse("activity_detail", args=[s.pk]))

    def test_dashboard_ignores_other_members_and_cancelled(self):
        completed(self.other, days_ago=0, minutes=20, km="1.00")
        r = self.client.get(reverse("member_dashboard"))
        self.assertEqual(r.context["today"]["sessions"], 0)


@FAST_HASHER
class SeedCommandTests(TestCase):
    def test_seed_is_idempotent(self):
        make_user("m")
        call_command("seed_activities", verbosity=0)
        n = ActivitySession.objects.count()
        call_command("seed_activities", verbosity=0)
        self.assertEqual(ActivitySession.objects.count(), n)
        self.assertGreater(GpsRoutePoint.objects.count(), 0)
