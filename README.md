# I'Mobile - Phase 2 (Core Feature: GPS Activity Tracker)

I'Mobile is an integrated well-being system for tracking outdoor exercise, calories, weight and an automated health plan.
Stack: Django + PostgreSQL/Supabase, Tailwind via CDN. No SQLite.

- **Phase 1 (Standard features):** registration, login/logout, role-based dashboards, user profile with automatic health plan.
- **Phase 2 (Core feature):** **GPS Activity Tracker** - members record walking, jogging and hiking sessions, with the route captured from the browser's GPS.

## Core feature: GPS Activity Tracker

A member starts an activity, turns on GPS (the browser sends a position every ~5 seconds), then finishes it. The system derives
distance, duration, estimated steps and calories burned, saves everything to PostgreSQL, and compares today's totals against the
member's health plan on their dashboard. Members who cannot use GPS can log a past activity by hand.

| Operation | Where | Who |
| --- | --- | --- |
| **Create** (live) | `/activities/start/` then finish on the activity page | Member |
| **Create** (manual) | `/activities/log/` | Member |
| **Read** | `/activities/` (history, filters, totals), `/activities/<id>/` (detail + route), dashboards | Member (own), Admin (all) |
| **Update** | `/activities/<id>/edit/` (completed sessions; calories and steps recalculated) | Member (own) |
| **Delete** | `/activities/<id>/delete/` (confirmation page, POST) | Member (own), Admin (any) |
| Admin review | `/activities/manage/` (filter by member and type) | Admin |

**Business rules and validation**

- BR-05: a member can have only **one In_Progress session**. Enforced by a partial unique constraint in the database, not only in code.
- A session must run at least 1 minute to be saved (shorter ones can be cancelled). Maximum 12 hours.
- Distance must be between 0.01 and 100 km, and must be realistic for the time (max average speed: Walking 9 km/h, Jogging 25 km/h, Hiking 10 km/h).
- Start time cannot be in the future, and a manually logged activity must already have finished.
- GPS points are validated (latitude -90..90, longitude -180..180), accepted only for the owner's In_Progress session, capped at 5000 per session.
- Calories = MET x weight (kg) x hours (Walking 3.5, Hiking 6.0, Jogging 7.0). Steps are estimated at 1312 per km.
- Clear success and error messages are shown for every action.

**Integration with the Account Feature**

- Every page requires login. Member pages use `member_required`, admin pages use `admin_required`.
- `ActivitySession.user` is a ForeignKey to the custom `User`; `GpsRoutePoint.session` is a ForeignKey to `ActivitySession` (cascade delete).
- Members only ever query their own rows. Opening another member's session id returns **404**.
- Member dashboard: today's progress against the plan's burn and distance goals, a resume banner, recent activities.
  Admin dashboard: platform-wide totals and a link to review every member's activities.

**Data model (matches the ERD)**

```
USERS 1 ──< ACTIVITY_SESSIONS 1 ──< GPS_ROUTE_POINTS
```

`activity_sessions`: user_id, activity_type, start_time, end_time, duration_seconds, distance_km, steps_estimated,
calories_burned, status (In_Progress / Completed / Cancelled), notes. `gps_route_points`: session_id, latitude, longitude, recorded_at.

## Setup

```
python -m venv venv
source venv/bin/activate          # Windows: venv\Scripts\activate
pip install -r requirements.txt
cp .env.example .env              # then paste your Supabase DATABASE_URL and a SECRET_KEY
python manage.py migrate          # applies accounts + activities migrations (already included)
python manage.py seed_test_user   # test Member and Admin accounts
python manage.py seed_activities  # optional: sample activities (one with a GPS route) for the test member
python manage.py runserver
```

Open http://127.0.0.1:8000/

GPS note: browsers only allow location access on `localhost`/`127.0.0.1` or HTTPS. Allow the location prompt when you press
"Turn on GPS tracking". If GPS is blocked, type the distance in before finishing.

### Run the tests

```
python manage.py test
```

Tests use your `DATABASE_URL` (Django creates and drops a separate `test_...` database on the same server).

## Test accounts (from `seed_test_user`)

| Role   | Username    | Password     |
| ------ | ----------- | ------------ |
| Member | 24-4749-939 | ChangeMe123! |
| Admin  | admin_demo  | ChangeMe123! |

Both can also log in with their email (ram.espina@example.com / admin@imobile.example.com).

## Routes

Account: `/register/` `/login/` `/logout/` (POST) `/dashboard/` `/dashboard/member/` `/dashboard/admin/` `/profile/`

Activities: `/activities/` `/activities/start/` `/activities/log/` `/activities/manage/` (admin)
`/activities/<id>/` `/activities/<id>/point/` (POST, JSON) `/activities/<id>/finish/` (POST) `/activities/<id>/cancel/` (POST)
`/activities/<id>/edit/` `/activities/<id>/delete/`

## Git workflow

`main` (stable) <- `develop` (integration) <- `feature/<name>` branches, merged by Pull Request. Merged feature branches are kept.
