"""Two-factor login with an authenticator app (TOTP), optional per user.

Without a confirmed authenticator the password logs in as before. With one,
it only leads to a second step that asks for the current code. The admin login
is the only password login; API keys and short links are not affected.

With MFA_REQUIRED, a session counts only once it passed the second step
(RequireMfaMiddleware). A superuser removes a lost authenticator in the admin
(shortener.admin.TOTPDeviceAdmin).
"""

import io
import time
from base64 import b32encode
from urllib.parse import urlsplit

import qrcode
import qrcode.image.svg
from django import forms
from django.conf import settings
from django.contrib import admin, auth, messages
from django.contrib.admin.forms import AdminAuthenticationForm
from django.contrib.auth.decorators import login_required
from django.contrib.auth.models import AnonymousUser
from django.contrib.auth.views import LoginView
from django.db import transaction
from django.http import JsonResponse
from django.shortcuts import redirect, render
from django.urls import reverse
from django.utils.crypto import constant_time_compare
from django.views.decorators.cache import never_cache
from django.views.decorators.debug import sensitive_post_parameters
from django.views.decorators.http import require_http_methods
from django_otp import login as otp_login
from django_otp.plugins.otp_totp.models import TOTPDevice
from unfold.widgets import UnfoldAdminTextInputWidget

# Who passed the password step and still owes the code.
PENDING_KEY = "mfa_pending"
PENDING_SECONDS = 5 * 60


def confirmed_device(user, *, lock=False) -> TOTPDevice | None:
    devices = TOTPDevice.objects.filter(user=user, confirmed=True)
    return (devices.select_for_update() if lock else devices).first()


class CodeForm(forms.Form):
    code = forms.CharField(
        label="Code",
        max_length=8,
        widget=UnfoldAdminTextInputWidget(
            attrs={
                "autocomplete": "one-time-code",
                "inputmode": "numeric",
                "autofocus": True,
            }
        ),
    )

    def __init__(self, data, *, device: TOTPDevice):
        super().__init__(data)
        self.device = device

    def clean_code(self) -> str:
        code = self.cleaned_data["code"].replace(" ", "")
        if not self.device.verify_is_allowed()[0]:
            raise forms.ValidationError(
                "Too many wrong codes. Wait a moment and try again."
            )
        if not self.device.verify_token(code):
            raise forms.ValidationError("This code is not right.")
        return code


class PasswordStepView(LoginView):
    """The admin's login. With an authenticator, the code step logs in."""

    def form_valid(self, form):
        user = form.get_user()
        if confirmed_device(user) is None:
            return super().form_valid(form)
        self.request.session[PENDING_KEY] = {
            "user": user.pk,
            "backend": user.backend,
            "hash": user.get_session_auth_hash(),
            "next": self.get_success_url(),
            "at": time.time(),
        }
        return redirect("mfa_verify")


@sensitive_post_parameters()
@never_cache
def login_view(request):
    """AdminSite.login with the second step."""
    site = admin.site
    index = reverse("admin:index")
    if request.method == "GET" and site.has_permission(request):
        return redirect(index)
    request.current_app = site.name
    return PasswordStepView.as_view(
        authentication_form=site.login_form or AdminAuthenticationForm,
        template_name=site.login_template or "admin/login.html",
        next_page=index,
        extra_context={
            **site.each_context(request),
            "title": "Log in",
            "subtitle": None,
            "app_path": request.get_full_path(),
            "username": request.user.get_username(),
            "next": request.GET.get("next") or request.POST.get("next") or index,
        },
    )(request)


def pending_user(pending: dict):
    """The user of the password step, unless it is too old or their access or
    password changed since."""
    if time.time() - pending["at"] > PENDING_SECONDS:
        return None
    user = auth.load_backend(pending["backend"]).get_user(pending["user"])
    if user is None or not constant_time_compare(
        pending["hash"], user.get_session_auth_hash()
    ):
        return None
    return user


@sensitive_post_parameters()
@never_cache
@require_http_methods(["GET", "POST"])
def verify_view(request):
    """The second step: the code of the user's authenticator."""
    pending = request.session.get(PENDING_KEY)
    user = pending_user(pending) if pending else None
    if user is None:
        request.session.pop(PENDING_KEY, None)
        messages.info(request, "Please log in again.")
        return redirect("admin:login")

    # Locked, so that parallel guesses count one after the other.
    with transaction.atomic():
        device = confirmed_device(user, lock=True)
        form = CodeForm(request.POST or None, device=device) if device else None
        # Without a device, a superuser removed it since the password step.
        if form is None or (request.method == "POST" and form.is_valid()):
            request.session.pop(PENDING_KEY)
            auth.login(request, user, backend=pending["backend"])
            if device is not None:
                otp_login(request, device)
            return redirect(pending["next"])
    context = admin.site.each_context(request)
    return render(
        request,
        "shortener/mfa_verify.html",
        {**context, "title": "Two-factor login", "form": form},
    )


def qr_svg(data: str) -> str:
    image = qrcode.make(data, image_factory=qrcode.image.svg.SvgPathImage, box_size=8)
    buffer = io.BytesIO()
    image.save(buffer)
    return buffer.getvalue().decode()


def secret_text(device: TOTPDevice) -> str:
    """The key in base32 as typed into an app, in groups of four."""
    key = b32encode(device.bin_key).decode().rstrip("=")
    return " ".join(key[i : i + 4] for i in range(0, len(key), 4))


@sensitive_post_parameters()
@never_cache
@login_required
@require_http_methods(["GET", "POST"])
def setup_view(request):
    """Turn the own second step on or off."""
    context = {
        **admin.site.each_context(request),
        "title": "Two-factor login",
        "required": settings.MFA_REQUIRED,
    }
    with transaction.atomic():
        device = confirmed_device(request.user, lock=True)
        if device is not None:
            context["active"] = True
            if not settings.MFA_REQUIRED:
                form = CodeForm(request.POST or None, device=device)
                if request.method == "POST" and form.is_valid():
                    TOTPDevice.objects.filter(user=request.user).delete()
                    messages.success(request, "Two-factor login is off.")
                    return redirect("mfa_setup")
                context["form"] = form
            return render(request, "shortener/mfa_setup.html", context)

        # A new authenticator counts only once a code from it was right.
        device = TOTPDevice.objects.filter(
            user=request.user, confirmed=False
        ).first() or TOTPDevice.objects.create(
            user=request.user, name="Authenticator", confirmed=False
        )
        form = CodeForm(request.POST or None, device=device)
        if request.method == "POST" and form.is_valid():
            device.confirmed = True
            device.save(update_fields=["confirmed"])
            otp_login(request, device)
            messages.success(request, "Two-factor login is on.")
            return redirect("mfa_setup")
    context |= {
        "form": form,
        "qr_svg": qr_svg(device.config_url),
        "secret": secret_text(device),
    }
    return render(request, "shortener/mfa_setup.html", context)


def wants_json(request) -> bool:
    accept = request.headers.get("Accept", "")
    return (
        request.content_type == "application/json"
        or request.headers.get("X-Requested-With") == "XMLHttpRequest"
        # A browser opening a page asks for text/html, fetch() for */*.
        or (bool(accept) and "text/html" not in accept)
    )


def is_login(location) -> bool:
    """Our own redirect to the login, not a short link to someone's login page."""
    parts = urlsplit(location)
    return not parts.netloc and parts.path == reverse("admin:login")


class RequireMfaMiddleware:
    """With MFA_REQUIRED, a session that has not passed the second step is
    treated as not logged in: public pages and tokens work as ever, everything
    else refuses it. It may only set up an authenticator and log out.
    """

    def __init__(self, get_response):
        self.get_response = get_response

    def __call__(self, request):
        user = request.user
        if not settings.MFA_REQUIRED or not user.is_authenticated or user.is_verified():
            return self.get_response(request)

        has_device = confirmed_device(user) is not None
        allowed = {reverse("admin:logout")}
        if not has_device:
            allowed.add(reverse("mfa_setup"))
        if request.path in allowed:
            return self.get_response(request)

        request.user = AnonymousUser()
        response = self.get_response(request)
        to_login = response.status_code == 302 and is_login(response["Location"])
        if response.status_code == 401 or (to_login and wants_json(request)):
            return JsonResponse({"error": "Two-factor login required."}, status=403)
        if to_login and has_device:
            # A session from before the authenticator: log in again.
            auth.logout(request)
        elif to_login:
            return redirect("mfa_setup")
        return response
