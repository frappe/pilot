from __future__ import annotations

import http.client
import urllib.error
import urllib.request
from urllib.parse import urlsplit

from pilot.internal.validators import is_metadata_address

# Headers that still make sense for another host. The rest, such as Authorization, belong to the first one.
PORTABLE_HEADERS = ("accept", "user-agent")


class CheckedConnection(http.client.HTTPConnection):
    """Refuses a link-local or metadata peer, whatever name or redirect led to it."""

    def connect(self) -> None:
        """Connect, then check the address before anything is sent."""
        super().connect()
        peer = self.sock.getpeername()[0]
        if is_metadata_address(peer.partition("%")[0]):
            self.close()
            raise OSError(f"{self.host} resolves to the link-local address {peer}.")


class CheckedTLSConnection(http.client.HTTPSConnection, CheckedConnection):
    """The same check for HTTPS: the TLS connection connects through CheckedConnection."""


class CheckedHTTPHandler(urllib.request.HTTPHandler):
    def http_open(self, request):
        """Open an http URL on a checked connection."""
        return self.do_open(CheckedConnection, request)


class CheckedHTTPSHandler(urllib.request.HTTPSHandler):
    def https_open(self, request):
        """Open an https URL on a checked connection."""
        return self.do_open(CheckedTLSConnection, request, context=self._context)


class HostBoundRedirects(urllib.request.HTTPRedirectHandler):
    """Follows redirects, without the first host's credentials once the host changes."""

    def redirect_request(self, request, response, code, message, headers, url):
        """The next request of a redirect."""
        redirected = super().redirect_request(request, response, code, message, headers, url)
        if redirected is not None and not is_same_origin(request.full_url, redirected.full_url):
            for name in [name for name in redirected.headers if name.lower() not in PORTABLE_HEADERS]:
                redirected.remove_header(name)
        return redirected


def is_same_origin(first: str, second: str) -> bool:
    """Whether both URLs have the same scheme, host and port. An upgrade to https on the host counts too."""
    before, after = urlsplit(first), urlsplit(second)
    if before.hostname != after.hostname:
        return False
    is_upgrade = (before.scheme, before.port, after.scheme, after.port) == ("http", None, "https", None)
    return is_upgrade or (before.scheme, before.port) == (after.scheme, after.port)


def build_external_opener(*handlers: urllib.request.BaseHandler) -> urllib.request.OpenerDirector:
    """An opener for URLs that a user or another server supplied."""
    return urllib.request.build_opener(
        CheckedHTTPHandler(), CheckedHTTPSHandler(), HostBoundRedirects(), *handlers
    )


def open_external_url(request: urllib.request.Request, timeout: float):
    """`urlopen` for a URL that a user or another server supplied: HTTP only."""
    if request.type not in ("http", "https"):
        raise urllib.error.URLError(f"{request.type} URLs are not supported")
    return build_external_opener().open(request, timeout=timeout)
