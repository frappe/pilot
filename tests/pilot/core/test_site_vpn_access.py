from __future__ import annotations

import json
from pathlib import Path
from unittest.mock import patch

import pytest

from pilot.config.common import CommonConfig
from pilot.config.site_access import AccessCondition, AccessRule, SiteAccess
from pilot.config.vpn import VpnConfig, VpnNetwork
from pilot.core.bench import Bench
from pilot.core.bench.settings import BenchSettings
from pilot.exceptions import BenchError, CommandError, ConfigError
from pilot.managers.nginx import NginxManager

CLOSED = SiteAccess(default="vpn")
SHOP = AccessRule("Shop", "everyone", conditions=[AccessCondition("path", "is_or_under", "/shop")])
SHOP_ONLY = SiteAccess(default="vpn", rules=[SHOP])


@pytest.fixture
def bench(tmp_path: Path):
    path = tmp_path / "benches" / "main"
    (path / "sites" / "erp.test").mkdir(parents=True)
    (path / "sites" / "erp.test" / "site_config.json").write_text('{"db_name": "erp"}')
    (path / "bench.toml").write_text(
        '[bench]\nname = "main"\npython = "3.14"\n[admin]\ndomain = "pilot.test"\n'
        '[production]\nenabled = true\nprocess_manager = "systemd"\n'
    )
    CommonConfig(vpn=VpnConfig(networks=[VpnNetwork("Office", "198.51.100.7/32")])).write(path.parent)
    with (
        patch.object(NginxManager, "apply_config"),
        patch.object(BenchSettings, "regenerate_configs"),
        patch.object(BenchSettings, "restart_running_workload"),
    ):
        yield Bench(path)


def _nginx_refuses():
    return patch.object(NginxManager, "apply_config", side_effect=CommandError("bad"))


def test_saved_rules_are_the_ones_that_the_editor_and_nginx_read(bench: Bench) -> None:
    bench.site("erp.test").vpn_access.save(SHOP_ONLY)

    assert bench.site("erp.test").vpn_access.rules == SHOP_ONLY
    assert bench.sites()[0].config.access == SHOP_ONLY


def test_open_site_keeps_nothing_in_its_config(bench: Bench) -> None:
    bench.site("erp.test").vpn_access.save(CLOSED)
    bench.site("erp.test").vpn_access.save(SiteAccess())

    assert bench.site("erp.test").config_file.read() == {"db_name": "erp"}


def test_rules_that_nginx_refuses_leave_the_old_rules(bench: Bench) -> None:
    bench.site("erp.test").vpn_access.save(CLOSED)

    with _nginx_refuses(), pytest.raises(ConfigError, match="the old ones stay"):
        bench.site("erp.test").vpn_access.save(SHOP_ONLY)

    assert bench.site("erp.test").vpn_access.rules == CLOSED


def test_site_cannot_close_without_a_vpn(bench: Bench) -> None:
    CommonConfig().write(bench.path.parent)

    with pytest.raises(BenchError, match="Add a VPN"):
        Bench(bench.path).site("erp.test").vpn_access.save(CLOSED)

    assert "vpn_access" not in bench.site("erp.test").config_file.read()


def test_web_process_restarts_once_for_the_cmd_check(bench: Bench) -> None:
    with patch.object(BenchSettings, "restart_running_workload", side_effect=[RuntimeError, None]) as restart:
        bench.site("erp.test").vpn_access.save(CLOSED)
        assert restart.call_count == 0  # nginx alone closes a site with no public path

        with pytest.raises(RuntimeError):
            bench.site("erp.test").vpn_access.save(SHOP_ONLY)
        assert bench.site("erp.test").vpn_access.rules == CLOSED

        bench.site("erp.test").vpn_access.save(SHOP_ONLY)
        bench.site("erp.test").vpn_access.save(SHOP_ONLY)
        assert restart.call_count == 2


def test_site_config_that_cannot_be_read_closes_the_site(bench: Bench) -> None:
    (bench.sites_path / "erp.test" / "site_config.json").write_text('{"db_name": ')

    assert bench.sites()[0].config.access == CLOSED


def test_pilot_stays_open_when_nginx_refuses(bench: Bench) -> None:
    with _nginx_refuses(), pytest.raises(CommandError):
        bench.admin_vpn.set_vpn_only(True)

    assert Bench(bench.path).config.admin.is_vpn_only is False


def test_rescue_command_opens_pilot(bench: Bench) -> None:
    from pilot.commands.admin.allow_public_access import AllowPublicAccess

    bench.admin_vpn.set_vpn_only(True)
    assert Bench(bench.path).config.admin.is_vpn_only is True

    AllowPublicAccess(bench=Bench(bench.path)).run()

    assert Bench(bench.path).config.admin.is_vpn_only is False


def test_upgrade_writes_the_proxy_check_once(bench: Bench) -> None:
    from pilot.patches.check_proxy_with_decoded_path import run

    with _nginx_refuses(), pytest.raises(CommandError):
        run(bench.path.parent)
    with patch.object(NginxManager, "apply_config") as publish:
        run(bench.path.parent)
        run(bench.path.parent)

    assert publish.call_count == 1


def test_stored_rules_are_plain_json(bench: Bench) -> None:
    # The `cmd` check in the web process reads this file without Pilot.
    bench.site("erp.test").vpn_access.save(SHOP_ONLY)

    stored = json.loads((bench.sites_path / "erp.test" / "site_config.json").read_text())["vpn_access"]
    assert stored == {
        "default": "vpn",
        "rules": [
            {
                "name": "Shop",
                "access": "everyone",
                "enabled": True,
                "conditions": [{"field": "path", "operator": "is_or_under", "value": "/shop"}],
            }
        ],
    }
