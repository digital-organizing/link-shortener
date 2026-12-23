from django.conf import settings
from django.core.exceptions import DisallowedRedirect
from django.db.models import F
from django.http import JsonResponse
from django.shortcuts import HttpResponseRedirect, get_object_or_404, redirect, render
from django.utils.cache import patch_vary_headers
from django.views.static import serve

from .models import Link
from .targets import is_script


def index(request):
    return redirect("https://digitalorganizing.ch")


class CustomSchemeRedirect(HttpResponseRedirect):
    allowed_schemes = ["http", "https", "ftp", "mailto", "sms"]


def _get_link(request, slug):
    return get_object_or_404(
        Link, slug__iexact=slug, domain__domain_name__iexact=request.get_host()
    )


def link_detail(request, slug):
    link = _get_link(request, slug)

    # Counted with an UPDATE so that concurrent hits don't overwrite each other.
    Link.objects.filter(pk=link.pk).update(views=F("views") + 1)

    target = link.target_for(request)

    if link.custom_tags:
        if is_script(target):
            raise DisallowedRedirect("Unsafe redirect to a script")
        og_image = link.og_image.url if link.og_image else link.og_image_url
        if og_image:
            # Crawlers require og:image to be absolute, but uploads resolve to
            # a host-relative MEDIA_URL path.
            og_image = request.build_absolute_uri(og_image)
        response = render(
            request,
            "shortener/link_detail.html",
            {"link": link, "target": target, "og_image": og_image},
        )
    else:
        response = CustomSchemeRedirect(target)

    if link.desktop_target:
        # Caches must not hand one device's redirect to the other.
        patch_vary_headers(response, ["User-Agent", "Sec-CH-UA-Mobile"])
    return response


def link_count(request, slug):
    return JsonResponse({"count": _get_link(request, slug).views})


def media(request, path):
    """Uploaded files. A browser runs no script from them, whatever was uploaded."""
    response = serve(request, path, document_root=settings.MEDIA_ROOT)
    response["Content-Security-Policy"] = "sandbox"
    return response
