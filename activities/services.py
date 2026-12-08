"""Read-only queries shared by the dashboards and the activity views."""
from decimal import Decimal

from django.db.models import Count, Sum
from django.utils import timezone

from .models import ActivitySession, SessionStatus
from .utils import format_duration


def _totals(queryset):
    agg = queryset.aggregate(
        sessions=Count("id"), km=Sum("distance_km"), kcal=Sum("calories_burned"), seconds=Sum("duration_seconds")
    )
    return {
        "sessions": agg["sessions"] or 0,
        "distance_km": agg["km"] or Decimal("0.00"),
        "calories": agg["kcal"] or Decimal("0.00"),
        "seconds": agg["seconds"] or 0,
        "duration_display": format_duration(agg["seconds"] or 0),
    }


def user_totals(user):
    return _totals(ActivitySession.objects.filter(user=user, status=SessionStatus.COMPLETED))


def today_progress(user, plan=None):
    """Today's completed activity against the member's active health plan (None-safe).
    Pass the already-loaded plan to avoid fetching it a second time."""
    today = timezone.localdate()
    totals = _totals(ActivitySession.objects.filter(user=user, status=SessionStatus.COMPLETED, start_time__date=today))
    plan = plan or user.active_plan

    def pct(done, goal):
        return min(int(Decimal(done) * 100 / Decimal(goal)), 100) if goal else 0

    totals["burn_goal"] = plan.daily_burn_goal if plan else None
    totals["dist_goal"] = plan.daily_dist_goal if plan else None
    totals["burn_pct"] = pct(totals["calories"], totals["burn_goal"])
    totals["dist_pct"] = pct(totals["distance_km"], totals["dist_goal"])
    return totals


def platform_totals():
    return _totals(ActivitySession.objects.filter(status=SessionStatus.COMPLETED))
