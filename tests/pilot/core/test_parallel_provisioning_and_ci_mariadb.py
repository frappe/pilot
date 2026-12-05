from __future__ import annotations

import json
import threading
from pathlib import Path
from unittest.mock import MagicMock, patch

from pilot.config.bench import MariaDBConfig
from pilot.core.site import Site
from pilot.core.site.provisioning import SiteProvisioner
from pilot.managers.database.mariadb import MariaDBManager
from tests.pilot.commands.test_commands import make_bench


def test_provision_overlaps_asset_build_with_site_creation(tmp_path: Path) -> None:
    bench = make_bench(tmp_path)
    provisioner = SiteProvisioner(bench, "demo.localhost", ["frappe"], "admin", skip_assets=False)
    barrier = threading.Barrier(2, timeout=2.0)

    def create_site(self: Site, db_type=None) -> None:
        self.path.mkdir(parents=True, exist_ok=True)
        (self.path / "site_config.json").write_text(json.dumps({"db_name": "demo"}))
        barrier.wait()

    def build_assets() -> None:
        barrier.wait()

    with (
        patch("pilot.core.site.provisioning.validate_new_site", return_value=False),
        patch.object(Site, "create", create_site),
        patch.object(provisioner, "build_missing_assets", side_effect=build_assets) as build_mock,
        patch.object(provisioner, "install_apps"),
        patch.object(provisioner, "write_pilot_communication_config"),
        patch.object(provisioner, "add_to_hosts"),
        patch.object(provisioner, "reload_nginx"),
        patch.object(bench, "write_common_site_config"),
        patch.object(Site, "enable_scheduler"),
    ):
        provisioner.provision(lambda _msg: None, schedule_backups=False)

    build_mock.assert_called_once()


def test_configure_existing_server_applies_frappe_defaults_and_optional_ci_globals() -> None:
    config = MariaDBConfig(existing=True, host="127.0.0.1", port=3306, root_password="root")
    manager = MariaDBManager(config)
    manager.run_admin_sql = MagicMock()

    manager.configure_existing_server(ephemeral=False)
    default_sql = manager.run_admin_sql.call_args[0][0]
    assert "character_set_server = 'utf8mb4'" in default_sql
    assert "innodb_snapshot_isolation = OFF" in default_sql
    assert "innodb_flush_log_at_trx_commit = 0" not in default_sql

    manager.run_admin_sql.reset_mock()
    manager.configure_existing_server(ephemeral=True)
    ci_sql = manager.run_admin_sql.call_args[0][0]
    assert "innodb_flush_log_at_trx_commit = 0" in ci_sql
    assert "sync_binlog = 0" in ci_sql
    assert "innodb_buffer_pool_size = 536870912" in ci_sql
    assert "table_open_cache = 4000" in ci_sql


def test_configure_existing_server_skips_managed_mariadb() -> None:
    manager = MariaDBManager(MariaDBConfig(existing=False))
    manager.run_admin_sql = MagicMock()

    manager.configure_existing_server(ephemeral=True)

    manager.run_admin_sql.assert_not_called()
