import json
import math
from decimal import Decimal, InvalidOperation

from django.contrib import messages
from django.contrib.auth.decorators import login_required
from django.core.paginator import Paginator
from django.db import IntegrityError, transaction
from django.http import JsonResponse
from django.shortcuts import get_object_or_404, redirect, render
from django.utils import timezone
from django.views.decorators.http import require_http_methods, require_POST, require_safe

from accounts.decorators import admin_required, member_required
from accounts.models import Role, User

from .forms import FinishSessionForm, ManualSessionForm, StartSessionForm
from .models import (
    MAX_GPS_ACCURACY_M,
    MAX_POINTS_PER_SESSION,
    MAX_SESSION_SECONDS,
    MIN_POINT_SPACING_M,
    ActivitySession,
    ActivityType,
    GpsRoutePoint,
    SessionStatus,
)
from .services import platform_totals, user_totals
from .utils import haversine_km, movement_threshold_m, route_distance_km


def _clean_member_id(raw):
    """Plain ASCII digits only (and short enough for a bigint). str.isdigit() alone accepts characters such as
    '\u00b2' that int() rejects, which used to crash the admin filter with a 500."""
    raw = (raw or "").strip()
    return int(raw) if raw.isascii() and raw.isdigit() and len(raw) <= 18 else None


# Pages with a form: show it on GET, process it on POST, and refuse every other method with 405.
form_view = require_http_methods(["GET", "HEAD", "POST"])


def _own_session_or_404(request, pk):
    """Members only ever reach their own rows: another member's id is a 404, never a leak (BR-09)."""
    return get_object_or_404(ActivitySession.objects.select_related("user"), pk=pk, user=request.user)


def _locked_own_session(request, pk):
    """Same as _own_session_or_404 but locks the row (SELECT ... FOR UPDATE). Call inside transaction.atomic().
    Two tabs finishing/cancelling/deleting the same session are then serialised, so the second one sees the
    new status and is refused instead of overwriting the first (no invalid state transitions)."""
    return get_object_or_404(
        ActivitySession.objects.select_related("user").select_for_update(of=("self",)), pk=pk, user=request.user
    )


def _lock_member(user):
    """Serialise one member's writes so the overlap rule cannot be raced by two simultaneous submissions."""
    User.objects.select_for_update().get(pk=user.pk)


# =============================================================== READ (member)
@member_required
@require_safe
def activity_list(request):
    sessions = ActivitySession.objects.filter(user=request.user)
    activity_type = request.GET.get("type", "")
    status = request.GET.get("status", "")
    if activity_type in ActivityType.values:
        sessions = sessions.filter(activity_type=activity_type)
    if status in SessionStatus.values:
        sessions = sessions.filter(status=status)
    page = Paginator(sessions, 8).get_page(request.GET.get("page"))
    context = {
        "page": page,
        "totals": user_totals(request.user),
        "active_session": ActivitySession.objects.filter(user=request.user, status=SessionStatus.IN_PROGRESS).first(),
        "types": ActivityType.choices,
        "statuses": SessionStatus.choices,
        "sel_type": activity_type,
        "sel_status": status,
    }
    return render(request, "activities/list.html", context)


@login_required
@require_safe
def activity_detail(request, pk):
    """Members see their own sessions; admins can open any session (read-only)."""
    if request.user.role == Role.ADMIN:
        session = get_object_or_404(ActivitySession.objects.select_related("user"), pk=pk)
    else:
        session = _own_session_or_404(request, pk)
    points = list(session.route_points.values_list("latitude", "longitude"))
    context = {
        "session": session,
        "is_owner": session.user_id == request.user.pk,
        "route": [[float(lat), float(lon)] for lat, lon in points],
        "point_count": len(points),
        "gps_distance": route_distance_km(points) if points else Decimal("0.00"),
    }
    if session.is_in_progress and context["is_owner"]:
        context["finish_form"] = FinishSessionForm(
            session=session, initial={"distance_km": context["gps_distance"] or "", "notes": session.notes}
        )
    return render(request, "activities/detail.html", context)


# =============================================================== CREATE (live tracker + manual log)
@member_required
@form_view
def activity_start(request):
    existing = ActivitySession.objects.filter(user=request.user, status=SessionStatus.IN_PROGRESS).first()
    if existing:
        messages.info(request, "You already have an activity in progress.")
        return redirect("activity_detail", pk=existing.pk)

    form = StartSessionForm(request.POST or None, user=request.user)
    if request.method == "POST":
        if form.is_valid():
            try:
                with transaction.atomic():
                    session = form.save(commit=False)
                    session.user, session.start_time = request.user, timezone.now()
                    session.save()
            except IntegrityError:  # two tabs racing: the DB constraint (BR-05) wins
                messages.error(request, "You already have an activity in progress.")
                return redirect("activity_list")
            messages.success(request, f"{session.activity_type} started. Turn on GPS tracking to record your route.")
            return redirect("activity_detail", pk=session.pk)
        messages.error(request, "Please fix the highlighted fields and try again.")
    return render(request, "activities/start.html", {"form": form})


@member_required
@form_view
def activity_manual(request):
    form = ManualSessionForm(request.POST or None, user=request.user)
    if request.method == "POST":
        with transaction.atomic():
            _lock_member(request.user)
            saved = form.is_valid()  # validation (incl. the overlap rule) runs while this member's row is locked
            if saved:
                session = form.save()
        if saved:
            messages.success(
                request, f"Activity logged: {session.distance_km} km, {session.calories_burned} kcal burned."
            )
            return redirect("activity_detail", pk=session.pk)
        messages.error(request, "Please fix the highlighted fields and try again.")
    return render(request, "activities/form.html", {"form": form, "mode": "log"})


# =============================================================== live tracking endpoints
@member_required
@require_POST
def activity_point(request, pk):
    """One transaction with the session row locked: concurrent fixes cannot push a session past the point
    cap, and a fix cannot slip in after a finish/cancel from another tab."""
    with transaction.atomic():
        return _record_point(request, pk)


def _record_point(request, pk):
    """Receives one GPS fix from the browser's Geolocation API while a session is In_Progress.

    Fixes that are too inaccurate (ISS-01) or that only move within the signal noise (ISS-05) are
    acknowledged but not stored, so a weak desktop/indoor signal no longer silently stalls the tracker
    and standing still no longer adds phantom distance.
    """
    session = _locked_own_session(request, pk)
    if not session.is_in_progress:
        return JsonResponse({"ok": False, "error": "This session is not in progress."}, status=409)
    try:
        payload = json.loads(request.body or b"{}")
        lat = Decimal(str(payload["latitude"])).quantize(Decimal("0.00000001"))
        lon = Decimal(str(payload["longitude"])).quantize(Decimal("0.00000001"))
        raw_accuracy = payload.get("accuracy")  # optional: metres, from Geolocation coords.accuracy
        accuracy = None
        if raw_accuracy is not None:
            if isinstance(raw_accuracy, bool):
                raise TypeError("accuracy must be a number")
            accuracy = float(raw_accuracy)
            if not math.isfinite(accuracy) or accuracy < 0:
                raise ValueError("accuracy must be a non-negative number")
    except (ValueError, KeyError, TypeError, AttributeError, InvalidOperation):
        return JsonResponse({"ok": False, "error": "latitude and longitude are required numbers."}, status=400)
    if not (Decimal("-90") <= lat <= Decimal("90") and Decimal("-180") <= lon <= Decimal("180")):
        return JsonResponse({"ok": False, "error": "Coordinates are out of range."}, status=400)

    stored = list(session.route_points.values_list("latitude", "longitude"))
    totals = {"points": len(stored), "distance_km": str(route_distance_km(stored))}

    if accuracy is not None and accuracy > MAX_GPS_ACCURACY_M:  # ISS-01: too weak to trust, but not an error
        return JsonResponse({
            "ok": True, "saved": False, "reason": "weak_signal", **totals,
            "message": f"GPS accuracy is about {round(accuracy)} m, too weak to track. Move to open sky or type your distance in.",
        })
    if len(stored) >= MAX_POINTS_PER_SESSION:
        return JsonResponse({"ok": False, "error": "Route point limit reached for this session."}, status=409)
    if stored:  # ISS-05: ignore movement inside the noise radius of the last stored point
        last_lat, last_lon = stored[-1]
        moved_m = haversine_km(last_lat, last_lon, lat, lon) * 1000
        if moved_m < movement_threshold_m(accuracy, MIN_POINT_SPACING_M):
            return JsonResponse({
                "ok": True, "saved": False, "reason": "no_movement", **totals,
                "message": "Tracking... you have not moved far enough to add a point.",
            })

    GpsRoutePoint.objects.create(session=session, latitude=lat, longitude=lon)
    stored.append((lat, lon))
    return JsonResponse({"ok": True, "saved": True, "points": len(stored), "distance_km": str(route_distance_km(stored))})


@member_required
@require_POST
def activity_finish(request, pk):
    with transaction.atomic():  # locked row: a double click / second tab cannot finish the same session twice
        session = _locked_own_session(request, pk)
        if not session.is_in_progress:
            messages.error(request, "Only an activity in progress can be finished.")
            return redirect("activity_detail", pk=session.pk)
        form = FinishSessionForm(request.POST, session=session)
        if form.is_valid():
            session = form.save()
            messages.success(
                request, f"Great work! {session.distance_km} km in {session.duration_display}. You burned about {session.calories_burned} kcal."
            )
            if form.was_capped:
                messages.warning(
                    request,
                    f"This activity had been running for more than {MAX_SESSION_SECONDS // 3600} hours, so it was saved as "
                    f"{MAX_SESSION_SECONDS // 3600} hours. Use Edit if the real duration was different.",
                )
            return redirect("activity_detail", pk=session.pk)
    messages.error(request, "Could not finish the activity. Please fix the errors below.")
    points = list(session.route_points.values_list("latitude", "longitude"))
    context = {
        "session": session,
        "is_owner": True,
        "route": [[float(lat), float(lon)] for lat, lon in points],
        "point_count": len(points),
        "gps_distance": route_distance_km(points) if points else Decimal("0.00"),
        "finish_form": form,
    }
    return render(request, "activities/detail.html", context)


@member_required
@require_POST
def activity_cancel(request, pk):
    with transaction.atomic():
        session = _locked_own_session(request, pk)
        if not session.is_in_progress:
            messages.error(request, "Only an activity in progress can be cancelled.")
        else:
            session.status, session.end_time = SessionStatus.CANCELLED, timezone.now()
            session.save(update_fields=["status", "end_time", "updated_at"])
            messages.success(request, "Activity cancelled. Nothing was added to your totals.")
    return redirect("activity_detail", pk=session.pk)


# =============================================================== UPDATE
@member_required
@form_view
def activity_edit(request, pk):
    session = _own_session_or_404(request, pk)
    if not session.is_completed:
        messages.error(request, "Only completed activities can be edited.")
        return redirect("activity_detail", pk=session.pk)
    form = ManualSessionForm(request.POST or None, instance=session, user=request.user)
    if request.method == "POST":
        with transaction.atomic():
            _lock_member(request.user)
            saved = form.is_valid()  # validated while this member's row is locked (overlap rule)
            if saved:
                form.save()
        if saved:
            messages.success(request, "Activity updated. Calories and steps were recalculated.")
            return redirect("activity_detail", pk=session.pk)
        messages.error(request, "Please fix the highlighted fields and try again.")
    return render(request, "activities/form.html", {"form": form, "mode": "edit", "session": session})


# =============================================================== DELETE
def _session_for_delete(request, pk, *, lock=False):
    """Members reach only their own sessions; admins may reach any session (moderation). Anything else is a 404."""
    queryset = ActivitySession.objects.select_related("user")
    if lock:  # only valid inside transaction.atomic()
        queryset = queryset.select_for_update(of=("self",))
    if request.user.role == Role.ADMIN:
        return get_object_or_404(queryset, pk=pk)
    return get_object_or_404(queryset, pk=pk, user=request.user)


@login_required
@form_view
def activity_delete(request, pk):
    """GET shows the confirmation page and never deletes. Only POST deletes (confirm_delete.html)."""
    if request.method == "POST":
        with transaction.atomic():  # the session and its GPS route points go together or not at all
            session = _session_for_delete(request, pk, lock=True)
            session.delete()
        messages.success(request, "Activity deleted.")
        return redirect("activity_list" if request.user.role == Role.MEMBER else "admin_activity_list")
    session = _session_for_delete(request, pk)
    return render(request, "activities/confirm_delete.html", {"session": session})


# =============================================================== ADMIN overview
@admin_required
@require_safe
def admin_activity_list(request):
    sessions = ActivitySession.objects.select_related("user")
    member_id = _clean_member_id(request.GET.get("member"))
    activity_type = request.GET.get("type", "")
    if member_id is not None:
        sessions = sessions.filter(user_id=member_id)
    if activity_type in ActivityType.values:
        sessions = sessions.filter(activity_type=activity_type)
    page = Paginator(sessions, 10).get_page(request.GET.get("page"))
    context = {
        "page": page,
        "totals": platform_totals(),
        "members": User.objects.filter(role=Role.MEMBER).order_by("full_name"),
        "types": ActivityType.choices,
        "sel_member": str(member_id) if member_id is not None else "",
        "sel_type": activity_type,
    }
    return render(request, "activities/admin_list.html", context)
