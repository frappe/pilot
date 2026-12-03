from __future__ import annotations

from pathlib import Path

import pytest

from pilot.config.agent import AgentConfig
from pilot.config.central import CentralConfig, HostnameAlias
from pilot.config.common import CommonConfig
from pilot.config.letsencrypt import LetsEncryptConfig
from pilot.config.mariadb import MariaDBConfig
from pilot.config.postgres import PostgresConfig
from pilot.config.telemetry import TelemetryConfig
from pilot.exceptions import ConfigError


def test_path_resolves_next_to_benches_root(tmp_path: Path) -> None:
    assert CommonConfig.path(tmp_path) == tmp_path / "common_config.toml"


def test_read_missing_file_returns_defaults(tmp_path: Path) -> None:
    assert CommonConfig.read(tmp_path) == CommonConfig()


def test_write_then_read_round_trips(tmp_path: Path) -> None:
    config = CommonConfig(
        mariadb=MariaDBConfig(host="db.internal", port=3307, root_password="s3cret", admin_user="root"),
        postgres=PostgresConfig(host="pg.internal", port=5433, root_password="pgsecret"),
        letsencrypt=LetsEncryptConfig(email="ops@example.com"),
        central=CentralConfig(
            enabled=True,
            hostname_aliases=[
                HostnameAlias(
                    type="site",
                    pattern="site-*.par-1.frappe.cloud",
                    target="site1.local",
                )
            ],
        ),
        telemetry=TelemetryConfig(endpoint="https://datum.internal", token="s3cret"),
        jwks_url="https://issuer.example.com/jwks.json",
        jwks_audience="bench-fleet",
    )
    config.write(tmp_path)
    assert CommonConfig.read(tmp_path) == config


def test_read_ignores_stale_mariadb_instance_keys(tmp_path: Path) -> None:
    """Legacy MariaDB instance keys (from an older Pilot schema) are
    ignored, not rejected, when read back."""
    (tmp_path / "common_config.toml").write_text(
        '[mariadb]\nroot_password = "root"\ninstance = "old-bench"\n'
        'version = "10.6"\ndata_dir = "/var/lib/mysql-old-bench"\n'
    )
    config = CommonConfig.read(tmp_path)
    assert not hasattr(config.mariadb, "instance")
    assert config.mariadb.root_password == "root"


def test_read_ignores_stale_postgres_instance_keys(tmp_path: Path) -> None:
    (tmp_path / "common_config.toml").write_text(
        '[postgres]\nroot_password = "secret"\ninstance = "old-bench"\nversion = "15"\n'
    )
    config = CommonConfig.read(tmp_path)
    assert not hasattr(config.postgres, "instance")
    assert config.postgres.root_password == "secret"


def test_jwks_omitted_from_output_when_unset(tmp_path: Path) -> None:
    CommonConfig().write(tmp_path)
    assert "[admin]" not in CommonConfig.path(tmp_path).read_text()


def test_central_omitted_from_output_when_unset(tmp_path: Path) -> None:
    CommonConfig().write(tmp_path)
    assert "[central]" not in CommonConfig.path(tmp_path).read_text()


def test_telemetry_omitted_from_output_when_unset(tmp_path: Path) -> None:
    CommonConfig().write(tmp_path)
    assert "[datum]" not in CommonConfig.path(tmp_path).read_text()


def test_telemetry_is_shared_by_every_bench(tmp_path: Path) -> None:
    """Telemetry goes to one destination per host, so the config is not per-bench."""
    from pilot.config import BenchConfig

    benches_root = tmp_path / "benches"
    bench_root = benches_root / "main"
    bench_root.mkdir(parents=True)
    (bench_root / "bench.toml").write_text('[bench]\nname = "main"\npython = "3.11"\n')
    CommonConfig(telemetry=TelemetryConfig(endpoint="https://datum.internal", token="s3cret")).write(
        benches_root
    )

    config = BenchConfig.read(bench_root)

    assert config.telemetry.endpoint == "https://datum.internal"
    assert config.telemetry.is_enabled


@pytest.mark.parametrize(
    "config",
    [
        pytest.param(
            CommonConfig(
                mariadb=MariaDBConfig(
                    host="fdaa:1:2::3", port=3306, remote=True, agent_port=7790, agent_token="token"
                )
            ),
            id="remote",
        ),
        pytest.param(
            CommonConfig(
                mariadb=MariaDBConfig(port=3306, dedicated=True),
                agent=AgentConfig(token_hash="hash", client_address="fdaa:1:2::4"),
            ),
            id="dedicated-with-agent",
        ),
        pytest.param(CommonConfig(mariadb=MariaDBConfig(unassigned=True)), id="unassigned"),
    ],
)
def test_a_mariadb_on_its_own_vm_round_trips(tmp_path: Path, config: CommonConfig) -> None:
    config.write(tmp_path)
    assert CommonConfig.read(tmp_path) == config


def test_local_mariadb_writes_no_remote_or_agent_keys(tmp_path: Path) -> None:
    CommonConfig().write(tmp_path)
    text = CommonConfig.path(tmp_path).read_text()
    assert "agent_token" not in text
    assert "dedicated" not in text
    assert "unassigned" not in text
    assert "[agent]" not in text


@pytest.mark.parametrize(
    "changes",
    [
        {"existing": True},
        {"dedicated": True},
        {"unassigned": True},
        {"host": "localhost"},
        {"agent_token": ""},
    ],
)
def test_incomplete_remote_mariadb_is_refused(changes: dict) -> None:
    values = {"host": "fdaa::3", "remote": True, "agent_token": "token"}
    with pytest.raises(ConfigError):
        MariaDBConfig(**{**values, **changes}).validate()


def test_an_unassigned_host_takes_no_other_kind_of_server() -> None:
    MariaDBConfig(unassigned=True).validate()
    with pytest.raises(ConfigError, match=r"only one of .*mariadb\.unassigned"):
        MariaDBConfig(existing=True, unassigned=True).validate()
