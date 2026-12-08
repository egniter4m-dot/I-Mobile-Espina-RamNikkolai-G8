"""Pure helper functions for the GPS Activity Tracker (no database access)."""
from decimal import ROUND_HALF_UP, Decimal
from math import asin, cos, radians, sin, sqrt

EARTH_RADIUS_KM = 6371.0088


def haversine_km(lat1, lon1, lat2, lon2):
    """Great-circle distance in km between two latitude/longitude points."""
    lat1, lon1, lat2, lon2 = map(lambda v: radians(float(v)), (lat1, lon1, lat2, lon2))
    a = sin((lat2 - lat1) / 2) ** 2 + cos(lat1) * cos(lat2) * sin((lon2 - lon1) / 2) ** 2
    return 2 * EARTH_RADIUS_KM * asin(sqrt(a))


def movement_threshold_m(accuracy_m, min_spacing_m):
    """Smallest movement (metres) that counts as real. A GPS fix is only trustworthy to within its
    reported accuracy, so shifts smaller than half that radius (or the fixed minimum) are noise (ISS-05)."""
    return max(float(min_spacing_m), float(accuracy_m or 0) / 2)


def route_distance_km(points):
    """Total distance over an ordered iterable of (lat, lon) pairs, as a 2-decimal Decimal."""
    total, previous = 0.0, None
    for lat, lon in points:
        if previous is not None:
            total += haversine_km(previous[0], previous[1], lat, lon)
        previous = (lat, lon)
    return Decimal(str(total)).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)


def format_duration(seconds):
    """3725 -> '1h 02m 05s', 125 -> '2m 05s'."""
    seconds = int(seconds or 0)
    hours, rest = divmod(seconds, 3600)
    minutes, secs = divmod(rest, 60)
    if hours:
        return f"{hours}h {minutes:02d}m {secs:02d}s"
    return f"{minutes}m {secs:02d}s"
