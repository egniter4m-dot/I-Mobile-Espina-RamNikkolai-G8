"""Tests for the standard features: registration, login/logout, profile (PD3 hardening)."""
from datetime import date, timedelta
from decimal import Decimal

from django.db import IntegrityError, transaction
from django.test import TestCase, override_settings
from django.urls import reverse
from django.utils import timezone

from accounts.models import HealthPlan, User, WeightLog
from activities.tests import make_user

FAST_HASHER = override_settings(PASSWORD_HASHERS=["django.contrib.auth.hashers.MD5PasswordHasher"])
PASSWORD = "Str0ng!Passw0rd#9"


def registration_data(**over):
    data = {
        "username": "newmember", "email": "new@example.com", "full_name": "New Member", "date_of_birth": "2000-01-01",
        "gender": "Female", "height_cm": "165", "current_weight": "60", "fitness_goal": "Maintain Weight",
        "password1": PASSWORD, "password2": PASSWORD,
    }
    data.update(over)
    return data


@FAST_HASHER
class RegistrationTests(TestCase):
    def test_valid_registration_creates_member_weight_log_and_plan_then_redirects_to_login(self):
        r = self.client.post(reverse("register"), registration_data())
        self.assertRedirects(r, reverse("login"))
        user = User.objects.get(username="newmember")
        self.assertEqual(user.role, "MEMBER")
        self.assertEqual(WeightLog.objects.filter(user=user).count(), 1)
        self.assertEqual(HealthPlan.objects.filter(user=user, is_active=True).count(), 1)

    def test_password_is_stored_hashed_never_in_plain_text(self):
        self.client.post(reverse("register"), registration_data())
        user = User.objects.get(username="newmember")
        self.assertNotEqual(user.password, PASSWORD)
        self.assertNotIn(PASSWORD, user.password)
        self.assertTrue(user.check_password(PASSWORD))

    def test_self_registration_can_never_create_an_admin(self):
        self.client.post(reverse("register"), registration_data(role="ADMIN", is_staff="on", is_superuser="on"))
        user = User.objects.get(username="newmember")
        self.assertEqual((user.role, user.is_staff, user.is_superuser), ("MEMBER", False, False))

    def test_invalid_registrations_show_errors_and_create_nothing(self):
        make_user("taken")  # taken@example.com
        bad = {
            "duplicate email (any case)": registration_data(email="TAKEN@example.com"),
            "duplicate username (any case)": registration_data(username="TAKEN"),
            "password mismatch": registration_data(password2="different"),
            "common password": registration_data(password1="password123", password2="password123"),
            "all-numeric password": registration_data(password1="83749202845", password2="83749202845"),
            "under 13": registration_data(date_of_birth=str(date.today() - timedelta(days=365 * 10))),
            "future birth date": registration_data(date_of_birth=str(date.today() + timedelta(days=30))),
            "age over 120": registration_data(date_of_birth="1850-01-01"),
            "weight too low": registration_data(current_weight="10"),
            "weight too high": registration_data(current_weight="900"),
            "height too low": registration_data(height_cm="20"),
            "bad gender": registration_data(gender="Robot"),
            "bad goal": registration_data(fitness_goal="Bulk Up"),
            "name without letters": registration_data(full_name="12345 ###"),
            "missing email": registration_data(email=""),
            "username with spaces": registration_data(username="bad name"),
        }
        before = User.objects.count()
        for label, data in bad.items():
            r = self.client.post(reverse("register"), data)
            self.assertEqual(r.status_code, 200, label)
            self.assertTrue(r.context["form"].errors, label)
        self.assertEqual(User.objects.count(), before)

    def test_full_name_whitespace_is_normalised(self):
        self.client.post(reverse("register"), registration_data(full_name="   Ana    Maria   Cruz "))
        self.assertEqual(User.objects.get(username="newmember").full_name, "Ana Maria Cruz")

    def test_logged_in_users_are_redirected_away_from_registration(self):
        self.client.force_login(make_user("someone"))
        self.assertRedirects(self.client.get(reverse("register")), reverse("dashboard"), fetch_redirect_response=False)

    def test_registration_page_rejects_unsupported_methods(self):
        self.assertEqual(self.client.put(reverse("register")).status_code, 405)

    def test_database_enforces_unique_email_and_biometric_ranges(self):
        make_user("a")
        with self.assertRaises(IntegrityError), transaction.atomic():
            make_user("b").__class__.objects.filter(username="b").update(email="a@example.com")
        with self.assertRaises(IntegrityError), transaction.atomic():
            User.objects.filter(username="a").update(current_weight=Decimal("5"))


@FAST_HASHER
class LoginLogoutTests(TestCase):
    def setUp(self):
        self.member = make_user("member1")
        self.admin = make_user("admin1", role="ADMIN")

    def test_login_with_username_or_email_goes_to_the_role_dashboard(self):
        for who, dest in ((self.member, "member_dashboard"), (self.admin, "admin_dashboard")):
            for identifier in (who.username, who.email, who.email.upper()):
                self.client.logout()
                r = self.client.post(reverse("login"), {"username": identifier, "password": "pw12345!!"})
                self.assertRedirects(r, reverse(dest), msg_prefix=identifier)

    def test_wrong_credentials_show_an_error_and_do_not_log_in(self):
        for creds in (("member1", "wrong"), ("nobody", "pw12345!!"), ("", ""), ("member1", "")):
            r = self.client.post(reverse("login"), {"username": creds[0], "password": creds[1]})
            self.assertEqual(r.status_code, 200, creds)
            self.assertNotIn("_auth_user_id", self.client.session, creds)
        self.assertContains(self.client.post(reverse("login"), {"username": "member1", "password": "wrong"}), "Invalid username/email or password")

    def test_inactive_account_cannot_log_in(self):
        User.objects.filter(pk=self.member.pk).update(is_active=False)
        self.client.post(reverse("login"), {"username": "member1", "password": "pw12345!!"})
        self.assertNotIn("_auth_user_id", self.client.session)

    def test_login_next_parameter_cannot_redirect_to_another_site(self):
        r = self.client.post(reverse("login") + "?next=https://evil.example/steal", {"username": "member1", "password": "pw12345!!"})
        self.assertRedirects(r, reverse("member_dashboard"))

    def test_logout_requires_post_and_ends_the_session(self):
        self.client.force_login(self.member)
        self.assertEqual(self.client.get(reverse("logout")).status_code, 405)
        self.assertRedirects(self.client.post(reverse("logout")), reverse("login"))
        self.assertRedirects(self.client.get(reverse("member_dashboard")), f"{reverse('login')}?next={reverse('member_dashboard')}")


@FAST_HASHER
class ProfileTests(TestCase):
    def setUp(self):
        self.user = make_user("member1")
        self.client.force_login(self.user)

    def payload(self, **over):
        data = {"full_name": "User member1", "email": "member1@example.com", "date_of_birth": "2000-01-01", "gender": "Male",
                "height_cm": "170", "current_weight": "70", "fitness_goal": "Weight Loss"}
        data.update(over)
        return data

    def test_valid_update_redirects_logs_weight_and_regenerates_exactly_one_active_plan(self):
        old_plan = self.user.active_plan
        r = self.client.post(reverse("profile"), self.payload(current_weight="64.50", fitness_goal="Maintain Weight"))
        self.assertRedirects(r, reverse("profile"))
        self.user.refresh_from_db()
        self.assertEqual(self.user.current_weight, Decimal("64.50"))
        self.assertEqual(WeightLog.objects.filter(user=self.user, recorded_weight=Decimal("64.50")).count(), 1)
        self.assertEqual(HealthPlan.objects.filter(user=self.user, is_active=True).count(), 1)
        self.assertNotEqual(self.user.active_plan.pk, old_plan.pk)

    def test_changing_only_the_name_does_not_create_a_new_plan(self):
        before = HealthPlan.objects.filter(user=self.user).count()
        self.client.post(reverse("profile"), self.payload(full_name="Renamed Person"))
        self.assertEqual(HealthPlan.objects.filter(user=self.user).count(), before)

    def test_invalid_updates_show_errors_and_change_nothing(self):
        make_user("other")
        for label, data in {"weight": self.payload(current_weight="1"), "email clash": self.payload(email="OTHER@example.com"),
                            "dob": self.payload(date_of_birth="2030-01-01"), "goal": self.payload(fitness_goal="x")}.items():
            r = self.client.post(reverse("profile"), data)
            self.assertEqual(r.status_code, 200, label)
            self.assertTrue(r.context["form"].errors, label)
        self.user.refresh_from_db()
        self.assertEqual((self.user.current_weight, self.user.email), (Decimal("70.00"), "member1@example.com"))

    def test_profile_refuses_unsupported_methods_and_requires_login(self):
        for method in (self.client.put, self.client.delete, self.client.patch):
            self.assertEqual(method(reverse("profile")).status_code, 405)
        self.client.logout()
        self.assertEqual(self.client.post(reverse("profile"), self.payload(full_name="Anon")).status_code, 302)
        self.user.refresh_from_db()
        self.assertEqual(self.user.full_name, "User member1")

    def test_no_change_submission_reports_no_changes(self):
        r = self.client.post(reverse("profile"), self.payload(), follow=True)
        self.assertIn("No changes", " ".join(str(m) for m in r.context["messages"]))

    def test_database_rejects_a_second_active_plan_and_negative_distance_goal(self):
        with self.assertRaises(IntegrityError), transaction.atomic():
            HealthPlan.objects.create(user=self.user, daily_cal_limit=2000, daily_burn_goal=300, daily_dist_goal=Decimal("3"), is_active=True)
        with self.assertRaises(IntegrityError), transaction.atomic():
            HealthPlan.objects.create(user=self.user, daily_cal_limit=2000, daily_burn_goal=300, daily_dist_goal=Decimal("-1"), is_active=False)
