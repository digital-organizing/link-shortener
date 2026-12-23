import contextlib
import socket
import tempfile
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from unittest import mock

from django.contrib.auth.models import Group, Permission, User
from django.test import TestCase, override_settings

from shortener.metadata import fetch_url_params, parse_metadata
from shortener.models import Domain, Link, Share
from shortener.share import build_desktop_share_url, build_share_url

HTML = """
<html><head>
  <title>  A page  </title>
  <meta property="og:title" content="OG title">
  <meta property="og:description" content="OG description">
  <meta property="og:image" content="https://example.com/i.png">
  <meta property="og:video:width" content="640">
  <meta property="twitter:card" content="summary_large_image">
  <meta name="twitter:site" content="@example">
</head><body></body></html>
"""


DESKTOP_UA = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/140.0.0.0 Safari/537.36"
)
IPHONE_UA = (
    "Mozilla/5.0 (iPhone; CPU iPhone OS 18_5 like Mac OS X) AppleWebKit/605.1.15 "
    "(KHTML, like Gecko) Version/18.5 Mobile/15E148 Safari/604.1"
)


class MetadataTests(TestCase):
    def test_parses_open_graph_and_twitter_tags(self):
        result = parse_metadata(HTML)

        self.assertEqual(result["title"], "A page")
        self.assertEqual(result["og_title"], "OG title")
        self.assertEqual(result["og_description"], "OG description")
        # og:image is a URL, so it belongs on the *_url field, not the ImageField.
        self.assertEqual(result["og_image_url"], "https://example.com/i.png")
        self.assertEqual(result["og_video_width"], 640)
        self.assertEqual(result["twitter_card"], "summary_large_image")
        self.assertEqual(result["twitter_site"], "@example")
        self.assertNotIn("og_image", result)

    def test_drops_values_that_do_not_fit_the_model(self):
        html = (
            '<html><head><meta property="twitter:card" content="nonsense">'
            '<meta property="og:type" content="{}"></head></html>'.format("x" * 100)
        )
        result = parse_metadata(html)

        self.assertNotIn("twitter_card", result)
        self.assertNotIn("og_type", result)

    def test_missing_head_is_not_an_error(self):
        self.assertEqual(parse_metadata(""), {})


@contextlib.contextmanager
def local_server(pages):
    """A web server on 127.0.0.1: path -> (status, headers, body). Yields its port
    and the paths that were asked for."""
    hits = []

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):
            hits.append(self.path)
            status, headers, body = pages[self.path]
            self.send_response(status)
            for name, value in headers.items():
                self.send_header(name, value)
            self.end_headers()
            with contextlib.suppress(ConnectionError):
                self.wfile.write(body)

        def log_message(self, *args):
            pass

    with ThreadingHTTPServer(("127.0.0.1", 0), Handler) as server:
        threading.Thread(target=server.serve_forever, daemon=True).start()
        try:
            yield server.server_port, hits
        finally:
            server.shutdown()


class FetchTests(TestCase):
    PAGE = (200, {"Content-Type": "text/html"}, HTML.encode())

    def fetch(self, url):
        with self.assertLogs("shortener.metadata", "WARNING"):
            return fetch_url_params(url)

    def local_is_public(self):
        """Lets a test reach its own server; everything else stays as it is."""
        return mock.patch(
            "shortener.fetch.public_addresses", lambda host: ["127.0.0.1"]
        )

    def test_reads_a_page_behind_a_redirect(self):
        pages = {
            "/old": (302, {"Location": "/new"}, b""),
            "/new": self.PAGE,
        }
        with local_server(pages) as (port, hits), self.local_is_public():
            result = fetch_url_params(f"http://page.test:{port}/old")
        self.assertEqual(result["og_title"], "OG title")
        self.assertEqual(hits, ["/old", "/new"])

    def test_reads_umlauts_with_and_without_a_charset_header(self):
        html = '<head><meta charset="{0}"><title>Grüezi</title></head>'
        pages = {
            "/header": (
                200,
                {"Content-Type": "text/html; charset=iso-8859-1"},
                b"<title>Gr\xfcezi</title>",
            ),
            "/meta": (
                200,
                {"Content-Type": "text/html"},
                html.format("utf-8").encode(),
            ),
        }
        with local_server(pages) as (port, _hits), self.local_is_public():
            for path in pages:
                with self.subTest(path):
                    result = fetch_url_params(f"http://page.test:{port}{path}")
                    self.assertEqual(result["title"], "Grüezi")

    def test_reads_only_the_start_of_a_huge_page(self):
        body = HTML.encode() + b"x" * 5000 + b"<title>Late</title>"
        with local_server({"/": (200, {}, body)}) as (port, _hits):
            with self.local_is_public(), mock.patch("shortener.fetch.MAX_BYTES", 2000):
                result = fetch_url_params(f"http://page.test:{port}/")
        self.assertEqual(result["title"], "A page")

    def test_only_public_addresses(self):
        with local_server({"/": self.PAGE}) as (port, hits):
            for host in ("127.0.0.1", "localhost", "[::1]", "0.0.0.0"):
                with self.subTest(host):
                    self.assertEqual(self.fetch(f"http://{host}:{port}/"), {})
            # Two libraries read this host differently.
            self.assertEqual(self.fetch(f"http://127.0.0.1:{port}\\@example.com/"), {})
            self.assertEqual(hits, [])
        self.assertEqual(self.fetch("file:///etc/hostname"), {})

    def test_connects_to_the_address_it_checked(self):
        """Also when the name leads somewhere else a moment later."""
        answers = [
            [(2, 1, 6, "", ("203.0.114.1", 0))],
            [(2, 1, 6, "", ("127.0.0.1", 0))],
        ]
        with (
            mock.patch("socket.getaddrinfo", side_effect=answers),
            mock.patch("urllib3.util.connection.create_connection") as connect,
        ):
            connect.side_effect = OSError("not reached in tests")
            self.assertEqual(self.fetch("http://moving.test/"), {})
        self.assertEqual(connect.call_args.args[0], ("203.0.114.1", 80))

    def test_checks_every_redirect(self):
        real = socket.getaddrinfo

        def resolve(host, *args, **kwargs):
            if host == "public.test":
                return [(2, 1, 6, "", ("203.0.114.1", 0))]
            return real(host, *args, **kwargs)

        with local_server({"/inside": self.PAGE}) as (inside, hits):
            to_inside = {"Location": f"http://127.0.0.1:{inside}/inside"}
            with local_server({"/": (302, to_inside, b"")}) as (port, first_hits):
                connect = socket.create_connection
                with (
                    mock.patch("socket.getaddrinfo", resolve),
                    mock.patch(
                        "urllib3.util.connection.create_connection",
                        lambda address, *args, **kwargs: connect(("127.0.0.1", port)),
                    ),
                ):
                    self.assertEqual(self.fetch(f"http://public.test:{port}/"), {})
            self.assertEqual((first_hits, hits), (["/"], []))


class RedirectTests(TestCase):
    def setUp(self):
        self.group = Group.objects.create(name="team")
        self.domain = Domain.objects.create(domain_name="short.test")
        self.domain.groups.add(self.group)

    def make_link(self, **kwargs):
        kwargs.setdefault("target", "https://example.com/")
        return Link.objects.create(domain=self.domain, group=self.group, **kwargs)

    def test_renders_preview_page_when_custom_tags_are_on(self):
        link = self.make_link(slug="abc", custom_tags=True, og_title="Hi")

        response = self.client.get("/abc/", headers={"host": "short.test"})

        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "Hi")

    def test_uploaded_og_image_is_absolute(self):
        link = self.make_link(slug="abc", custom_tags=True)
        link.og_image.name = "images/pic.png"
        link.save()

        response = self.client.get("/abc/", headers={"host": "short.test"})

        self.assertContains(
            response,
            '<meta property="og:image" content="http://short.test/media/images/pic.png">',
            html=True,
        )

    def test_og_image_url_is_kept_as_is(self):
        self.make_link(
            slug="abc", custom_tags=True, og_image_url="https://cdn.test/i.png"
        )

        response = self.client.get("/abc/", headers={"host": "short.test"})

        self.assertContains(
            response,
            '<meta property="og:image" content="https://cdn.test/i.png">',
            html=True,
        )

    def test_redirects_when_custom_tags_are_off(self):
        self.make_link(slug="abc", custom_tags=False)

        response = self.client.get("/abc/", headers={"host": "short.test"})

        self.assertEqual(response.status_code, 302)
        self.assertEqual(response["Location"], "https://example.com/")

    def test_allows_non_http_schemes(self):
        self.make_link(slug="abc", custom_tags=False, target="mailto:a@example.com")

        response = self.client.get("/abc/", headers={"host": "short.test"})

        self.assertEqual(response["Location"], "mailto:a@example.com")

    def test_slug_is_matched_case_insensitively(self):
        self.make_link(slug="abc", custom_tags=False)

        response = self.client.get("/ABC/", headers={"host": "short.test"})

        self.assertEqual(response.status_code, 302)

    def test_link_is_scoped_to_its_domain(self):
        self.make_link(slug="abc")
        Domain.objects.create(domain_name="other.test")

        response = self.client.get("/abc/", headers={"host": "other.test"})

        self.assertEqual(response.status_code, 404)

    def test_view_counter_increments(self):
        link = self.make_link(slug="abc", custom_tags=False)

        self.client.get("/abc/", headers={"host": "short.test"})
        self.client.get("/abc/", headers={"host": "short.test"})

        link.refresh_from_db()
        self.assertEqual(link.views, 2)

    def test_count_endpoint_reports_views(self):
        self.make_link(slug="abc", custom_tags=False, views=7)

        response = self.client.get("/abc/count/", headers={"host": "short.test"})

        self.assertEqual(response.json(), {"count": 7})

    def test_desktop_target_for_desktop_user_agent(self):
        self.make_link(
            slug="abc", custom_tags=False, desktop_target="https://desktop.example/"
        )

        response = self.client.get(
            "/abc/", headers={"host": "short.test", "user-agent": DESKTOP_UA}
        )

        self.assertEqual(response["Location"], "https://desktop.example/")
        self.assertIn("User-Agent", response["Vary"])
        self.assertIn("Sec-CH-UA-Mobile", response["Vary"])

    def test_target_for_mobile_user_agent(self):
        self.make_link(
            slug="abc", custom_tags=False, desktop_target="https://desktop.example/"
        )

        response = self.client.get(
            "/abc/", headers={"host": "short.test", "user-agent": IPHONE_UA}
        )

        self.assertEqual(response["Location"], "https://example.com/")

    def test_client_hint_wins_over_user_agent(self):
        self.make_link(
            slug="abc", custom_tags=False, desktop_target="https://desktop.example/"
        )

        response = self.client.get(
            "/abc/",
            headers={
                "host": "short.test",
                "user-agent": DESKTOP_UA,
                "sec-ch-ua-mobile": "?1",
            },
        )

        self.assertEqual(response["Location"], "https://example.com/")

    def test_preview_page_redirects_to_desktop_target(self):
        self.make_link(slug="abc", desktop_target="https://desktop.example/")

        response = self.client.get(
            "/abc/", headers={"host": "short.test", "user-agent": DESKTOP_UA}
        )

        self.assertContains(response, 'window.location = "https://desktop.example/"')

    def test_preview_page_keeps_the_query_of_the_target(self):
        self.make_link(slug="abc", target="https://example.com/?a=1&b=2")

        response = self.client.get("/abc/", headers={"host": "short.test"})

        self.assertContains(response, r'"https://example.com/?a\u003D1\u0026b\u003D2"')

    def test_script_targets_lead_nowhere(self):
        for i, target in enumerate(
            ("javascript:alert(1)", " JavaScript:alert(1)", "java\tscript:alert(1)")
        ):
            for custom_tags in (True, False):
                with self.subTest(target, custom_tags=custom_tags):
                    slug = f"abc-{i}-{custom_tags}"
                    self.make_link(slug=slug, target=target, custom_tags=custom_tags)
                    response = self.client.get(
                        f"/{slug}/", headers={"host": "short.test"}
                    )
                    self.assertEqual(response.status_code, 400)

    def test_preview_page_still_opens_apps(self):
        self.make_link(slug="abc", target="tg://resolve?domain=example")

        response = self.client.get("/abc/", headers={"host": "short.test"})

        self.assertContains(response, "tg://resolve")

    def test_no_vary_without_desktop_target(self):
        self.make_link(slug="abc", custom_tags=False)

        response = self.client.get("/abc/", headers={"host": "short.test"})

        self.assertNotIn("Sec-CH-UA-Mobile", response.get("Vary", ""))

    def test_slug_is_stored_lowercase(self):
        link = self.make_link(slug="MiXeD")

        self.assertEqual(link.slug, "mixed")


class ShareUrlTests(TestCase):
    def test_whatsapp_puts_text_and_url_into_one_message(self):
        self.assertEqual(
            build_share_url("whatsapp", "Hallo Welt & Co", "https://example.com/?a=1"),
            "https://wa.me/?text=Hallo%20Welt%20%26%20Co%0Ahttps%3A%2F%2Fexample.com%2F%3Fa%3D1",
        )

    def test_encodes_non_ascii(self):
        self.assertEqual(
            build_share_url("whatsapp", "Grüezi 👋"),
            "https://wa.me/?text=Gr%C3%BCezi%20%F0%9F%91%8B",
        )

    def test_x_keeps_text_and_url_apart(self):
        self.assertEqual(
            build_share_url("x", "Hi", "https://example.com/"),
            "https://x.com/intent/tweet?text=Hi&url=https%3A%2F%2Fexample.com%2F",
        )

    def test_telegram_without_url_shares_the_text(self):
        self.assertEqual(
            build_share_url("telegram", "Hi there"),
            "https://t.me/share/url?url=Hi%20there",
        )

    def test_email_and_sms_encode_spaces_as_percent_20(self):
        self.assertEqual(build_share_url("email", "a b"), "mailto:?body=a%20b")
        self.assertEqual(build_share_url("sms", "a b"), "sms:?body=a%20b")

    def test_url_only_platforms_need_a_url(self):
        self.assertIsNone(build_share_url("facebook", "Hi"))
        self.assertEqual(
            build_share_url("facebook", "Hi", "https://example.com/"),
            "https://www.facebook.com/sharer/sharer.php?u=https%3A%2F%2Fexample.com%2F",
        )

    def test_whatsapp_has_a_desktop_url(self):
        self.assertEqual(
            build_desktop_share_url("whatsapp", "Hi you"),
            "https://web.whatsapp.com/send?text=Hi%20you",
        )
        self.assertIsNone(build_desktop_share_url("telegram", "Hi you"))
        self.assertIsNone(build_desktop_share_url("whatsapp", ""))

    def test_nothing_to_share(self):
        self.assertIsNone(build_share_url("whatsapp", ""))


class ShareAdminTests(TestCase):
    def setUp(self):
        self.group = Group.objects.create(name="team")
        self.domain = Domain.objects.create(domain_name="short.test")
        self.domain.groups.add(self.group)
        self.user = User.objects.create_user("editor", is_staff=True)
        self.user.groups.add(self.group)
        self.client.force_login(self.user)

    def post_share(self, url, links, existing=(), **data):
        """POST the share change form with ``links`` as [(platform, slug)]."""
        rows = [*existing, *[(None, platform, slug) for platform, slug in links]]
        data = {
            "text": "Hello",
            "url": "",
            "domain": self.domain.pk,
            "group": self.group.pk,
            "links-TOTAL_FORMS": len(rows),
            "links-INITIAL_FORMS": len(existing),
            **data,
        }
        for i, (pk, platform, slug) in enumerate(rows):
            data[f"links-{i}-id"] = pk or ""
            data[f"links-{i}-share_platform"] = platform
            data[f"links-{i}-slug"] = slug
        return self.client.post(url, data)

    def test_creates_a_short_link_per_platform(self):
        response = self.post_share(
            "/admin/shortener/share/add/",
            [("whatsapp", "Share-WA"), ("sms", "share-sms")],
        )
        self.assertEqual(response.status_code, 302)

        share = Share.objects.get()
        wa = share.links.get(share_platform="whatsapp")
        self.assertEqual(wa.slug, "share-wa")
        self.assertEqual(wa.target, "https://wa.me/?text=Hello")
        self.assertEqual(wa.desktop_target, "https://web.whatsapp.com/send?text=Hello")
        self.assertEqual(wa.domain, self.domain)
        self.assertEqual(wa.group, self.group)
        self.assertFalse(wa.custom_tags)

        response = self.client.get("/share-sms/", headers={"host": "short.test"})
        self.assertEqual(response["Location"], "sms:?body=Hello")
        self.assertEqual(share.links.get(share_platform="sms").desktop_target, "")

    def test_editing_the_text_updates_every_link(self):
        share = Share.objects.create(text="Old", domain=self.domain, group=self.group)
        link = Link(share_platform="whatsapp", slug="wa")
        share.apply_to(link)
        link.save()

        response = self.post_share(
            f"/admin/shortener/share/{share.pk}/change/",
            [],
            existing=[(link.pk, "whatsapp", "wa")],
            text="New text",
        )
        self.assertEqual(response.status_code, 302)

        link.refresh_from_db()
        self.assertEqual(link.target, "https://wa.me/?text=New%20text")
        self.assertEqual(
            link.desktop_target, "https://web.whatsapp.com/send?text=New%20text"
        )

    def test_rejects_a_slug_that_is_taken_on_the_domain(self):
        Link.objects.create(
            target="https://example.com/",
            slug="taken",
            domain=self.domain,
            group=self.group,
        )

        response = self.post_share(
            "/admin/shortener/share/add/", [("whatsapp", "taken")]
        )

        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "already used on short.test")
        self.assertFalse(Share.objects.exists())

    def test_rejects_the_same_slug_twice(self):
        response = self.post_share(
            "/admin/shortener/share/add/", [("whatsapp", "dup"), ("sms", "DUP")]
        )

        self.assertEqual(response.status_code, 200)
        self.assertFalse(Share.objects.exists())

    def test_rejects_url_only_platform_without_url(self):
        response = self.post_share("/admin/shortener/share/add/", [("facebook", "fb")])

        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "needs a URL")

    def test_preview_renders_links_without_saving(self):
        response = self.client.post(
            "/admin/shortener/share/preview/", {"text": "Hi you", "url": ""}
        )

        self.assertContains(response, "https://wa.me/?text=Hi%20you")
        self.assertContains(response, "https://web.whatsapp.com/send?text=Hi%20you")
        self.assertFalse(Share.objects.exists())
        self.assertFalse(Link.objects.exists())


class MediaTests(TestCase):
    def test_uploads_are_public_but_run_no_script(self):
        with tempfile.TemporaryDirectory() as root:
            Path(root, "page.html").write_text("<script>alert(1)</script>")
            with override_settings(MEDIA_ROOT=root):
                response = self.client.get("/media/page.html")
                response.close()
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response["Content-Security-Policy"], "sandbox")
        self.assertEqual(response["X-Content-Type-Options"], "nosniff")


class OwnGroupsAdminTests(TestCase):
    """What an editor may file links and shares under."""

    def setUp(self):
        self.group, self.other_group = (
            Group.objects.create(name=name) for name in ("team", "other")
        )
        self.domain, self.other_domain = (
            Domain.objects.create(domain_name=name)
            for name in ("short.test", "other.test")
        )
        self.domain.groups.add(self.group)
        self.other_domain.groups.add(self.other_group)
        self.user = User.objects.create_user("editor", is_staff=True)
        self.user.groups.add(self.group)
        self.client.force_login(self.user)

    def save(self, model, page, **data):
        form = {
            "shortener/link": {
                "slug": "new",
                "target": "https://example.com/",
                "og_video_width": 1,
            },
            "shortener/share": {
                "text": "Hello",
                "links-TOTAL_FORMS": 0,
                "links-INITIAL_FORMS": 0,
            },
        }[model]
        form |= {"domain": self.domain.pk, "group": self.group.pk, **data}
        return self.client.post(f"/admin/{model}/{page}/", form)

    def test_only_own_domains_and_groups(self):
        for model, manager in (
            ("shortener/link", Link.objects),
            ("shortener/share", Share.objects),
        ):
            for foreign in (
                {"domain": self.other_domain.pk},
                {"group": self.other_group.pk},
            ):
                with self.subTest(model, foreign=foreign):
                    response = self.save(model, "add", **foreign)
                    self.assertEqual(
                        list(response.context["adminform"].form.errors), list(foreign)
                    )
                    self.assertFalse(manager.exists())
            with self.subTest(model):
                self.assertEqual(self.save(model, "add").status_code, 302)
                self.assertEqual(manager.get().domain, self.domain)

    def test_a_link_can_stay_on_a_domain_the_group_lost(self):
        link = Link.objects.create(
            slug="old",
            target="https://example.com/",
            domain=self.other_domain,
            group=self.group,
        )
        page = f"{link.pk}/change"
        self.save("shortener/link", page, slug="old", domain=self.other_domain.pk)
        link.refresh_from_db()
        self.assertEqual(link.domain, self.other_domain)
        self.save("shortener/link", page, slug="moved", domain=self.domain.pk)
        link.refresh_from_db()
        self.assertEqual((link.slug, link.domain), ("moved", self.domain))

    def test_superusers_use_every_domain_and_group(self):
        self.client.force_login(User.objects.create_superuser("root"))
        foreign = {"domain": self.other_domain.pk, "group": self.other_group.pk}
        self.save("shortener/link", "add", **foreign)
        self.assertEqual(Link.objects.get().domain, self.other_domain)

    def test_a_target_has_to_be_an_address(self):
        for field in ("target", "desktop_target"):
            with self.subTest(field):
                response = self.save(
                    "shortener/link", "add", **{field: "javascript:alert(1)"}
                )
                self.assertEqual(
                    list(response.context["adminform"].form.errors), [field]
                )


class UserAdminTests(TestCase):
    """Who may do what with other people's accounts in the admin."""

    USERS = "/admin/auth/user/"

    @classmethod
    def setUpTestData(cls):
        cls.root = User.objects.create_superuser("root", password="pw")
        cls.staff = User.objects.create_user("staff", password="pw", is_staff=True)
        # Every permission there is: the limits do not depend on them.
        cls.staff.user_permissions.set(Permission.objects.all())
        cls.person = User.objects.create_user("person", password="pw")
        cls.group = Group.objects.create(name="team")

    def setUp(self):
        self.client.force_login(self.staff)

    def change(self, user, **data):
        """A request that asks for everything."""
        data = {
            "username": user.username,
            "is_active": "on",
            "is_staff": "on",
            "is_superuser": "on",
            "groups": [self.group.pk],
            "user_permissions": [Permission.objects.first().pk],
            "date_joined_0": "2026-01-01",
            "date_joined_1": "10:00:00",
            **data,
        }
        response = self.client.post(f"{self.USERS}{user.pk}/change/", data)
        user.refresh_from_db()
        return response

    def test_staff_change_names_but_no_rights(self):
        self.change(self.person, first_name="Anna")
        self.assertEqual(self.person.first_name, "Anna")
        self.assertFalse(self.person.is_staff or self.person.is_superuser)
        self.assertFalse(self.person.user_permissions.exists())
        self.change(self.staff)
        self.assertFalse(self.staff.is_superuser)
        for user in (self.person, self.staff):
            self.assertFalse(user.groups.exists())

    def test_staff_leave_superusers_alone(self):
        self.assertEqual(self.change(self.root, username="x").status_code, 403)
        page = f"{self.USERS}{self.root.pk}/delete/"
        self.assertEqual(self.client.post(page, {"post": "yes"}).status_code, 403)
        data = {
            "action": "delete_selected",
            "_selected_action": [self.root.pk, self.person.pk],
            "post": "yes",
        }
        self.client.post(self.USERS, data)
        self.assertTrue(User.objects.filter(username="root").exists())

    def test_staff_set_no_password_but_their_own(self):
        new = "a-library-with-seven-windows"
        data = {"password1": new, "password2": new, "usable_password": "true"}
        for user in (self.root, self.person, self.staff):
            with self.subTest(user.username):
                page = f"{self.USERS}{user.pk}/password/"
                self.assertEqual(self.client.post(page, data).status_code, 403)
        data = {"old_password": "pw", "new_password1": new, "new_password2": new}
        self.client.post("/admin/password_change/", data)
        self.staff.refresh_from_db()
        self.assertTrue(self.staff.check_password(new))

    def test_superusers_keep_everything(self):
        self.client.force_login(self.root)
        self.change(self.person)
        self.assertTrue(self.person.is_staff and self.person.is_superuser)
        self.assertEqual(self.person.groups.get(), self.group)
        page = f"{self.USERS}{self.person.pk}/password/"
        self.assertEqual(self.client.get(page).status_code, 200)

    def test_staff_create_api_keys_for_themselves_only(self):
        for user, count in ((self.root, 0), (self.staff, 1)):
            with self.subTest(user.username):
                self.client.post(
                    "/admin/api/userapikey/add/", {"name": "ci", "user": user.pk}
                )
                self.assertEqual(user.api_keys.count(), count)
