from __future__ import annotations

import json
import threading
from pathlib import Path
from unittest.mock import patch

import pytest

from pilot.config import BenchConfig
from pilot.config.common import CommonConfig
from pilot.config.vpn import VpnConfig, VpnNetwork, WireGuardTunnel
from pilot.core.bench import Bench
from pilot.core.bench.config_patch import ConfigPatch
from pilot.core.bench.creator import BenchCreator
from pilot.core.server import Server
from pilot.exceptions import CommandError, ConfigError, VpnInUseError
from pilot.internal.atomic_file import exclusive_file_lock
from pilot.managers.nginx import NginxManager
from pilot.managers.wireguard import WireGuardClient

KEY = "A" * 43 + "="
OFFICE = VpnNetwork("Office", "198.51.100.7/32")
WIREGUARD_FILE = (
    f"[Interface]\nPrivateKey = {KEY}\nAddress = 10.8.0.12\n"
    f"[Peer]\nPublicKey = {KEY}\nAllowedIPs = 10.8.0.0/24\nEndpoint = 192.0.2.1:51820\n"
)


class HostServer(Server):
    """A host in a temporary folder."""

    def __init__(self, root: Path) -> None:
        self._root = root

    @property
    def root(self) -> Path:
        return self._root


class Host:
    """The server, and what nginx and the WireGuard client got last."""

    def __init__(self, root: Path) -> None:
        self.server = HostServer(root)
        self.nginx_networks: list[str] = []
        self.tunnel: WireGuardTunnel | None = None
        self.refuses = ""

    @property
    def saved(self) -> VpnConfig:
        return CommonConfig.read(self.server.benches_dir).vpn

    def apply_nginx(self, manager: NginxManager) -> None:
        self.nginx_networks = manager.bench.config.vpn.addresses
        if self.refuses and self.refuses in self.nginx_networks:
            raise CommandError("refused")

    def start_tunnel(self, client: WireGuardClient, tunnel: WireGuardTunnel) -> None:
        self.tunnel = tunnel
        if self.refuses == "tunnel":
            raise CommandError("refused")

    def stop_tunnel(self, client: WireGuardClient) -> None:
        self.tunnel = None


@pytest.fixture
def host(tmp_path: Path):
    host = Host(tmp_path)
    site = tmp_path / "benches" / "main" / "sites" / "erp.test"
    site.mkdir(parents=True)
    (site / "site_config.json").write_text("{}")
    (tmp_path / "benches" / "main" / "bench.toml").write_text(
        '[bench]\nname = "main"\npython = "3.14"\n[admin]\ndomain = "pilot.test"\n'
        '[production]\nenabled = true\nprocess_manager = "systemd"\n'
    )
    CommonConfig(vpn=VpnConfig(networks=[OFFICE])).write(tmp_path / "benches")
    with (
        patch.object(NginxManager, "apply_config", lambda manager: host.apply_nginx(manager)),
        patch.object(WireGuardClient, "start", lambda client, tunnel: host.start_tunnel(client, tunnel)),
        patch.object(WireGuardClient, "stop", lambda client: host.stop_tunnel(client)),
        patch.object(WireGuardClient, "check_support"),
        patch("pilot.core.adapters.domain_provider.DomainRouteProvider.proxy_servers", return_value=[]),
    ):
        yield host


def _close_site(host: Host) -> None:
    path = host.server.benches_dir / "main" / "sites" / "erp.test" / "site_config.json"
    path.write_text(json.dumps({"vpn_access": {"default": "vpn", "rules": []}}))


def _close_pilot(host: Host) -> None:
    path = host.server.benches_dir / "main" / "bench.toml"
    path.write_text(path.read_text().replace("[admin]", "[admin]\nis_vpn_only = true"))


@pytest.mark.parametrize(("close", "user"), [(_close_site, "erp.test"), (_close_pilot, "Pilot (main)")])
def test_last_vpn_stays_while_something_needs_it(host: Host, close, user: str) -> None:
    close(host)

    with pytest.raises(VpnInUseError) as caught:
        host.server.vpn.remove_network(OFFICE.address)

    assert caught.value.users == [user]
    assert host.saved.networks == [OFFICE]


def test_vpn_in_use_can_go_when_another_one_stays(host: Host) -> None:
    _close_site(host)
    host.server.vpn.connect("Home", WIREGUARD_FILE)

    host.server.vpn.remove_network(OFFICE.address)

    assert host.saved.networks == host.nginx_networks == []
    assert host.tunnel == host.saved.wireguard is not None


def test_network_that_nginx_refuses_leaves_the_old_vpn(host: Host) -> None:
    host.refuses = "203.0.113.0/24"

    with pytest.raises(CommandError):
        host.server.vpn.add_network("Branch", "203.0.113.0/24")

    assert host.saved.networks == [OFFICE]
    assert host.nginx_networks == [OFFICE.address]


def test_tunnel_that_does_not_start_is_forgotten(host: Host) -> None:
    host.refuses = "tunnel"

    with pytest.raises(CommandError):
        host.server.vpn.connect("Home", WIREGUARD_FILE)

    assert host.saved == VpnConfig(networks=[OFFICE])
    assert host.tunnel is None


def test_own_ports_replace_the_default_and_survive_a_new_file(host: Host) -> None:
    host.server.vpn.connect("Home", WIREGUARD_FILE)
    assert host.tunnel.ports == [22, 80, 443]

    host.server.vpn.set_ports([443, 3310])
    assert host.tunnel.ports == [443, 3310]

    host.server.vpn.connect("New home", WIREGUARD_FILE)
    assert host.tunnel.ports == host.saved.wireguard.ports == [443, 3310]


@pytest.mark.parametrize("port", [8000, 7001, 11000, 13000, 17080, 17443])
def test_ports_that_skip_nginx_stay_closed(host: Host, port: int) -> None:
    host.server.vpn.connect("Home", WIREGUARD_FILE)

    with pytest.raises(ConfigError, match=f"Pilot uses port {port}"):
        host.server.vpn.set_ports([443, port])

    assert host.saved.wireguard.ports == [22, 80, 443]


def test_new_bench_does_not_take_a_port_that_the_vpn_opens(host: Host, monkeypatch) -> None:
    monkeypatch.setattr(BenchCreator, "_port_is_live", staticmethod(lambda port: False))
    creator, path = BenchCreator.__new__(BenchCreator), host.server.benches_dir / "second"
    assert creator._pick_port_offset(path) == 2
    host.server.vpn.connect("Home", WIREGUARD_FILE)

    host.server.vpn.set_ports([443, 13002])

    assert creator._pick_port_offset(path) == 3


def test_bench_does_not_move_to_a_port_that_the_vpn_opens(host: Host) -> None:
    host.server.vpn.connect("Home", WIREGUARD_FILE)
    host.server.vpn.set_ports([443, 18000])
    bench = host.server.bench(host.server.benches_dir / "main")

    with pytest.raises(ConfigError, match="The VPN opens port 18000"):
        ConfigPatch(bench_config={"bench": {"http_port": 18000}}).apply(bench)
    assert BenchConfig.read(bench.path).http_port == 8000

    ConfigPatch(bench_config={"bench": {"http_port": 18001}}).apply(bench)
    assert BenchConfig.read(bench.path).http_port == 18001


@pytest.mark.parametrize("change", ["patch", "create"])
def test_vpn_does_not_change_while_a_bench_takes_ports(host: Host, monkeypatch, change: str) -> None:
    is_locked = []

    def look(*_) -> bool:
        try:
            with exclusive_file_lock(host.server.benches_dir / "vpn", blocking=False):
                is_locked.append(False)
        except BlockingIOError:
            is_locked.append(True)
        return False

    monkeypatch.setattr(BenchCreator, "_port_is_live", staticmethod(look))
    monkeypatch.setattr(BenchConfig, "check_new_ports", look)
    if change == "patch":
        bench = host.server.bench(host.server.benches_dir / "main")
        ConfigPatch(bench_config={"bench": {"http_port": 18001}}).apply(bench)
    else:
        Bench.create_at(host.server.benches_dir / "second", "second")

    assert is_locked and all(is_locked)


def test_rollback_does_not_undo_the_change_of_another_person(host: Host) -> None:
    refused, other = threading.Event(), VpnNetwork("Branch", "192.0.2.0/24")
    second = threading.Thread(target=lambda: host.server.vpn.add_network(other.name, other.address))

    def refuse_first(manager: NginxManager) -> None:
        host.apply_nginx(manager)
        if not refused.is_set():
            refused.set()
            second.start()
            second.join(timeout=0.5)
            raise CommandError("refused")

    with patch.object(NginxManager, "apply_config", refuse_first), pytest.raises(CommandError):
        host.server.vpn.add_network("Bad", "203.0.113.0/24")
    second.join(timeout=10)

    assert host.saved.networks == [OFFICE, other]


def test_failed_change_keeps_a_pilot_closed_that_another_person_closed(host: Host) -> None:
    path = host.server.benches_dir / "main"
    loaded_before = host.server.bench(path)
    host.server.bench(path).admin_vpn.set_vpn_only(True)
    host.refuses = OFFICE.address

    with pytest.raises(CommandError):
        loaded_before.admin_vpn.set_vpn_only(True)

    assert host.server.bench(path).config.admin.is_vpn_only


def test_bench_change_keeps_the_shared_vpn(host: Host) -> None:
    from pilot.config import BenchConfig

    path = host.server.benches_dir / "main"
    stale = BenchConfig.read(path)
    host.server.vpn.add_network("Branch", "203.0.113.0/24")

    stale.http_port = 8055
    stale.write(path)

    assert host.saved.networks == [OFFICE, VpnNetwork("Branch", "203.0.113.0/24")]
