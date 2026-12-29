from __future__ import annotations

import re
from typing import TypedDict

from quart import jsonify, request

from admin.backend.api.requests import ApiRequest
from admin.backend.api.responses import error_response
from admin.backend.api.v1.sites import sites_bp
from admin.backend.api.v1.sites.shared import malformed_body, site_name, site_not_found
from admin.backend.middleware import require_scope
from pilot.integrations.central import CentralClient, CentralClientError
from pilot.integrations.central.client import DEFAULT_TIMEOUT, get_site_key
from pilot.internal.site_paths import site_config_path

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
        "central.api.oauth.get_active_providers",
        "central.api.oauth.start",
        "central.api.oauth.relay_token",
        "central.api.oauth.relay_revoke",
        "central.api.oauth.disconnect",
    }
)


PAYMENT_GATEWAYS_METHOD = "central.billing.api.billing_api.get_payment_gateways"
# Pilot serves the Cloud Settings embed, and the embed saves a Stripe card in the page.
IN_APP_CARD_QUERY = {"in_app_card": "1"}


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
    bench = ApiRequest.get_bench()
    # The token check refuses a symlink, such as the old name a rename leaves; so does this.
    if site_config_path(bench.path, name) is None:
        return site_not_found()
    if not bench.config.central.enabled:
        return error_response("central_not_configured", NOT_CONNECTED_MESSAGE, 503)
    data = ApiRequest.read_json() if request.method == "POST" else None
    if data is not None and not isinstance(data, dict):
        return malformed_body()
    query = IN_APP_CARD_QUERY if method_path == PAYMENT_GATEWAYS_METHOD else None
    try:
        # Central calls the provider during a sign-in. A site waits 30 seconds for Pilot.
        timeout = 28 if method_path.startswith("central.api.oauth.") else DEFAULT_TIMEOUT
        site_key = get_site_key(bench.sites_path, name)
        answer = CentralClient().forward(
            method_path, request.method, data, query, site=name, timeout=timeout, site_key=site_key
        )
        return jsonify(answer)
    except CentralClientError as exc:
        # Central rejecting the input is not an outage; relaying a 502 would read
        # as though Central is down.
        if exc.status_code and 400 <= exc.status_code < 500:
            return error_response("central_rejected", str(exc), exc.status_code)
        return error_response("central_unreachable", str(exc), 502)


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
