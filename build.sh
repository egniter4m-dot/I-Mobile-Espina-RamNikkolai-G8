#!/usr/bin/env bash
# Render build script. Exit on the first error so a broken build never goes live.
set -o errexit

pip install --upgrade pip
pip install -r requirements.txt

python manage.py collectstatic --noinput
python manage.py migrate --noinput

# Demo data for graders: one Admin, one Member and sample activities. Both commands are idempotent
# (safe on every deploy). The free Render plan has no shell, so this is the only place to run them.
python manage.py seed_test_user
python manage.py seed_activities
