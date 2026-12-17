from __future__ import annotations

import re
from typing import TypedDict

from flask import jsonify, request

from admin.backend.api.requests import ApiRequest
from admin.backend.api.responses import error_response
from admin.backend.api.v1.sites import sites_bp
from admin.backend.api.v1.sites.shared import malformed_body, site_name
from admin.backend.middleware import require_scope
from pilot.integrations.central import CentralClient, CentralClientError

# Cloud Settings matches this text to hide the panels that need Central. Keep it in step with request.ts.
NOT_CONNECTED_MESSAGE = "This server is not connected to Frappe Cloud."


class CentralAccountLink(TypedDict):
    url: str
    billing: str
    invoices: str
    change_plan: str
    server: str
    end_subscription: str


_ALLOWED_EXACT = frozenset(
    {
        "central.api.pilot.heartbeat",
        "central.api.pilot.get_team_identity_token",
        "central.api.email_oauth.get_active_providers",
        "central.api.email_oauth.start",
        "central.api.email_oauth.relay_token",
    }
)


def _is_allowed(method_path: str) -> bool:
    """Whether Central may call the method."""
    if not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*(\.[A-Za-z_][A-Za-z0-9_]*)+", method_path):
        return False
    return method_path in _ALLOWED_EXACT or any(
        method_path.startswith(p) for p in ("central.billing.api.billing_api.",)
    )


@sites_bp.get("/<name>/central/<path:method_path>")
@sites_bp.post("/<name>/central/<path:method_path>")
@require_scope(site_name)
def central_proxy(name: str, method_path: str):
    """Forward an allowed method call to the site."""
    if not _is_allowed(method_path):
        return error_response(
            "central_method_forbidden", f"Central method '{method_path}' is not permitted.", 403
        )
    if not ApiRequest.get_bench().config.central.enabled:
        return error_response("central_not_configured", NOT_CONNECTED_MESSAGE, 503)
    data = request.get_json(silent=True) if request.method == "POST" else None
    if data is not None and not isinstance(data, dict):
        return malformed_body()
    try:
        return jsonify(CentralClient().forward(method_path, request.method, data))
    except CentralClientError as exc:
        return _central_failure(exc)


def _central_failure(exc: CentralClientError):
    """Central rejecting the input is not an outage; relaying a 502 would read as though Central is down."""
    if exc.status_code and 400 <= exc.status_code < 500:
        return error_response("central_rejected", str(exc), exc.status_code)
    return error_response("central_unreachable", str(exc), 502)


@sites_bp.post("/<name>/ai-key")
@require_scope(site_name)
def create_ai_key(name: str):
    """Give this server an AI key of its team, with the AI credits of its plan as the monthly cap.

    Pilot reads the credits from Central, then mints the key with them. The secret goes to the
    config of every site on the bench, never to the caller."""
    bench = ApiRequest.get_bench()
    if not bench.config.central.enabled:
        return error_response("central_not_configured", NOT_CONNECTED_MESSAGE, 503)
    try:
        credits = CentralClient().get_bundled_ai_credits()
        if not credits:
            return error_response("no_ai_credits", "This server's plan comes with no AI credits.", 422)
        return jsonify({"cap": bench.create_ai_key(credits)})
    except CentralClientError as exc:
        return _central_failure(exc)


@sites_bp.patch("/<name>/ai-key")
@require_scope(site_name)
def update_ai_key(name: str):
    """Set the monthly cap of this server's AI key, in whole US dollars."""
    data = request.get_json(silent=True)
    if not isinstance(data, dict):
        return malformed_body()
    if not ApiRequest.get_bench().config.central.enabled:
        return error_response("central_not_configured", NOT_CONNECTED_MESSAGE, 503)
    try:
        return jsonify(CentralClient().set_ai_credit_cap(data.get("cap")))
    except CentralClientError as exc:
        return _central_failure(exc)


@sites_bp.get("/<name>/account-url")
@require_scope(site_name)
def account_url(name: str):
    """Central dashboard links for this site, safe for the site's browser to open.

    Central finds this server by its Pilot audience, as the admin dashboard's own links do. Each link
    opens one task for this server, so an app user never starts at Central's server list."""
    from urllib.parse import urlencode

    from pilot.integrations.central import InstanceMetadata

    credentials = InstanceMetadata().get_credentials()
    if credentials is None:
        return error_response("central_not_configured", "Frappe Cloud is not configured.", 503)

    url = credentials["central_endpoint"].rstrip("/")
    audience = credentials["jwks_audience_id"]
    link: CentralAccountLink = {
        "url": url,
        "billing": f"{url}/dashboard/billing",
        "invoices": f"{url}/dashboard/billing/invoices",
        "change_plan": f"{url}/dashboard/servers?{urlencode({'pilot': audience, 'action': 'resize'})}",
        "server": f"{url}/api/method/central.api.sso.open_bench?{urlencode({'pilot': audience})}",
        # Central opens this server's terminate dialog, or its overview before it knows the action.
        "end_subscription": f"{url}/dashboard/servers?{urlencode({'pilot': audience, 'action': 'terminate'})}",
    }
    return jsonify(link)
