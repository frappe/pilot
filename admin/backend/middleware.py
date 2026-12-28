from __future__ import annotations

import functools
import ipaddress
import threading
from enum import StrEnum
from urllib.parse import urlsplit

from flask import Flask, current_app, g, request

from admin.backend.api.responses import error_response
from admin.backend.api.routes import is_api_path
from admin.backend.internal.rate_limiter import SlidingWindow, client_key
from pilot.core.bench import Bench
from pilot.internal.request_guard import ACCESS_HEADER

_AUTH_POLICY = "_auth_policy"
_SITE_SCOPE_RESOLVER = "_site_scope_resolver"
_WINDOWS_LOCK = threading.Lock()


class AuthPolicy(StrEnum):
    AUTHENTICATED = "authenticated"
    OPEN = "open"


def allow_unauthenticated(view):
    """Mark a view as open to unauthenticated requests."""
    setattr(view, _AUTH_POLICY, AuthPolicy.OPEN)
    return view


def get_auth_policy(view) -> AuthPolicy:
    """The view's auth policy."""
    return getattr(view, _AUTH_POLICY, AuthPolicy.AUTHENTICATED)


def is_request_authenticated(bench) -> bool:
    """Whether the request has a valid session token. A sign-in link is not one."""
    from admin.backend.internal.session import Session

    authorization = request.headers.get("Authorization", "")
    token = authorization[7:] if authorization.startswith("Bearer ") else None
    token = token or request.cookies.get("sid")
    if not token:
        return False
    claims = decode_session_token(token, bench, client_ip(), is_direct=is_direct_local_call())
    if claims is None or claims.get("scope") == Session.LOGIN_LINK_SCOPE:
        return False
    g.jwt_claims = claims
    g.jwt_token = token
    return True


def set_session_cookie(response, token: str, secure: bool, max_age: int = 24 * 3600) -> None:
    """Set the session cookie."""
    name, path = session_cookie()
    response.set_cookie(
        name,
        token,
        max_age=max_age,
        httponly=True,
        secure=secure,
        samesite="Lax",
        path=path,
    )


def is_site_mount() -> bool:
    """Whether a site's nginx forwarded this request from the site's `/_pilot` path."""
    return request.headers.get("X-Forwarded-Prefix") == "/_pilot"


def session_cookie() -> tuple[str, str]:
    """The session cookie's name and path. On a site's domain `sid` is the site's own cookie, so
    Pilot's is `pilot_sid` under `/_pilot`; the site's nginx hands it to Pilot as `sid`."""
    return ("pilot_sid", "/_pilot/") if is_site_mount() else ("sid", "/")


def decode_session_token(token: str, bench, ip: str = "unknown", is_direct: bool = False) -> dict | None:
    """Verify a token via Session (local HS256, then the bench's remote JWKS keys)."""
    from admin.backend.internal.session import Session

    return Session(bench).verify_token(token, ip, is_direct=is_direct)


def is_bench_scoped() -> bool:
    """Whether this request holds a bench session rather than a single site's token."""
    claims = getattr(g, "jwt_claims", None) or {}
    return claims.get("scope") == "bench"


def current_site_scope() -> str | None:
    """The site the token is scoped to, if any."""
    claims = getattr(g, "jwt_claims", None)
    return claims.get("site") if claims else None


def require_scope(site, scopes: tuple[str, ...] = ("site",)):
    """Scope a view to a site, given by name or by a resolver, for bench tokens and the site token
    scopes listed. A resolver that returns None leaves the view to bench tokens alone."""
    if callable(site):
        resolve = site
    else:

        def resolve(kwargs):
            """The fixed site."""
            return site

    def decorator(view):
        """Attach the site resolver and the scopes to the view."""
        setattr(view, _SITE_SCOPE_RESOLVER, (resolve, scopes))
        return view

    return decorator


def get_authorization_error(claims: dict | None, view, view_args: dict, bench, token: str = "") -> str | None:
    """Why the claims cannot use the view, or None."""
    from admin.backend.internal.session import Session

    resolve_site, scopes = getattr(view, _SITE_SCOPE_RESOLVER, (None, ()))
    site = resolve_site(view_args) if resolve_site is not None else None
    if site is not None:
        if Session(bench).has_scope(claims, site, token, scopes):
            return None
        return "Not authorized for this site"
    if claims and claims.get("scope") == "bench":
        return None
    return "Not authorized for this bench"


def install_auth_guard(app: Flask, bench_root) -> None:
    """Check auth before each request."""

    @app.before_request
    def check_auth():
        """Reset the request claims and check auth."""
        g.jwt_claims = None
        g.jwt_token = None
        return _check_auth_request(app, bench_root)


def _check_auth_request(app: Flask, bench_root):
    """The error response for an unauthorized API request, or None."""
    if not is_api_path(request.path):
        return None

    view = app.view_functions.get(request.endpoint) if request.endpoint else None
    if view is None:
        return None

    bench, response = _auth_config(bench_root)
    if get_auth_policy(view) == AuthPolicy.OPEN:
        return _vpn_response(bench)

    response = response or _vpn_response(bench)
    if response is not None:
        return response

    response = _admin_session_response(bench)
    if response is not None:
        return response

    response = _resolve_site_route(bench)
    if response is not None:
        return response

    error = get_authorization_error(
        g.jwt_claims,
        view,
        request.view_args or {},
        bench,
        g.jwt_token or "",
    )
    return error_response("forbidden", error, 403) if error else None


def _vpn_response(bench):
    """The error response when only the VPN opens this Admin and the request came from outside, or None.
    Central calls from outside with its own token. nginx cannot check a token, so it lets every bearer
    token pass, also to the routes that need no sign-in."""
    # Setup answers before there is a config, and then there is no VPN either.
    if bench is None or not bench.config.admin.is_vpn_only or request.path == "/api/v1/health":
        return None
    if is_on_vpn() or is_direct_local_call():
        return None
    from admin.backend.internal.session import Session

    scheme, _, token = request.headers.get("Authorization", "").partition(" ")
    if scheme == "Bearer" and Session(bench).is_from_central(token):
        return None
    return error_response("vpn_required", "Connect to the VPN to use Pilot.", 403)


def _resolve_site_route(bench):
    """The site a site route names, if any."""
    if request.blueprint not in ("sites", "site_editor") or not request.view_args:
        return None
    name = request.view_args.get("name")
    if not name:
        return None
    try:
        resolved = bench.resolve_site_name(name)
    except Exception:
        return error_response(
            "configuration_unavailable",
            "Site configuration is unavailable.",
            503,
        )
    if resolved:
        request.view_args["name"] = resolved
    return None


def _auth_config(bench_root):
    """The bench, or an error response."""
    try:
        return Bench(bench_root), None
    except Exception:
        return None, error_response(
            "configuration_unavailable",
            "Bench configuration is unavailable.",
            503,
            {"enabled": False},
        )


def _admin_session_response(bench):
    """The error response when the Admin is off or not set up, or None."""
    if not bench.config.admin.enabled:
        return error_response("admin_disabled", "Admin is disabled.", 503, {"enabled": False})
    if not is_request_authenticated(bench):
        return error_response("authentication_required", "Authentication is required.", 401)
    if is_cross_site_cookie_request():
        return error_response(
            "cross_site_request", "Requests from another site cannot use this session.", 403
        )
    return None


def is_cross_site_cookie_request() -> bool:
    """A change sent by another site's page with this browser's session cookie, such as a form posted
    from a Frappe site on a sibling subdomain. `SameSite=Lax` still sends the cookie there."""
    if request.method in frozenset({"GET", "HEAD", "OPTIONS"}) or g.jwt_token != request.cookies.get("sid"):
        return False
    if fetch_site := request.headers.get("Sec-Fetch-Site"):
        return fetch_site not in ("same-origin", "none")
    # Browsers leave Sec-Fetch-Site out over plain HTTP, but name the page that sent the request.
    page = request.headers.get("Origin") or request.headers.get("Referer")
    return page is not None and not _is_own_origin(page)


def _is_own_origin(page: str) -> bool:
    """Whether the page's URL is on this host. nginx forwards the host without its port, so the port
    counts only when the Host header has one."""
    try:
        page_url, own_url = urlsplit(page), urlsplit(f"//{request.host}")
        return page_url.hostname == own_url.hostname and own_url.port in (None, page_url.port)
    except ValueError:
        return False


def is_on_vpn() -> bool:
    """Whether nginx saw the visitor on the VPN. nginx always sets this header, so a visitor cannot."""
    return request.headers.get(ACCESS_HEADER) == "vpn"


def is_direct_local_call() -> bool:
    """Whether a process on this host called the Admin itself. nginx also connects over loopback,
    but it always adds these headers, and its caller cannot remove them."""
    if "X-Real-IP" in request.headers or "X-Forwarded-For" in request.headers:
        return False
    try:
        peer = ipaddress.ip_address(request.remote_addr or "")
    except ValueError:
        return False
    # A dual-stack socket reports an IPv4 caller as ::ffff:127.0.0.1.
    return (getattr(peer, "ipv4_mapped", None) or peer).is_loopback


def client_ip(default: str = "unknown") -> str:
    """Forwarded client IP, but only when the immediate peer is trusted."""
    peer = request.remote_addr or ""
    trusted_peers = current_app.config.get("TRUSTED_PROXY_PEERS", ())
    if peer in trusted_peers:
        forwarded = request.headers.get("X-Real-IP", "")
        try:
            return str(ipaddress.ip_address(forwarded))
        except ValueError:
            pass
    return peer or default


def request_audit_context() -> dict:
    """Audit context for the current request: caller IP and session jti (actor).

    Registered as the audit-log context provider by ``create_app``; returns nothing
    outside a request context, so tasks and the CLI record no actor.
    """
    from flask import has_request_context

    if not has_request_context():
        return {}
    claims = getattr(g, "jwt_claims", None) or {}
    return {"ip": client_ip(), "actor_jti": claims.get("jti"), "actor": claims.get("user.email")}


def rate_limit(attempts: int, seconds: int, user_ip: bool = True):
    """Allow at most `attempts` calls per `seconds` for this view, else respond 429."""

    def decorator(view):
        """Wrap the view in a rate limit."""

        @functools.wraps(view)
        def wrapper(*args, **kwargs):
            """Answer 429 above the limit, else call the view."""
            window = _get_window(wrapper, attempts, seconds)
            if not window.allow(client_key(client_ip()) if user_ip else "*"):
                return error_response(
                    "rate_limit_exceeded",
                    "Too many attempts. Try again later.",
                    429,
                )
            return view(*args, **kwargs)

        return wrapper

    return decorator


def _get_window(view, attempts: int, seconds: int) -> SlidingWindow:
    """One SlidingWindow per (Flask app, decorated view), created on first use."""
    app = current_app._get_current_object()  # type: ignore[attr-defined]  # unwrap Flask's LocalProxy
    with _WINDOWS_LOCK:
        windows = app.extensions.setdefault("rate_limit_windows", {})
        return windows.setdefault(view, SlidingWindow(attempts, seconds))
