from __future__ import annotations

from typing import Literal, TypedDict


class VpnNetwork(TypedDict):
    name: str
    address: str


class WireGuard(TypedDict):
    name: str
    address: str
    endpoint: str
    allowed_networks: list[str]
    ports: list[int]
    is_connected: bool
    last_handshake: int


class Vpn(TypedDict):
    is_enabled: bool
    is_production: bool
    networks: list[VpnNetwork]
    wireguard: WireGuard | None
    is_wireguard_supported: bool
    is_pilot_vpn_only: bool
    your_address: str
    is_on_vpn: bool


class AccessCondition(TypedDict):
    field: Literal["path", "method"]
    operator: str
    value: str


class AccessRule(TypedDict):
    name: str
    access: Literal["everyone", "vpn"]
    enabled: bool
    conditions: list[AccessCondition]


class SiteVpnRules(TypedDict):
    default: Literal["everyone", "vpn"]
    rules: list[AccessRule]


class SiteVpnAccess(SiteVpnRules):
    operators: dict[str, list[str]]
    methods: list[str]


class VpnAccessDecision(TypedDict):
    access: Literal["everyone", "vpn"]
    rule: int | None
