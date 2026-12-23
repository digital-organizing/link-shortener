"""Root URL configuration.

Note the ordering: everything that is not `admin/` or `api/` falls through to
the shortener, whose `<slug:slug>/` pattern matches any single path segment.
"""

from django.conf import settings
from django.contrib import admin
from django.urls import include, path, re_path

from shortener import mfa, views

urlpatterns = [
    # In place of the admin's own login, which only asks for the password.
    path("admin/login/", mfa.login_view),
    path("admin/login/code/", mfa.verify_view, name="mfa_verify"),
    path("admin/mfa/", mfa.setup_view, name="mfa_setup"),
    path("admin/", admin.site.urls),
    path("api/", include("api.urls")),
    # Uploaded files (preview images). The app serves them itself, in
    # production too: there are few and they are small, and it saves a web
    # server in front of the app. Must stay before the shortener's catch-all.
    re_path(
        r"^%s(?P<path>.*)$" % settings.MEDIA_URL.lstrip("/"),
        views.media,
    ),
    path("", include("shortener.urls")),
]
