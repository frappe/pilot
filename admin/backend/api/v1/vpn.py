from __future__ import annotations

from flask import Blueprint, jsonify

from admin.backend.api.requests import ApiRequest
from admin.backend.api.responses import error_response
from admin.backend.middleware import client_ip, is_on_vpn
from pilot.core.server import Server
from pilot.exceptions import BenchError, VpnInUseError

vpn_bp = Blueprint("vpn", __name__)


@vpn_bp.get("")
def get_vpn():
    """Show the VPN of the server."""
    return jsonify(_describe())


@vpn_bp.post("/networks")
def add_network():
    """Count the devices of a network as on the VPN."""
    fields = _text_fields("name", "address")
    return _change("network_added", fields, lambda: Server().vpn.add_network(**fields))


@vpn_bp.delete("/networks/<path:address>")
def remove_network(address: str):
    """Forget a network."""
    return _change("network_removed", {"address": address}, lambda: Server().vpn.remove_network(address))


@vpn_bp.put("/pilot")
def set_pilot_access():
    """Open Pilot only on the VPN, or to everyone."""
    is_vpn_only = ApiRequest.get_json_body().get("is_vpn_only")
    if not isinstance(is_vpn_only, bool):
        return error_response("invalid_fields", "is_vpn_only must be true or false.", 422)
    if is_vpn_only and not is_on_vpn():
        return error_response(
            "not_on_vpn", "Connect to the VPN first. If not, you would lose access to Pilot now.", 409
        )
    bench = ApiRequest.get_bench()
    return _change(
        "pilot_access", {"is_vpn_only": is_vpn_only}, lambda: bench.admin_vpn.set_vpn_only(is_vpn_only)
    )


def _change(event: str, details: dict, action):
    """Run a change, record it and return the new VPN."""
    try:
        action()
    except VpnInUseError as error:
        return error_response("vpn_in_use", str(error), 409, {"users": error.users})
    except BenchError as error:
        return error_response("vpn_change_failed", str(error), 422)
    ApiRequest.get_bench().audit_action("vpn", {"event": event, "args": details})
    return jsonify(_describe())


def _text_fields(*names: str) -> dict[str, str]:
    """The text fields of the body; a field of another type counts as empty."""
    data = ApiRequest.get_json_body()
    return {name: value if isinstance(value := data.get(name), str) else "" for name in names}


def _describe() -> dict:
    """The VPN for the API."""
    config, bench = Server().vpn.config, ApiRequest.get_bench()
    return {
        "is_enabled": config.is_enabled,
        "is_production": bench.config.production.enabled,
        "networks": [{"name": network.name, "address": network.address} for network in config.networks],
        # Always empty: the VPN screen still reads these two.
        "wireguard": None,
        "is_wireguard_supported": False,
        "is_pilot_vpn_only": bench.config.admin.is_vpn_only,
        "your_address": client_ip(default=""),
        "is_on_vpn": is_on_vpn(),
    }
