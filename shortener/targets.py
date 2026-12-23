"""What a link may point to."""

import re

from django.core.exceptions import ValidationError
from django.utils.translation import gettext_lazy as _

SCRIPT_SCHEMES = frozenset({"javascript", "data", "vbscript"})
# Browsers skip these at the start of a URL, and tabs and newlines anywhere.
LEADING = "".join(map(chr, range(0x21)))


def is_script(url):
    """Whether a browser would run ``url`` in the page instead of leaving it."""
    url = re.sub(r"[\t\r\n]", "", url).lstrip(LEADING)
    return url.partition(":")[0].lower() in SCRIPT_SCHEMES


def validate_target(url):
    if is_script(url):
        raise ValidationError(_("This is not the address of a page."))
