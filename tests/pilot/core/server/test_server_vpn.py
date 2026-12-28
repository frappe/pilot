from __future__ import annotations

import json
import threading
from pathlib import Path
from unittest.mock import patch

import pytest

from pilot.config import BenchConfig
from pilot.config.common import CommonConfig
from pilot.config.vpn import VpnConfig, VpnNetwork
from pilot.core.server import Server
from pilot.exceptions import CommandError, VpnInUseError
from pilot.managers.nginx import NginxManager

OFFICE = VpnNetwork("Office", "198.51.100.7/32")


class HostServer(Server):
    """A host in a temporary folder."""

    def __init__(self, root: Path) -> None:
        self._root = root

    @property
    def root(self) -> Path:
        return self._root


class Host:
    """The server, and what nginx got last."""

    def __init__(self, root: Path) -> None:
        self.server = HostServer(root)
        self.nginx_networks: list[str] = []
        self.refuses = ""

    @property
    def saved(self) -> VpnConfig:
        return CommonConfig.read(self.server.benches_dir).vpn

    def apply_nginx(self, manager: NginxManager) -> None:
        self.nginx_networks = manager.bench.config.vpn.addresses
        if self.refuses and self.refuses in self.nginx_networks:
            raise CommandError("refused")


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
    host.server.vpn.add_network("WireGuard", "10.8.0.0/24")

    host.server.vpn.remove_network(OFFICE.address)

    assert host.saved.networks == [VpnNetwork("WireGuard", "10.8.0.0/24")]
    assert host.nginx_networks == ["10.8.0.0/24"]


def test_network_that_nginx_refuses_leaves_the_old_vpn(host: Host) -> None:
    host.refuses = "203.0.113.0/24"

    with pytest.raises(CommandError):
        host.server.vpn.add_network("Branch", "203.0.113.0/24")

    assert host.saved.networks == [OFFICE]
    assert host.nginx_networks == [OFFICE.address]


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

    path = host.server.benches_dir / "main"
    stale = BenchConfig.read(path)
    host.server.vpn.add_network("Branch", "203.0.113.0/24")

    stale.http_port = 8055
    stale.write(path)

    assert host.saved.networks == [OFFICE, VpnNetwork("Branch", "203.0.113.0/24")]


def test_updater_of_the_release_with_a_client_can_finish(host: Host) -> None:
    # v1.0.0-rc.27 calls this from its own process, after the new files are in place.
    host.server.vpn.client.restart_with_new_program()
