"""
I'Mobile - Phase 2 core feature: GPS Activity Tracker.

Maps to SDD Section 4: ACTIVITY_SESSIONS and GPS_ROUTE_POINTS.
Every session belongs to exactly one user (ForeignKey), and every route point belongs to one session.
Business rules enforced here: BR-05 (only one In_Progress session per user, enforced by the database),
plus the distance / duration / speed bounds below.
"""
from decimal import ROUND_HALF_UP, Decimal

from django.conf import settings
from django.core.validators import MaxValueValidator, MinValueValidator
from django.db import models
from django.db.models import F, Q
from django.utils import timezone

from .utils import format_duration


class ActivityType(models.TextChoices):
    WALKING = "Walking", "Walking"
    JOGGING = "Jogging", "Jogging"
    HIKING = "Hiking", "Hiking"


class SessionStatus(models.TextChoices):
    IN_PROGRESS = "In_Progress", "In progress"
    COMPLETED = "Completed", "Completed"
    CANCELLED = "Cancelled", "Cancelled"


# ---------------------------------------------------------------- business-rule constants
MIN_SESSION_SECONDS = 60  # shorter sessions can only be cancelled, not saved
MAX_SESSION_SECONDS = 12 * 3600  # 12 hours
MAX_DISTANCE_KM = Decimal("100.00")
MAX_POINTS_PER_SESSION = 5000
MAX_BACKDATE_DAYS = 365  # a manually logged activity cannot start more than a year ago
# GPS quality rules (PD2 ISS-01 / ISS-05)
MAX_GPS_ACCURACY_M = 100  # fixes reporting a worse error radius than this are not trusted (was a hard-coded 50 m in the browser)
MIN_POINT_SPACING_M = 5  # movement smaller than this (or than half the reported accuracy) is treated as signal jitter
STEPS_PER_KM = 1312  # average adult stride, used to estimate steps from distance

# MET values (Compendium of Physical Activities): kcal = MET x body weight (kg) x hours
MET_VALUES = {ActivityType.WALKING: 3.5, ActivityType.JOGGING: 7.0, ActivityType.HIKING: 6.0}
# Fastest believable average speed per activity (km/h). Anything faster is rejected as a data-entry error.
MAX_SPEED_KMH = {ActivityType.WALKING: 9, ActivityType.JOGGING: 25, ActivityType.HIKING: 10}


def estimate_calories(activity_type, weight_kg, duration_seconds):
    met = MET_VALUES[activity_type]
    kcal = Decimal(str(met)) * Decimal(str(weight_kg)) * (Decimal(duration_seconds) / Decimal(3600))
    return kcal.quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)


def max_distance_for(activity_type, duration_seconds):
    """Largest plausible distance (km) for the activity over this duration."""
    hours = Decimal(duration_seconds) / Decimal(3600)
    return (Decimal(MAX_SPEED_KMH[activity_type]) * hours).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)


# ---------------------------------------------------------------- ACTIVITY_SESSIONS
class ActivitySession(models.Model):
    # CASCADE: a session is personal data that has no meaning without its owner, so deleting a member's
    # account removes their sessions (and, through GpsRoutePoint, their routes). Nothing else points at a session.
    user = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.CASCADE, related_name="activity_sessions")
    activity_type = models.CharField(max_length=20, choices=ActivityType.choices)
    start_time = models.DateTimeField(default=timezone.now)
    end_time = models.DateTimeField(null=True, blank=True)
    duration_seconds = models.PositiveIntegerField(default=0, validators=[MaxValueValidator(MAX_SESSION_SECONDS)])
    distance_km = models.DecimalField(
        max_digits=6, decimal_places=2, default=Decimal("0.00"), validators=[MinValueValidator(Decimal("0")), MaxValueValidator(MAX_DISTANCE_KM)]
    )
    steps_estimated = models.PositiveIntegerField(default=0)
    calories_burned = models.DecimalField(max_digits=7, decimal_places=2, default=Decimal("0.00"))
    status = models.CharField(max_length=20, choices=SessionStatus.choices, default=SessionStatus.IN_PROGRESS)
    notes = models.CharField(max_length=255, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        db_table = "activity_sessions"
        ordering = ["-start_time", "-id"]
        indexes = [models.Index(fields=["user", "-start_time"], name="activity_user_start_idx")]
        constraints = [
            # BR-05: a user can have at most one In_Progress session, enforced by the database itself.
            models.UniqueConstraint(
                fields=["user"], condition=Q(status="In_Progress"), name="one_in_progress_session_per_user"
            ),
            models.CheckConstraint(condition=Q(activity_type__in=ActivityType.values), name="activity_type_valid"),
            models.CheckConstraint(condition=Q(status__in=SessionStatus.values), name="activity_status_valid"),
            models.CheckConstraint(
                condition=Q(distance_km__gte=0) & Q(distance_km__lte=MAX_DISTANCE_KM), name="activity_distance_range"
            ),
            models.CheckConstraint(condition=Q(calories_burned__gte=0), name="activity_calories_nonnegative"),
            models.CheckConstraint(condition=Q(duration_seconds__lte=MAX_SESSION_SECONDS), name="activity_duration_max"),
            # a session cannot end before it starts
            models.CheckConstraint(
                condition=Q(end_time__isnull=True) | Q(end_time__gte=F("start_time")), name="activity_end_after_start"
            ),
            # a Completed session always has an end time (state-transition invariant)
            models.CheckConstraint(
                condition=~Q(status="Completed") | Q(end_time__isnull=False), name="activity_completed_has_end"
            ),
        ]

    def __str__(self):
        return f"{self.user.username}: {self.activity_type} on {self.start_time:%Y-%m-%d} ({self.status})"

    # ---- state helpers
    @property
    def is_in_progress(self):
        return self.status == SessionStatus.IN_PROGRESS

    @property
    def is_completed(self):
        return self.status == SessionStatus.COMPLETED

    @property
    def duration_display(self):
        return format_duration(self.duration_seconds)

    @property
    def duration_minutes(self):
        return round(self.duration_seconds / 60)

    @property
    def pace_display(self):
        """Average pace as min/km, or an em dash when there is no distance."""
        if not self.distance_km or not self.duration_seconds:
            return "\u2014"
        pace = Decimal(self.duration_seconds) / Decimal(60) / self.distance_km
        minutes, seconds = divmod(int(pace * 60), 60)
        return f"{minutes}:{seconds:02d} min/km"

    @property
    def elapsed_seconds(self):
        """Seconds since the session started (only meaningful while In_Progress)."""
        return max(int((timezone.now() - self.start_time).total_seconds()), 0)

    @property
    def is_overdue(self):
        """True when an In_Progress session has been running past the maximum allowed duration (ISS-02)."""
        return self.is_in_progress and self.elapsed_seconds > MAX_SESSION_SECONDS

    # ---- the single place where results are derived from duration + distance
    def apply_results(self, *, distance_km, duration_seconds, end_time):
        self.distance_km = Decimal(distance_km).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
        self.duration_seconds = int(duration_seconds)
        self.end_time = end_time
        self.steps_estimated = int(self.distance_km * STEPS_PER_KM)
        self.calories_burned = estimate_calories(self.activity_type, self.user.current_weight, self.duration_seconds)


# ---------------------------------------------------------------- GPS_ROUTE_POINTS
class GpsRoutePoint(models.Model):
    # CASCADE: a route point is meaningless without its session, so they are deleted together (inside one transaction).
    session = models.ForeignKey(ActivitySession, on_delete=models.CASCADE, related_name="route_points")
    latitude = models.DecimalField(
        max_digits=10, decimal_places=8, validators=[MinValueValidator(Decimal("-90")), MaxValueValidator(Decimal("90"))]
    )
    longitude = models.DecimalField(
        max_digits=11, decimal_places=8, validators=[MinValueValidator(Decimal("-180")), MaxValueValidator(Decimal("180"))]
    )
    recorded_at = models.DateTimeField(default=timezone.now)

    class Meta:
        db_table = "gps_route_points"
        ordering = ["recorded_at", "id"]
        constraints = [
            models.CheckConstraint(condition=Q(latitude__gte=-90) & Q(latitude__lte=90), name="gps_latitude_range"),
            models.CheckConstraint(condition=Q(longitude__gte=-180) & Q(longitude__lte=180), name="gps_longitude_range"),
        ]

    def __str__(self):
        return f"({self.latitude}, {self.longitude}) @ {self.recorded_at:%H:%M:%S}"
