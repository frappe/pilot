from __future__ import annotations

from quart import jsonify

from admin.backend.api.requests import ApiRequest
from admin.backend.api.responses import error_response
from admin.backend.api.v1.sites import sites_bp
from admin.backend.api.v1.sites.shared import site_not_found
from pilot.config.site_access import ACCESS_FIELDS, ACCESS_METHODS, SiteAccess
from pilot.core.site.vpn_access import SiteVpnAccess
from pilot.exceptions import BenchError
from pilot.internal.site_paths import site_exists

# These routes take no site token: it is in site_config.json, so code of the site could open the site.


@sites_bp.get("/<name>/vpn-access")
def get_vpn_access(name: str):
    """Show which requests to the site need the VPN."""
    bench = ApiRequest.get_bench()
    if not site_exists(bench.path, name):
        return site_not_found()
    return jsonify(_describe(bench.site(name).vpn_access.rules))


@sites_bp.put("/<name>/vpn-access")
def update_vpn_access(name: str):
    """Save which requests to the site need the VPN."""
    bench = ApiRequest.get_bench()
    if not site_exists(bench.path, name):
        return site_not_found()
    try:
        access = SiteAccess.from_dict(ApiRequest.get_json_body())
        bench.site(name).vpn_access.save(access)
    except BenchError as error:
        return error_response("vpn_access_rejected", str(error), 422)
    bench.audit_action("vpn_access", {"event": "updated", "site": name, "args": access.to_dict()})
    return jsonify(_describe(access))


@sites_bp.post("/<name>/vpn-access/test")
def test_vpn_access(name: str):
    """Say who could open a request under rules that are not saved yet."""
    data = ApiRequest.get_json_body()
    method, path = data.get("method"), data.get("path")
    if method not in ACCESS_METHODS or not isinstance(path, str) or not path.startswith("/"):
        return error_response("invalid_fields", "Enter a path that starts with /.", 422)
    try:
        access = SiteAccess.from_dict(data.get("rules"))
    except BenchError as error:
        return error_response("vpn_access_rejected", str(error), 422)
    return jsonify(SiteVpnAccess.test(access, method, path))


def _describe(access: SiteAccess) -> dict:
    """The rules, and what a rule can hold, for the API."""
    return {
        **access.to_dict(),
        "operators": {name: list(operators) for name, operators in ACCESS_FIELDS.items()},
        "methods": list(ACCESS_METHODS),
    }
