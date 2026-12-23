"""Download the web page behind a link target."""

import ipaddress
import socket
import time
from email.message import Message

import requests
from requests.adapters import HTTPAdapter
from urllib3 import HTTPConnectionPool, HTTPSConnectionPool
from urllib3.connection import HTTPConnection, HTTPSConnection
from urllib3.exceptions import HTTPError

MAX_REDIRECTS = 5
# The tags we look for are at the top of a page: the rest isn't worth waiting for.
MAX_BYTES = 2 * 1024 * 1024
MAX_SECONDS = 20


class FetchError(Exception):
    pass


def public_addresses(hostname):
    infos = socket.getaddrinfo(hostname, None, type=socket.SOCK_STREAM)
    addresses = list(dict.fromkeys(info[4][0] for info in infos))
    for address in map(ipaddress.ip_address, addresses):
        if not address.is_global or address.is_multicast:
            raise FetchError(f"{hostname!r} is not a public address")
    return addresses


class _PublicOnly:
    """Connects to the very address that was checked, so neither a host name that
    changes its answer nor a URL that two libraries read differently leads
    anywhere else."""

    def _new_conn(self):
        hostname = self._dns_host
        error = None
        for address in public_addresses(hostname):
            self._dns_host = address
            try:
                return super()._new_conn()
            except HTTPError as exc:
                error = exc
            finally:
                # The name TLS certificates are checked against.
                self._dns_host = hostname
        raise error


class _HTTPConnection(_PublicOnly, HTTPConnection):
    pass


class _HTTPSConnection(_PublicOnly, HTTPSConnection):
    pass


class _HTTPPool(HTTPConnectionPool):
    ConnectionCls = _HTTPConnection


class _HTTPSPool(HTTPSConnectionPool):
    ConnectionCls = _HTTPSConnection


class _PublicAdapter(HTTPAdapter):
    def init_poolmanager(self, *args, **kwargs):
        super().init_poolmanager(*args, **kwargs)
        self.poolmanager.pool_classes_by_scheme = {
            "http": _HTTPPool,
            "https": _HTTPSPool,
        }


def fetch_page(url, timeout, headers=None):
    """GET an http(s) URL on a public host, following redirects.

    Returns the first ``MAX_BYTES`` of the page and the charset its header names,
    or None. Raises FetchError.
    """
    deadline = time.monotonic() + MAX_SECONDS
    try:
        with requests.Session() as session:
            # A proxy from the environment would connect for us.
            session.trust_env = False
            session.mount("http://", _PublicAdapter())
            session.mount("https://", _PublicAdapter())
            for _hop in range(MAX_REDIRECTS + 1):
                with session.get(
                    url,
                    timeout=timeout,
                    headers=headers,
                    stream=True,
                    allow_redirects=False,
                ) as response:
                    if response.is_redirect:
                        url = requests.compat.urljoin(url, response.headers["Location"])
                    else:
                        response.raise_for_status()
                        return _read(response.raw, deadline), _charset(response)
                if time.monotonic() > deadline:
                    raise FetchError("The page took too long")
    except (requests.RequestException, HTTPError, OSError, ValueError) as exc:
        raise FetchError(str(exc)) from exc
    raise FetchError("Too many redirects")


def _read(raw, deadline):
    body = bytearray()
    while len(body) < MAX_BYTES and time.monotonic() < deadline:
        # read1 returns what has arrived, so a trickling page can't outlast the
        # deadline.
        chunk = raw.read1(64 * 1024, decode_content=True)
        if not chunk:
            break
        body += chunk
    return bytes(body[:MAX_BYTES])


def _charset(response):
    message = Message()
    message["Content-Type"] = response.headers.get("Content-Type", "")
    return message.get_content_charset()
