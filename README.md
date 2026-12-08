# I'Mobile - Phase 4 (Deployed: GPS Activity Tracker + Account features)

I'Mobile is an integrated well-being system for tracking outdoor exercise, calories, weight and an automated health plan.
Stack: Django + PostgreSQL (Supabase/Neon), gunicorn + WhiteNoise on Render, Tailwind via CDN. No SQLite.

- **Phase 1 (Standard features):** registration, login/logout, role-based dashboards, user profile with automatic health plan.
- **Phase 2 (Core feature):** **GPS Activity Tracker** - members record walking, jogging and hiking sessions, with the route captured from the browser's GPS.
- **Phase 3 (Hardening, no new features):** PD2 issues fixed, server-side validation and error handling, access control, data integrity and automated tests (see *Hardening (PD3)* below).
- **Phase 4 (Deployment + Final SDD):** production settings, deployment on Render with a hosted PostgreSQL database over HTTPS (see *Deployment (PD4)* below).

## Live Deployment Link

**https://i-mobile-espina-ramnikkolai-g8.onrender.com**

Hosted on Render (free Web Service), database on hosted PostgreSQL. The free plan sleeps when idle, so the first load can take about a minute.
Final SDD: `docs/I-Mobile-Espina-RamNikkolai-G8-SDD.pdf`

## Test Accounts per Role

| Role   | Username    | Email                     | Password     |
| ------ | ----------- | ------------------------- | ------------ |
| Member | 24-4749-939 | ram.espina@example.com    | ChangeMe123! |
| Admin  | admin_demo  | admin@imobile.example.com | ChangeMe123! |

Log in with the username or the email. These are demo passwords only. The Member account already has sample activities
(one with a GPS route) so the core feature can be seen immediately. Both accounts and the sample data are created by
`build.sh` on every deploy (`seed_test_user` and `seed_activities`, both safe to repeat).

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
- Start time cannot be in the future or more than 365 days ago, and a manually logged activity must already have finished.
- Activities of the same member cannot overlap in time (this also blocks accidental duplicate submissions). Back-to-back activities are fine.
- GPS points are validated (latitude -90..90, longitude -180..180), accepted only for the owner's In_Progress session, capped at 5000 per session.
- Calories = MET x weight (kg) x hours (Walking 3.5, Hiking 6.0, Jogging 7.0). Steps are estimated at 1312 per km.
- Clear success and error messages are shown for every action.

**Integration with the Account Feature**

- Every page requires login. Member pages use `member_required`, admin pages use `admin_required` (checked inside the view, not just hidden in templates).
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
cp .env.example .env              # Windows: copy .env.example .env   (then edit it, see below)
python manage.py migrate          # applies accounts + activities migrations (already included)
python manage.py seed_test_user   # test Member and Admin accounts
python manage.py seed_activities  # optional: sample activities (one with a GPS route) for the test member
python manage.py runserver
```

Open http://127.0.0.1:8000/

### Environment variables (`.env`, never committed)

| Variable | Required | Meaning |
| --- | --- | --- |
| `SECRET_KEY` | **yes** | Django secret. No fallback exists: the app refuses to start without it. Generate one: `python -c "from django.core.management.utils import get_random_secret_key as k; print(k())"` |
| `DATABASE_URL` | **yes** | Supabase / PostgreSQL connection URI (there is intentionally no SQLite fallback). |
| `DEBUG` | no (default `False`) | `True` only on your own machine. With `False`, the custom `404.html` / `500.html` pages are shown instead of Django's debug page. |
| `ALLOWED_HOSTS` | no | Comma-separated hosts (default `localhost,127.0.0.1`). Required for a deployed site, e.g. `.onrender.com,localhost,127.0.0.1`. Render's own hostname is also added automatically. |
| `CSRF_TRUSTED_ORIGINS` | no | Comma-separated. The `https://` scheme is added if you leave it out, and a leading dot becomes a wildcard: `.onrender.com` -> `https://*.onrender.com`. |
| `USE_HTTPS` | no (default `False`) | `True` on a deployed HTTPS site: secure cookies, HTTP-to-HTTPS redirect, HSTS. Browsers only allow GPS over HTTPS, so this is what resolves PD2 ISS-03. |
| `BEHIND_PROXY` | no (default `False`) | `True` only if a proxy/host terminates TLS and sends `X-Forwarded-Proto`. |
| `DB_SSL_REQUIRE` | no (default `True`) | Set `False` for a local PostgreSQL without SSL. |

GPS note: browsers only allow location access on `localhost`/`127.0.0.1` or HTTPS. Allow the location prompt when you press
"Turn on GPS tracking". If GPS is blocked, type the distance in before finishing.

### Run the tests

```
python manage.py test
```

Run one area only:

```
python manage.py test activities.tests.SecurityTests        # one class
python manage.py test accounts                              # standard features (registration, login, profile)
python manage.py test activities.tests.Pd2IssueRegressionTests.test_iss02_session_running_over_12_hours_can_be_finished_and_is_capped
```

Tests use your `DATABASE_URL` (Django creates and drops a separate `test_...` database on the same server, so the database
user in `DATABASE_URL` must be allowed to create databases; if you see a permission error, use a role that can). `DEBUG` is forced off while testing, so
the custom error pages are what the tests see. All tests must pass: the output ends with `OK`.

Test files: `activities/tests.py` (core feature + hardening), `activities/test_dashboards.py`, `accounts/tests.py`.

## Deployment (PD4)

Production setup: **Render** Web Service (free) running `gunicorn`, static files served by **WhiteNoise**, database on hosted
**PostgreSQL** (Supabase or Neon, SSL required). Deployed from the `main` branch.

### Steps followed

1. **Create the hosted database.** Supabase: new project, then *Project Settings > Database > Connection string > URI* (session pooler).
   Neon: new project, copy the connection string. Keep it private, it contains the password.
2. **Merge the work.** Work branches (`deploy/production-settings`, `deploy/docs-and-readme`) -> Pull Request into `develop` -> Pull Request from `develop` into `main`.
3. **Create the Web Service on Render.** *New + > Web Service*, connect the GitHub repository, then set:
   - Branch: `main`  |  Runtime: Python 3  |  Instance type: Free
   - Build Command: `./build.sh`  (installs requirements, `collectstatic`, `migrate`, seeds the demo accounts and sample activities)
   - Start Command: `gunicorn config.wsgi:application --bind 0.0.0.0:$PORT`
   (A `render.yaml` Blueprint with the same values is included; either way works.)
4. **Add the environment variables** (Render > service > *Environment*). Nothing secret is stored in the code:

   | Key | Value |
   | --- | --- |
   | `SECRET_KEY` | a long random string (generate with the command in the table above) |
   | `DATABASE_URL` | the PostgreSQL connection URI from step 1 |
   | `DEBUG` | `False` |
   | `ALLOWED_HOSTS` | `.onrender.com,localhost,127.0.0.1` |
   | `CSRF_TRUSTED_ORIGINS` | `https://<your-service>.onrender.com` (or `.onrender.com`) |
   | `USE_HTTPS` | `True` |
   | `BEHIND_PROXY` | `True` (Render terminates TLS and sends `X-Forwarded-Proto`) |
   | `PYTHON_VERSION` | `3.12.8` |

5. **Deploy** (*Create Web Service* or *Manual Deploy > Deploy latest commit*). Wait for the log to show `Your service is live`.
6. **Paste the live URL** into *Live Deployment Link* above and into the SDD cover page.
7. **Verify** in a private window: HTTPS padlock, log in as Member and Admin, start an activity (GPS prompt appears), open a bad URL such as `/nope/` to see the custom 404 page.

Production behaviour: `DEBUG=False`; static files compressed and served by WhiteNoise after `collectstatic`; secure cookies, HTTP-to-HTTPS
redirect and HSTS when `USE_HTTPS=True`; all migrations applied by `build.sh`. Re-running `build.sh` is safe (the seed commands are idempotent;
`seed_test_user` resets the demo passwords to the values above).

## Hardening (PD3)

No new features were added; the existing features were made reliable, secure and tested.

| Area | What was done | Where |
| --- | --- | --- |
| PD2 issues | ISS-01 weak-accuracy GPS fixes, ISS-02 sessions over 12 h, ISS-05 GPS jitter fixed; ISS-03 (HTTPS) and ISS-04 (real map) mitigated, see below | `activities/views.py`, `activities/forms.py`, `templates/activities/detail.html` |
| Validation | Server-side `clean()` / `clean_<field>()` on every form; overlap, back-dating and distance-vs-time rules | `activities/forms.py`, `accounts/forms.py` |
| Error handling | Custom `404.html`, standalone `500.html`, friendly CSRF-failure page; `get_object_or_404` on every lookup; messages on every action | `templates/`, views |
| Access control | `@login_required` / role decorators on every view; ownership filter on every record lookup (other members' ids give 404); read pages GET-only, form pages GET/POST-only, state changes POST-only | `accounts/decorators.py`, views |
| Integrity | DB CHECK / UNIQUE constraints, explicit `on_delete`, `transaction.atomic()` + `SELECT ... FOR UPDATE` on state changes, Post/Redirect/Get, `select_related`, delete confirmation page | `activities/models.py`, migrations `0002`, views |
| Secrets | `SECRET_KEY` / `DEBUG` / HTTPS switches only from `.env`; `.env` is in `.gitignore` | `config/settings.py` |

Try the error pages locally: set `DEBUG=False` in `.env`, restart, then open `http://127.0.0.1:8000/activities/999999/`.

### Known limitations (still open)

- **ISS-03** Browsers block GPS on plain HTTP outside localhost. **Closed in PD4:** the deployed site is served over HTTPS (Render), so GPS works from any browser.
- **ISS-04** The route preview is a simple line drawing (it now updates live); a real interactive map is not implemented (Future Work).

### Future Work (not built)

Meal Logger / calorie intake tracking, Weight Log screen (weight history is stored and shown in the profile data, but there is no dedicated UI), and an interactive map for routes.

## Routes

Account: `/register/` `/login/` `/logout/` (POST) `/dashboard/` `/dashboard/member/` `/dashboard/admin/` `/profile/`

Activities: `/activities/` `/activities/start/` `/activities/log/` `/activities/manage/` (admin)
`/activities/<id>/` `/activities/<id>/point/` (POST, JSON) `/activities/<id>/finish/` (POST) `/activities/<id>/cancel/` (POST)
`/activities/<id>/edit/` `/activities/<id>/delete/`

## Git workflow

`main` (stable only) <- `develop` (integration) <- work branches, merged by Pull Request. Nobody commits directly to `main`;
merged branches are kept. Deployment work uses `deploy/<task>`, bug fixes use `fix/<issue>`. PD4 branches:

| Branch | Purpose |
| --- | --- |
| `deploy/production-settings` | WhiteNoise, gunicorn, static files, host/CSRF origin handling, `build.sh`, `render.yaml` |
| `deploy/docs-and-readme` | README (deployment link, test accounts, deployment steps) |

PD3 branches:

| Branch | Purpose |
| --- | --- |
| `fix/iss-01-05-gps-accuracy-and-jitter` | PD2 ISS-01, ISS-05 |
| `fix/iss-02-03-04-stale-session-and-live-route` | PD2 ISS-02, ISS-03 (mitigation), ISS-04 (live preview) |
| `hardening/validation-and-errors` | error pages, validation and business rules |
| `hardening/access-control-and-integrity` | locks, method limits, DB constraints, settings |
| `test/core-feature-tests` | automated tests, README |
