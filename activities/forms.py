from datetime import timedelta
from decimal import Decimal

from django import forms
from django.db.models import Q
from django.utils import timezone

from .models import (
    MAX_BACKDATE_DAYS,
    MAX_DISTANCE_KM,
    MAX_SESSION_SECONDS,
    MIN_SESSION_SECONDS,
    ActivitySession,
    ActivityType,
    SessionStatus,
    max_distance_for,
)

TEXT = {"class": "field"}


def _check_distance_vs_duration(activity_type, distance_km, duration_seconds):
    """Business rule: reject distances nobody could cover in that time (raises ValidationError)."""
    limit = max_distance_for(activity_type, duration_seconds)
    if distance_km > limit:
        raise forms.ValidationError(
            f"{distance_km} km in {round(duration_seconds / 60)} min is faster than a realistic {activity_type.lower()} pace "
            f"(at most {limit} km for that time). Check the distance or the duration."
        )


class StartSessionForm(forms.ModelForm):
    """Create step of the live tracker: begin a session (BR-05: only one at a time)."""

    class Meta:
        model = ActivitySession
        fields = ["activity_type", "notes"]
        widgets = {
            "activity_type": forms.Select(attrs=TEXT),
            "notes": forms.TextInput(attrs={**TEXT, "placeholder": "Optional, e.g. Morning loop at the park"}),
        }

    def __init__(self, *args, user, **kwargs):
        super().__init__(*args, **kwargs)
        self.user = user
        self.instance.user = user

    def clean(self):
        cleaned = super().clean()
        if ActivitySession.objects.filter(user=self.user, status=SessionStatus.IN_PROGRESS).exists():
            raise forms.ValidationError("You already have an activity in progress. Finish or cancel it before starting another.")
        return cleaned


class ManualSessionForm(forms.ModelForm):
    """Log a past activity by hand (no GPS), or edit a completed one."""

    duration_minutes = forms.IntegerField(
        label="Duration (minutes)",
        min_value=MIN_SESSION_SECONDS // 60,
        max_value=MAX_SESSION_SECONDS // 60,
        widget=forms.NumberInput(attrs={**TEXT, "inputmode": "numeric"}),
        error_messages={"required": "Enter how long the activity lasted."},
    )
    distance_km = forms.DecimalField(
        label="Distance (km)",
        min_value=Decimal("0.01"),
        max_value=MAX_DISTANCE_KM,
        max_digits=6,
        decimal_places=2,
        widget=forms.NumberInput(attrs={**TEXT, "step": "0.01", "inputmode": "decimal"}),
        error_messages={"required": "Enter the distance you covered."},
    )

    class Meta:
        model = ActivitySession
        fields = ["activity_type", "start_time", "duration_minutes", "distance_km", "notes"]
        labels = {"start_time": "Started at", "activity_type": "Activity type"}
        widgets = {
            "activity_type": forms.Select(attrs=TEXT),
            "start_time": forms.DateTimeInput(attrs={**TEXT, "type": "datetime-local"}, format="%Y-%m-%dT%H:%M"),
            "notes": forms.TextInput(attrs={**TEXT, "placeholder": "Optional"}),
        }
        error_messages = {"start_time": {"required": "Choose when the activity started."}}

    def __init__(self, *args, user, **kwargs):
        super().__init__(*args, **kwargs)
        self.fields["start_time"].input_formats = ["%Y-%m-%dT%H:%M", "%Y-%m-%d %H:%M", "%Y-%m-%d %H:%M:%S"]
        self.user = user
        self.instance.user = user
        if self.instance.pk:
            self.fields["duration_minutes"].initial = self.instance.duration_minutes
            self.initial.setdefault("duration_minutes", self.instance.duration_minutes)

    def _start_is_unchanged(self, start):
        """Editing an old record without moving its start time must not trip the back-dating rule."""
        original = self.instance.start_time if self.instance.pk else None
        return bool(original) and start.replace(second=0, microsecond=0) == original.replace(second=0, microsecond=0)

    def clean_start_time(self):
        start = self.cleaned_data["start_time"]
        now = timezone.now()
        if start > now:
            raise forms.ValidationError("The start time cannot be in the future.")
        if start < now - timedelta(days=MAX_BACKDATE_DAYS) and not self._start_is_unchanged(start):
            raise forms.ValidationError(f"The start time cannot be more than {MAX_BACKDATE_DAYS} days ago.")
        return start

    def _overlapping_session(self, start, end):
        """Another of this member's activities (finished, or still running) that overlaps [start, end)."""
        others = ActivitySession.objects.filter(user=self.user)
        if self.instance.pk:
            others = others.exclude(pk=self.instance.pk)
        return (
            others.filter(
                Q(status=SessionStatus.COMPLETED, start_time__lt=end, end_time__gt=start)
                | Q(status=SessionStatus.IN_PROGRESS, start_time__lt=end)
            )
            .order_by("start_time")
            .first()
        )

    def clean(self):
        cleaned = super().clean()
        start, minutes = cleaned.get("start_time"), cleaned.get("duration_minutes")
        activity_type, distance = cleaned.get("activity_type"), cleaned.get("distance_km")
        if start and minutes:
            end = start + timedelta(minutes=minutes)
            if end > timezone.now():
                self.add_error("duration_minutes", "The activity must have already finished. Shorten the duration or move the start time earlier.")
            else:
                if activity_type and distance:
                    try:
                        _check_distance_vs_duration(activity_type, distance, minutes * 60)
                    except forms.ValidationError as exc:
                        self.add_error("distance_km", exc)
                clash = self._overlapping_session(start, end)  # no duplicate / conflicting records
                if clash:
                    when = timezone.localtime(clash.start_time).strftime("%b %d, %I:%M %p")
                    self.add_error(
                        "start_time",
                        f"This overlaps your {clash.activity_type.lower()} activity that started {when}. "
                        "Activities cannot overlap in time, so check the start time and duration (or edit the existing one).",
                    )
        return cleaned

    def save(self, commit=True):
        session = super().save(commit=False)
        minutes = self.cleaned_data["duration_minutes"]
        session.status = SessionStatus.COMPLETED
        session.apply_results(
            distance_km=self.cleaned_data["distance_km"],
            duration_seconds=minutes * 60,
            end_time=session.start_time + timedelta(minutes=minutes),
        )
        if commit:
            session.save()
        return session


class FinishSessionForm(forms.Form):
    """Finish step of the live tracker. Distance is pre-filled from GPS but can be corrected."""

    distance_km = forms.DecimalField(
        label="Distance (km)",
        min_value=Decimal("0.01"),
        max_value=MAX_DISTANCE_KM,
        max_digits=6,
        decimal_places=2,
        widget=forms.NumberInput(attrs={**TEXT, "step": "0.01", "inputmode": "decimal"}),
        error_messages={"required": "Enter the distance you covered (GPS fills this in automatically)."},
    )
    notes = forms.CharField(max_length=255, required=False, widget=forms.TextInput(attrs={**TEXT, "placeholder": "Optional"}))

    def __init__(self, *args, session, **kwargs):
        super().__init__(*args, **kwargs)
        self.session = session
        self.now = timezone.now()
        raw_elapsed = max(int((self.now - session.start_time).total_seconds()), 0)
        # ISS-02: a session left running past the maximum is saved as the maximum instead of being impossible
        # to finish. The member is told, and can correct the duration with Edit.
        self.was_capped = raw_elapsed > MAX_SESSION_SECONDS
        self.elapsed = min(raw_elapsed, MAX_SESSION_SECONDS)

    def clean(self):
        cleaned = super().clean()
        if self.elapsed < MIN_SESSION_SECONDS:
            raise forms.ValidationError(
                f"Activities must last at least {MIN_SESSION_SECONDS // 60} minute to be saved. Keep going, or cancel this session."
            )
        distance = cleaned.get("distance_km")
        if distance:
            try:
                _check_distance_vs_duration(self.session.activity_type, distance, self.elapsed)
            except forms.ValidationError as exc:
                self.add_error("distance_km", exc)
        return cleaned

    def save(self):
        session = self.session
        session.status = SessionStatus.COMPLETED
        if self.cleaned_data.get("notes"):
            session.notes = self.cleaned_data["notes"]
        end_time = session.start_time + timedelta(seconds=self.elapsed) if self.was_capped else self.now
        session.apply_results(
            distance_km=self.cleaned_data["distance_km"], duration_seconds=self.elapsed, end_time=end_time
        )
        session.save()
        return session
