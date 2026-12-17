from __future__ import annotations

import json
from pathlib import Path

import pytest

from pilot.commands.sites.set_config import SetSiteConfigCommand
from pilot.exceptions import BenchError
from pilot.internal.cli.dispatch import is_frappe_passthrough
from pilot.internal.cli.registry import build_parser, command_names
from tests.pilot.commands.test_commands import make_bench


def _create_site_dir(bench, name: str, initial: dict | None = None) -> Path:
    site_dir = bench.sites_path / name
    site_dir.mkdir(parents=True)
    config_path = site_dir / "site_config.json"
    config_path.write_text(json.dumps(initial or {"db_name": "test_db"}))
    return config_path


def test_set_site_config_writes_typed_values_and_leaves_frappe_set_config_passthrough(tmp_path: Path) -> None:
    assert "set-site-config" in command_names()
    assert is_frappe_passthrough(["set-config", "-g", "developer_mode", "1"])

    bench = make_bench(tmp_path)
    config_path = _create_site_dir(bench, "demo.localhost", {"db_name": "demo_db"})

    SetSiteConfigCommand(
        bench=bench,
        site_name="demo.localhost",
        assignments=[
            "allow_tests=true",
            "storage_v2=1",
            "host_name=http://demo.localhost:8000",
            'mail={"verify_ssl": 0}',
        ],
    ).run()

    assert json.loads(config_path.read_text()) == {
        "db_name": "demo_db",
        "allow_tests": True,
        "storage_v2": 1,
        "host_name": "http://demo.localhost:8000",
        "mail": {"verify_ssl": 0},
    }


@pytest.mark.parametrize(
    ("assignments", "match"),
    [
        (["missing_equals"], "Expected key=value"),
        (["=value"], "Empty config key"),
        (["key="], "Empty config value"),
        (["a=1", "a=2"], "Duplicate config key"),
        (["allow_tests=False"], "Use JSON 'false'"),
        (["allow_tests=None"], "Use JSON 'null'"),
        (["limit=NaN"], "Invalid JSON value"),
        (["limit=Infinity"], "Invalid JSON value"),
        (["limit=1e400"], "Non-finite number"),
        (['mail={"verify_ssl": 0,}'], "Invalid JSON for 'mail'"),
        (["mail={'verify_ssl': 0}"], "Invalid JSON for 'mail'"),
        (["hosts=[a, b]"], "Invalid JSON for 'hosts'"),
        (['name="unterminated'], "Invalid JSON for 'name'"),
        (["db_name=other"], "managed by Pilot"),
        (["db_ssl_ca=/tmp/ca.pem"], "managed by Pilot"),
        (["db_schema=other"], "managed by Pilot"),
        (["pilot_auth_token=fake"], "managed by Pilot"),
        (["pilot_unfinished_installs=[]"], "managed by Pilot"),
        (["encryption_key=fake"], "managed by Pilot"),
    ],
)
def test_set_site_config_rejects_bad_assignments_and_protected_keys(
    tmp_path: Path, assignments: list[str], match: str
) -> None:
    bench = make_bench(tmp_path)
    with pytest.raises(BenchError, match="does not exist"):
        SetSiteConfigCommand(bench=bench, site_name="ghost.localhost", assignments=["allow_tests=true"]).run()

    _create_site_dir(bench, "demo.localhost")
    with pytest.raises(BenchError, match=match):
        SetSiteConfigCommand(bench=bench, site_name="demo.localhost", assignments=assignments).run()


def test_new_site_cli_parses_repeatable_set_config_before_or_after_site_name() -> None:
    parser = build_parser("new-site")

    after = parser.parse_args(
        ["new-site", "ci.localhost", "--disable-scheduler", "--set-config", "a=1", "--set-config", "b=true"]
    )
    assert after.site_name == "ci.localhost"
    assert after.disable_scheduler is True
    assert after.set_config == ["a=1", "b=true"]

    before = parser.parse_args(["new-site", "--set-config", "a=1", "--set-config", "b=true", "ci.localhost"])
    assert before.site_name == "ci.localhost"
    assert before.set_config == ["a=1", "b=true"]
