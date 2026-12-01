from datetime import timedelta
from decimal import Decimal

from django.core.management.base import BaseCommand, CommandError
from django.db import transaction
from django.utils import timezone

from accounts.models import Role, User
from activities.models import ActivitySession, GpsRoutePoint, SessionStatus

# (days ago, hour, type, minutes, km, note)
SAMPLES = [
    (0, 6, "Jogging", 30, "4.20", "Morning run"),
    (1, 17, "Walking", 45, "3.10", "After class"),
    (3, 7, "Hiking", 95, "7.50", "Trail with friends"),
    (5, 18, "Walking", 40, "2.90", ""),
]
# A short loop (~0.5 km) so the route preview has something to draw
ROUTE = [(10.31000000, 123.89000000), (10.31120000, 123.89080000), (10.31260000, 123.89110000), (10.31380000, 123.89030000), (10.31300000, 123.88920000)]


class Command(BaseCommand):
    help = "Adds sample completed activities for the seeded member (run seed_test_user first). Safe to run repeatedly."

    @transaction.atomic
    def handle(self, *args, **options):
        member = User.objects.filter(role=Role.MEMBER).order_by("id").first()
        if not member:
            raise CommandError("No member found. Run `python manage.py seed_test_user` first.")
        if member.activity_sessions.filter(notes__in=[s[5] for s in SAMPLES if s[5]]).exists():
            self.stdout.write("Sample activities already exist; nothing to do.")
            return
        now = timezone.now()
        for days, hour, kind, minutes, km, note in SAMPLES:
            start = (now - timedelta(days=days)).replace(hour=hour, minute=0, second=0, microsecond=0)
            if start + timedelta(minutes=minutes) > now:
                start -= timedelta(days=1)
            session = ActivitySession(user=member, activity_type=kind, start_time=start, notes=note, status=SessionStatus.COMPLETED)
            session.apply_results(distance_km=Decimal(km), duration_seconds=minutes * 60, end_time=start + timedelta(minutes=minutes))
            session.save()
            if note == "Morning run":
                for i, (lat, lon) in enumerate(ROUTE):
                    GpsRoutePoint.objects.create(session=session, latitude=lat, longitude=lon, recorded_at=start + timedelta(minutes=i * 6))
        self.stdout.write(self.style.SUCCESS(f"Added {len(SAMPLES)} sample activities for {member.username}."))
