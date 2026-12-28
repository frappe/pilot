from __future__ import annotations

from quart import Blueprint, jsonify

from admin.backend.api.requests import ApiRequest
from admin.backend.api.responses import error_response
from admin.backend.middleware import client_ip, is_on_vpn
from pilot.core.server import Server
from pilot.exceptions import BenchError, VpnInUseError

vpn_bp = Blueprint("vpn", __name__)


@vpn_bp.get("")
def get_vpn():
    """Show the VPN of the server. The private key never leaves the server."""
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


@vpn_bp.get("/wireguard/names")
def list_tunnel_names():
    """List the names that a browser can open through the WireGuard VPN."""
    return jsonify(Server().vpn.tunnel_names)


@vpn_bp.put("/wireguard")
def connect_wireguard():
    """Join a WireGuard VPN with its client file, in place of the one before."""
    fields = _text_fields("name", "file")
    return _change(
        "wireguard_added",
        {"name": fields["name"]},
        lambda: Server().vpn.connect(fields["name"], fields["file"]),
    )


@vpn_bp.put("/wireguard/ports")
def set_wireguard_ports():
    """Open only these ports of the server to the devices of the WireGuard VPN."""
    ports = ApiRequest.get_json_body().get("ports")
    return _change("wireguard_ports", {"ports": ports}, lambda: Server().vpn.set_ports(ports))


@vpn_bp.delete("/wireguard")
def disconnect_wireguard():
    """Leave the WireGuard VPN."""
    return _change("wireguard_removed", {}, Server().vpn.disconnect)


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
    vpn, bench = Server().vpn, ApiRequest.get_bench()
    config, client = vpn.config, vpn.client
    tunnel = config.wireguard
    return {
        "is_enabled": config.is_enabled,
        "is_production": bench.config.production.enabled,
        "networks": [{"name": network.name, "address": network.address} for network in config.networks],
        "wireguard": tunnel
        and {
            "name": tunnel.name,
            "address": tunnel.address,
            "endpoint": tunnel.endpoint,
            "allowed_networks": tunnel.allowed_networks,
            "ports": tunnel.ports,
            "is_connected": client.is_connected,
            "last_handshake": client.last_handshake,
        },
        "is_wireguard_supported": client.is_supported,
        "is_pilot_vpn_only": bench.config.admin.is_vpn_only,
        "your_address": client_ip(default=""),
        "is_on_vpn": is_on_vpn(),
    }
