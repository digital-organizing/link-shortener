"""The second step of the login (shortener/mfa.py)."""

import os
import subprocess
import sys
import time

from django.conf import settings
from django.contrib.auth.models import Group, Permission, User
from django.test import SimpleTestCase, TestCase, override_settings
from django.urls import reverse
from django_otp.oath import totp
from django_otp.plugins.otp_totp.models import TOTPDevice

from api.models import UserAPIKey
from shortener import mfa
from shortener.models import Domain, Link

PASSWORD = "a-library-with-seven-windows"
ADMIN = "/admin/"
LOGIN = "/admin/login/"
VERIFY = "/admin/login/code/"
SETUP = "/admin/mfa/"
API = "/api/v1/links/"
LINKS = "/admin/shortener/link/"


def code_for(device):
    value = totp(device.bin_key, step=device.step, t0=device.t0, digits=device.digits)
    return f"{value:06d}"


def allow_next_code(device):
    """A wrong code blocks an immediate retry, a right one its reuse."""
    TOTPDevice.objects.filter(pk=device.pk).update(
        throttling_failure_timestamp=None, throttling_failure_count=0, last_t=-1
    )


@override_settings(MFA_REQUIRED=False)
class MfaTestCase(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.root = User.objects.create_superuser("root", password=PASSWORD)
        cls.editor = User.objects.create_user(
            "editor", password=PASSWORD, is_staff=True
        )

    def password_step(self, destination=""):
        return self.client.post(
            LOGIN, {"username": "root", "password": PASSWORD, "next": destination}
        )

    def add_device(self, user=None):
        return TOTPDevice.objects.create(
            user=user or self.root, name="App", confirmed=True
        )

    def assert_redirect(self, response, path):
        self.assertRedirects(response, path, fetch_redirect_response=False)

    def assert_logged_in(self, expected=True):
        self.assertEqual("_auth_user_id" in self.client.session, expected)


class OptionalTests(MfaTestCase):
    def test_password_is_enough_without_a_confirmed_authenticator(self):
        TOTPDevice.objects.create(user=self.root, name="unfinished", confirmed=False)
        self.assert_redirect(self.password_step(), ADMIN)
        self.assert_logged_in()

    def test_login_asks_for_the_code(self):
        device = self.add_device()
        self.assert_redirect(self.password_step(LINKS), VERIFY)
        self.assert_logged_in(False)
        self.assertContains(self.client.get(VERIFY), "authenticator app")

        self.assertContains(self.client.post(VERIFY, {"code": "000000"}), "not right")
        # Right after a wrong code not even the right one counts.
        blocked = self.client.post(VERIFY, {"code": code_for(device)})
        self.assertContains(blocked, "Too many wrong codes")
        self.assert_logged_in(False)

        allow_next_code(device)
        right = self.client.post(VERIFY, {"code": code_for(device)})
        self.assert_redirect(right, LINKS)
        self.assert_logged_in()

    def test_code_step_needs_a_fresh_password_step(self):
        device = self.add_device()
        self.assert_redirect(self.client.get(VERIFY), LOGIN)

        def expire():
            session = self.client.session
            session[mfa.PENDING_KEY]["at"] = time.time() - mfa.PENDING_SECONDS - 1
            session.save()

        def block_the_user():
            User.objects.update(is_active=False)

        def change_the_password():
            self.root.set_password("extra-gloves-in-the-backpack")
            self.root.save()

        for change in (expire, block_the_user, change_the_password):
            with self.subTest(change.__name__):
                self.assert_redirect(self.password_step(), VERIFY)
                change()
                self.assert_redirect(
                    self.client.post(VERIFY, {"code": code_for(device)}), LOGIN
                )
                self.assert_logged_in(False)
                User.objects.update(is_active=True)

    def test_redirect_after_the_code_stays_on_the_site(self):
        device = self.add_device()
        self.password_step("https://evil.example.org/")
        self.assert_redirect(
            self.client.post(VERIFY, {"code": code_for(device)}), ADMIN
        )

    def test_setup_confirms_the_authenticator_with_a_code(self):
        self.client.force_login(self.root)
        self.assertContains(self.client.get(ADMIN), f'href="{SETUP}"')
        self.assertContains(self.client.get(SETUP), "<svg")
        self.client.get(
            SETUP
        )  # a reload keeps the key that is perhaps already in the app
        device = TOTPDevice.objects.get(user=self.root)
        self.client.post(SETUP, {"code": "000000"})
        self.assertFalse(TOTPDevice.objects.get().confirmed)

        allow_next_code(device)
        self.client.post(SETUP, {"code": code_for(device)})
        self.client.logout()
        self.assert_redirect(self.password_step(), VERIFY)

    def test_turning_off_needs_a_current_code(self):
        device = self.add_device()
        self.client.force_login(self.root)
        self.client.post(SETUP, {"code": "000000"})
        self.assertTrue(TOTPDevice.objects.exists())
        allow_next_code(device)
        self.client.post(SETUP, {"code": code_for(device)})
        self.assertFalse(TOTPDevice.objects.exists())


class DeviceAdminTests(MfaTestCase):
    def setUp(self):
        self.device = self.add_device(self.editor)

    def url(self, page):
        args = [] if page == "changelist" else [self.device.pk]
        return reverse(f"admin:otp_totp_totpdevice_{page}", args=args)

    def test_superuser_removes_a_lost_authenticator_without_seeing_its_key(self):
        self.client.force_login(self.root)
        for page in ("changelist", "change"):
            response = self.client.get(self.url(page))
            self.assertContains(response, "editor")
            self.assertNotContains(response, self.device.key)
            self.assertNotContains(response, mfa.secret_text(self.device))
        for page in ("config", "qrcode"):
            self.assertEqual(self.client.get(self.url(page)).status_code, 403)
        self.client.post(self.url("delete"), {"post": "yes"})
        self.assertFalse(TOTPDevice.objects.exists())

    def test_other_staff_cannot_remove_authenticators(self):
        self.editor.user_permissions.add(
            *Permission.objects.filter(content_type__app_label="otp_totp")
        )
        self.client.force_login(self.editor)
        self.assertEqual(self.client.get(self.url("changelist")).status_code, 403)
        self.client.post(self.url("delete"), {"post": "yes"})
        self.assertTrue(TOTPDevice.objects.exists())


@override_settings(MFA_REQUIRED=True)
class RequiredTests(MfaTestCase):
    def test_without_an_authenticator_only_the_setup_is_open(self):
        self.password_step()
        for path in (ADMIN, "/admin/auth/user/", LINKS):
            with self.subTest(path):
                self.assert_redirect(self.client.get(path), SETUP)
        delete = reverse("admin:auth_user_delete", args=[self.editor.pk])
        self.assert_redirect(self.client.post(delete, {"post": "yes"}), SETUP)
        self.assertTrue(User.objects.filter(pk=self.editor.pk).exists())
        self.assertEqual(self.client.get(API).status_code, 403)

        self.assertContains(self.client.get(SETUP), "required for all accounts")
        device = TOTPDevice.objects.get(user=self.root)
        self.client.post(SETUP, {"code": code_for(device)})
        self.assertEqual(self.client.get(ADMIN).status_code, 200)
        self.assertEqual(self.client.get(API).status_code, 200)

        # Turning it off is not offered, nor does a hand-made request do it.
        self.assertNotContains(self.client.get(SETUP), 'id="mfa-disable"')
        allow_next_code(device)
        self.client.post(SETUP, {"code": code_for(device)})
        self.assertTrue(TOTPDevice.objects.filter(pk=device.pk).exists())

    def test_old_session_must_log_in_again(self):
        self.add_device()
        for path in (ADMIN, SETUP):
            with self.subTest(path):
                self.client.force_login(self.root)
                self.assertEqual(self.client.get(API).status_code, 403)
                self.assert_redirect(self.client.get(path), f"{LOGIN}?next={path}")
                self.assert_logged_in(False)

    def test_script_request_gets_403_instead_of_a_login_page(self):
        self.client.force_login(self.root)
        response = self.client.get(LINKS, headers={"Accept": "application/json"})
        self.assertEqual(response.status_code, 403)
        self.assertIn("error", response.json())

    def test_logout_stays_open(self):
        self.client.force_login(self.root)
        self.client.post("/admin/logout/")
        self.assert_logged_in(False)

    def test_api_keys_and_short_links_are_not_affected(self):
        group = Group.objects.create(name="team")
        domain = Domain.objects.create(domain_name="testserver")
        for slug, target in (
            ("page", "https://example.com/"),
            # Not to be mistaken for our own login.
            ("login", "https://example.com/admin/login/"),
        ):
            Link.objects.create(
                slug=slug, target=target, domain=domain, group=group, custom_tags=False
            )
        _, key = UserAPIKey.objects.create_key(name="ci", user=self.root)
        auth = {"Authorization": f"Api-Key {key}"}
        self.assertEqual(self.client.get(API).status_code, 401)

        for session in ("none", "without the second step"):
            with self.subTest(session=session):
                self.assertEqual(self.client.get(API, headers=auth).status_code, 200)
                for slug in ("page", "login"):
                    response = self.client.get(f"/{slug}/")
                    self.assertEqual(
                        response["Location"], Link.objects.get(slug=slug).target
                    )
                self.assertEqual(self.client.get("/page/count/").status_code, 200)
            self.client.force_login(self.root)


class ErrorLogTests(SimpleTestCase):
    SCRIPT = """
import django
django.setup()
from django.core.handlers.exception import response_for_exception
from django.test import RequestFactory
try:
    raise RuntimeError("broken page")
except RuntimeError as error:
    response_for_exception(RequestFactory().get("/broken"), error)
"""

    def test_errors_reach_the_console_once(self):
        """In a process of its own: the test runner changes DEBUG and logging."""
        for debug in ("0", "1"):
            with self.subTest(debug=debug):
                result = subprocess.run(
                    [sys.executable, "-c", self.SCRIPT],
                    cwd=settings.BASE_DIR,
                    env={
                        **os.environ,
                        "DJANGO_SETTINGS_MODULE": "settings",
                        "SECRET_KEY": "made-up",
                        "DEBUG": debug,
                    },
                    capture_output=True,
                    text=True,
                    check=True,
                )
                message = "RuntimeError: broken page"
                self.assertEqual(result.stderr.count(message), 1, result.stderr)
