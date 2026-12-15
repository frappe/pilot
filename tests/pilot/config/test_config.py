import copy
import tomllib
from pathlib import Path

import pytest

from pilot.config import (
    BenchConfig,
    FirewallRule,
    PostgresConfig,
    ProductionConfig,
    WafCondition,
    WafRule,
)
from pilot.config.common import CommonConfig
from pilot.config.worker import WorkerGroup
from pilot.exceptions import ConfigError

FIXTURES_DIR = Path(__file__).parent.parent.parent / "fixtures"


def load_from_dict(data: dict, common: CommonConfig | None = None) -> BenchConfig:
    config = BenchConfig._from_dict(data, common=common)
    config.validate()
    return config


MINIMAL_VALID_DATA: dict = {
    "bench": {"name": "test-bench", "python": "3.14"},
    "apps": [{"name": "frappe", "repo": "https://github.com/frappe/frappe", "branch": "version-16"}],
    "redis": {"cache_port": 13000, "queue_port": 11000},
    "admin": {"domain": "admin.test.localhost"},
}


def test_load_minimal_config() -> None:
    config = BenchConfig.from_file(FIXTURES_DIR / "minimal.toml")

    assert config.name == "test-bench"
    assert config.python_version == "3.14"

    assert len(config.apps) == 1
    assert config.apps[0].name == "frappe"
    assert config.apps[0].repo == "https://github.com/frappe/frappe"
    assert config.apps[0].branch == "version-16"

    assert config.redis.cache_port == 13000
    assert config.redis.queue_port == 11000


def test_framework_app_is_first() -> None:
    config = BenchConfig.from_file(FIXTURES_DIR / "minimal.toml")
    assert config.framework_app.name == "frappe"


def test_framework_app_defaults_when_no_apps() -> None:
    data = copy.deepcopy(MINIMAL_VALID_DATA)
    data["apps"] = []
    config = BenchConfig._from_dict(data)
    assert config.framework_app.name == "frappe"


def test_app_by_name_found() -> None:
    config = BenchConfig.from_file(FIXTURES_DIR / "minimal.toml")
    app = config.get_app_by_name("frappe")
    assert app.name == "frappe"


def test_app_by_name_not_found() -> None:
    config = BenchConfig.from_file(FIXTURES_DIR / "minimal.toml")
    with pytest.raises(KeyError):
        config.get_app_by_name("nonexistent")


def test_config_without_apps_is_valid() -> None:
    data = copy.deepcopy(MINIMAL_VALID_DATA)
    data["apps"] = []
    config = load_from_dict(data)
    assert config.apps == []


def test_watch_apps_js_defaults_to_enabled() -> None:
    config = load_from_dict(copy.deepcopy(MINIMAL_VALID_DATA))
    assert config.watch_apps_js is True


def test_watch_apps_js_can_be_disabled() -> None:
    data = copy.deepcopy(MINIMAL_VALID_DATA)
    data["bench"]["watch_apps_js"] = False
    config = load_from_dict(data)
    assert config.watch_apps_js is False


def test_toml_writer_includes_watch_apps_js() -> None:
    config = BenchConfig._from_dict(copy.deepcopy(MINIMAL_VALID_DATA))
    config.watch_apps_js = True
    toml = config.dumps()
    assert "watch_apps_js = true" in toml


def test_reload_python_defaults_to_enabled() -> None:
    config = load_from_dict(copy.deepcopy(MINIMAL_VALID_DATA))
    assert config.reload_python is True


def test_reload_python_can_be_disabled() -> None:
    data = copy.deepcopy(MINIMAL_VALID_DATA)
    data["bench"]["reload_python"] = False
    config = load_from_dict(data)
    assert config.reload_python is False


def test_toml_writer_includes_reload_python() -> None:
    config = BenchConfig._from_dict(copy.deepcopy(MINIMAL_VALID_DATA))
    config.reload_python = True
    toml = config.dumps()
    assert "reload_python = true" in toml


def test_watch_admin_js_defaults_to_disabled() -> None:
    config = load_from_dict(copy.deepcopy(MINIMAL_VALID_DATA))
    assert config.watch_admin_js is False


def test_watch_admin_js_can_be_enabled() -> None:
    data = copy.deepcopy(MINIMAL_VALID_DATA)
    data["bench"]["watch_admin_js"] = True
    config = load_from_dict(data)
    assert config.watch_admin_js is True


def test_toml_writer_includes_watch_admin_js() -> None:
    config = BenchConfig._from_dict(copy.deepcopy(MINIMAL_VALID_DATA))
    config.watch_admin_js = True
    toml = config.dumps()
    assert "watch_admin_js = true" in toml


def test_removed_allow_developer_mode_is_still_accepted() -> None:
    data = copy.deepcopy(MINIMAL_VALID_DATA)
    data["bench"]["allow_developer_mode"] = True
    assert BenchConfig.unknown_config_paths(data) == []


def test_code_editor_is_on_by_default() -> None:
    config = load_from_dict(copy.deepcopy(MINIMAL_VALID_DATA))
    assert config.enable_code_editor is True


def test_code_editor_can_be_turned_off() -> None:
    data = copy.deepcopy(MINIMAL_VALID_DATA)
    data["bench"]["enable_code_editor"] = False
    config = load_from_dict(data)
    assert config.enable_code_editor is False
    assert "enable_code_editor = false" in config.dumps()


def test_rule_1_required_fields_bench_name_missing() -> None:
    data = copy.deepcopy(MINIMAL_VALID_DATA)
    del data["bench"]["name"]
    with pytest.raises(ConfigError) as exc_info:
        load_from_dict(data)
    assert "bench.name" in str(exc_info.value)


def test_rule_2_bench_name_invalid() -> None:
    data = copy.deepcopy(MINIMAL_VALID_DATA)
    data["bench"]["name"] = "123-invalid"
    with pytest.raises(ConfigError) as exc_info:
        load_from_dict(data)
    assert "bench.name" in str(exc_info.value)


def test_rule_4_duplicate_app_names() -> None:
    data = copy.deepcopy(MINIMAL_VALID_DATA)
    data["apps"].append(
        {"name": "frappe", "repo": "https://github.com/frappe/frappe", "branch": "version-16"}
    )
    with pytest.raises(ConfigError) as exc_info:
        load_from_dict(data)
    assert "frappe" in str(exc_info.value)
    assert "app" in str(exc_info.value).lower()


def test_rule_8_redis_ports_out_of_range() -> None:
    data = copy.deepcopy(MINIMAL_VALID_DATA)
    data["redis"]["cache_port"] = 500
    with pytest.raises(ConfigError) as exc_info:
        load_from_dict(data)
    assert "redis.cache_port" in str(exc_info.value)


def test_rule_8_redis_ports_must_be_distinct() -> None:
    data = copy.deepcopy(MINIMAL_VALID_DATA)
    data["redis"]["queue_port"] = 13000  # same as cache_port
    with pytest.raises(ConfigError) as exc_info:
        load_from_dict(data)
    assert "redis.cache_port" in str(exc_info.value) or "redis.queue_port" in str(exc_info.value)


def test_worker_queue_names_cannot_carry_a_service_directive() -> None:
    """Queue names are rendered into a systemd ExecStart and a supervisor stanza."""
    data = copy.deepcopy(MINIMAL_VALID_DATA)
    data["workers"] = [{"queues": ["default\nExecStart=/tmp/pwn.sh"], "count": 1}]
    with pytest.raises(ConfigError) as exc_info:
        load_from_dict(data)
    assert "workers[0].queues" in str(exc_info.value)


def test_rule_9_worker_counts_must_be_positive() -> None:
    data = copy.deepcopy(MINIMAL_VALID_DATA)
    data["workers"] = [{"queues": ["default"], "count": 0}]
    with pytest.raises(ConfigError) as exc_info:
        load_from_dict(data)
    assert "workers[0].count" in str(exc_info.value)


def test_rule_11_invalid_letsencrypt_email() -> None:
    from pilot.config.letsencrypt import LetsEncryptConfig

    common = CommonConfig(letsencrypt=LetsEncryptConfig(email="not-an-email"))
    with pytest.raises(ConfigError) as exc_info:
        load_from_dict(copy.deepcopy(MINIMAL_VALID_DATA), common=common)
    assert "letsencrypt.email" in str(exc_info.value)


def test_redis_version_accepted() -> None:
    data = copy.deepcopy(MINIMAL_VALID_DATA)
    data["redis"]["version"] = "7"
    config = load_from_dict(data)
    assert config.redis.version == "7"


def test_redis_version_defaults_to_none() -> None:
    config = BenchConfig.from_file(FIXTURES_DIR / "minimal.toml")
    assert config.redis.version is None


def test_redisearch_is_on_by_default_and_left_out_of_bench_toml() -> None:
    config = BenchConfig.from_file(FIXTURES_DIR / "minimal.toml")
    assert config.redis.redisearch is True
    assert "redisearch" not in config.dumps()


def test_postgres_defaults_when_section_absent() -> None:
    config = load_from_dict(copy.deepcopy(MINIMAL_VALID_DATA))
    assert config.postgres.host == "localhost"
    assert config.postgres.port == PostgresConfig().port
    assert config.postgres.admin_user == "postgres"
    assert config.postgres.root_password == ""


def test_postgres_section_roundtrip() -> None:
    from pilot.config.postgres import PostgresConfig

    common = CommonConfig(
        postgres=PostgresConfig(host="db.internal", port=5433, admin_user="pgroot", root_password="secret")
    )
    config = load_from_dict(copy.deepcopy(MINIMAL_VALID_DATA), common=common)
    assert config.postgres.host == "db.internal"
    assert config.postgres.port == 5433
    # postgres now lives in common_config.toml, not bench.toml.
    assert "[postgres]" not in config.dumps()


def test_invalid_postgres_port_rejected() -> None:
    from pilot.config.postgres import PostgresConfig

    common = CommonConfig(postgres=PostgresConfig(port=0))
    with pytest.raises(ConfigError) as exc_info:
        load_from_dict(copy.deepcopy(MINIMAL_VALID_DATA), common=common)
    assert "postgres.port" in str(exc_info.value)


def test_invalid_redis_version() -> None:
    data = copy.deepcopy(MINIMAL_VALID_DATA)
    data["redis"]["version"] = "not-a-version"
    config = BenchConfig._from_dict(data)
    with pytest.raises(ConfigError) as exc_info:
        config.validate()
    assert "redis.version" in str(exc_info.value)


def test_invalid_build_memory_limit_rejected() -> None:
    data = copy.deepcopy(MINIMAL_VALID_DATA)
    data["build"] = {"memory_limit_mb": -1}
    config = BenchConfig._from_dict(data)
    with pytest.raises(ConfigError) as exc_info:
        config.validate()
    assert "build.memory_limit_mb" in str(exc_info.value)


def test_boolean_build_memory_limit_rejected() -> None:
    data = copy.deepcopy(MINIMAL_VALID_DATA)
    data["build"] = {"memory_limit_mb": True}
    config = BenchConfig._from_dict(data)
    with pytest.raises(ConfigError) as exc_info:
        config.validate()
    assert "build.memory_limit_mb" in str(exc_info.value)


def test_branches_defaults_to_empty_list() -> None:
    config = BenchConfig.from_file(FIXTURES_DIR / "minimal.toml")
    assert config.apps[0].branches == []


def test_branches_parses_from_toml() -> None:
    data = copy.deepcopy(MINIMAL_VALID_DATA)
    data["apps"][0]["branch"] = "main"
    data["apps"][0]["branches"] = ["main", "develop"]
    config = load_from_dict(data)
    assert config.apps[0].branch == "main"
    assert config.apps[0].branches == ["main", "develop"]


def test_branches_active_branch_must_be_in_list() -> None:
    data = copy.deepcopy(MINIMAL_VALID_DATA)
    data["apps"][0]["branch"] = "version-16"
    data["apps"][0]["branches"] = ["main", "develop"]
    config = BenchConfig._from_dict(data)
    with pytest.raises(ConfigError) as exc_info:
        config.validate()
    assert "version-16" in str(exc_info.value)
    assert "branches" in str(exc_info.value)


def test_branches_active_branch_in_list_passes() -> None:
    data = copy.deepcopy(MINIMAL_VALID_DATA)
    data["apps"][0]["branch"] = "develop"
    data["apps"][0]["branches"] = ["main", "develop"]
    config = load_from_dict(data)
    assert config.apps[0].branch == "develop"
    assert config.apps[0].branches == ["main", "develop"]


def test_branches_single_branch_no_list_is_valid() -> None:
    data = copy.deepcopy(MINIMAL_VALID_DATA)
    data["apps"][0]["branch"] = "some-custom-branch"
    config = load_from_dict(data)
    assert config.apps[0].branch == "some-custom-branch"
    assert config.apps[0].branches == []


def test_production_defaults() -> None:
    p = ProductionConfig()
    assert p.process_manager == ""
    assert p.enabled is False


def test_production_parse_new_format_supervisor() -> None:
    data = copy.deepcopy(MINIMAL_VALID_DATA)
    data["production"] = {"enabled": True, "process_manager": "supervisor"}
    config = load_from_dict(data)
    assert config.production.process_manager == "supervisor"
    assert config.production.enabled is True


def test_production_parse_new_format_systemd() -> None:
    data = copy.deepcopy(MINIMAL_VALID_DATA)
    data["production"] = {"enabled": True, "process_manager": "systemd"}
    config = load_from_dict(data)
    assert config.production.process_manager == "systemd"
    assert config.production.enabled is True


def test_production_parse_new_format_disabled() -> None:
    data = copy.deepcopy(MINIMAL_VALID_DATA)
    data["production"] = {"enabled": False}
    config = load_from_dict(data)
    assert config.production.process_manager == ""
    assert config.production.enabled is False


def test_production_supervisord_alias_normalized() -> None:
    data = copy.deepcopy(MINIMAL_VALID_DATA)
    data["production"] = {"enabled": True, "process_manager": "supervisord"}
    config = load_from_dict(data)
    assert config.production.process_manager == "supervisor"


def test_production_legacy_process_manager_implies_enabled() -> None:
    data = copy.deepcopy(MINIMAL_VALID_DATA)
    data["production"] = {"process_manager": "supervisor", "nginx": True}
    config = load_from_dict(data)
    assert config.production.process_manager == "supervisor"
    assert config.production.enabled is True


def test_production_legacy_process_manager_none_disables() -> None:
    data = copy.deepcopy(MINIMAL_VALID_DATA)
    data["production"] = {"process_manager": "none"}
    config = load_from_dict(data)
    assert config.production.process_manager == ""
    assert config.production.enabled is False


def test_production_legacy_lightweight_systemd() -> None:
    data = copy.deepcopy(MINIMAL_VALID_DATA)
    data["production"] = {"enabled": True, "lightweight": True}
    config = load_from_dict(data)
    assert config.production.process_manager == "systemd"
    assert config.production.enabled is True


def test_production_legacy_companion_manager_dropped() -> None:
    data = copy.deepcopy(MINIMAL_VALID_DATA)
    data["production"] = {
        "enabled": True,
        "process_manager": "systemd",
        "use_companion_manager": True,
    }
    data["admin"] = {"domain": "admin.example.com"}
    config = load_from_dict(data)
    assert config.production.process_manager == "systemd"
    assert "use_companion_manager" not in config.dumps()


def test_production_missing_section_defaults() -> None:
    data = copy.deepcopy(MINIMAL_VALID_DATA)
    config = load_from_dict(data)
    assert config.production.process_manager == ""
    assert config.production.enabled is False


def test_production_enabled_requires_process_manager() -> None:
    data = copy.deepcopy(MINIMAL_VALID_DATA)
    data["production"] = {"enabled": True}
    data["admin"] = {"domain": "admin.example.com"}
    with pytest.raises(ConfigError):
        load_from_dict(data)


def test_production_sandbox_round_trips() -> None:
    data = copy.deepcopy(MINIMAL_VALID_DATA)
    data["production"] = {"enabled": True, "process_manager": "systemd", "sandbox": True}
    config = load_from_dict(tomllib.loads(load_from_dict(data).dumps()))
    assert config.production.sandbox is True


def test_production_sandbox_is_unset_and_unwritten_by_default() -> None:
    config = load_from_dict(copy.deepcopy(MINIMAL_VALID_DATA))
    assert config.production.sandbox is None
    assert "sandbox" not in config.dumps()


def test_an_explicit_false_is_written_and_kept() -> None:
    data = copy.deepcopy(MINIMAL_VALID_DATA)
    data["production"] = {"enabled": True, "process_manager": "systemd", "sandbox": False}
    written = tomllib.loads(load_from_dict(data).dumps())
    assert written["production"]["sandbox"] is False
    assert load_from_dict(written).production.is_sandboxed is False


@pytest.mark.parametrize(
    "production, expected",
    [
        ({"enabled": True, "process_manager": "systemd"}, False),
        ({"enabled": True, "process_manager": "supervisor"}, False),
        ({"enabled": False}, False),
        ({"enabled": True, "process_manager": "systemd", "sandbox": False}, False),
        ({"enabled": True, "process_manager": "systemd", "sandbox": True}, True),
    ],
)
def test_only_a_bench_that_sets_the_sandbox_is_sandboxed(production: dict, expected: bool) -> None:
    data = copy.deepcopy(MINIMAL_VALID_DATA)
    data["production"] = production
    data["admin"] = {"domain": "admin.example.com"}
    assert load_from_dict(data).production.is_sandboxed is expected


def test_production_sandbox_needs_systemd() -> None:
    data = copy.deepcopy(MINIMAL_VALID_DATA)
    data["production"] = {"enabled": True, "process_manager": "supervisor", "sandbox": True}
    with pytest.raises(ConfigError, match="systemd"):
        load_from_dict(data)


def test_production_sandbox_refuses_a_table() -> None:
    data = copy.deepcopy(MINIMAL_VALID_DATA)
    data["production"] = {"enabled": True, "process_manager": "systemd", "sandbox": {"enabled": False}}
    with pytest.raises(ConfigError, match="true or false"):
        load_from_dict(data)


def test_production_sandbox_can_be_set_before_production_is() -> None:
    data = copy.deepcopy(MINIMAL_VALID_DATA)
    data["production"] = {"enabled": False, "sandbox": True}
    assert load_from_dict(data).production.sandbox is True


def test_lite_defaults_to_off() -> None:
    lite = load_from_dict(copy.deepcopy(MINIMAL_VALID_DATA)).lite_mode
    assert lite.enabled is False
    assert lite.restart_after_requests == 5000
    assert lite.restart_after_jobs == 500
    assert lite.restart_idle_seconds == 300
    assert lite.request_drain_seconds == 60
    assert lite.job_drain_seconds == 600


def test_lite_round_trips() -> None:
    data = copy.deepcopy(MINIMAL_VALID_DATA)
    data["lite_mode"] = {"enabled": True, "restart_after_requests": 8000, "job_drain_seconds": 900}
    config = load_from_dict(data)
    assert config.lite_mode.enabled is True
    assert config.lite_mode.restart_after_requests == 8000
    assert config.lite_mode.job_drain_seconds == 900
    section = config.dumps().split("[lite_mode]")[1].split("[")[0]
    assert "restart_after_requests = 8000" in section
    assert "job_drain_seconds = 900" in section


def test_toml_writer_omits_lite_section_when_off() -> None:
    assert "[lite_mode]" not in load_from_dict(copy.deepcopy(MINIMAL_VALID_DATA)).dumps()


def test_lite_restart_limits_may_be_zero_but_not_negative() -> None:
    data = copy.deepcopy(MINIMAL_VALID_DATA)
    data["lite_mode"] = {"enabled": True, "restart_after_requests": 0, "restart_after_jobs": 0}
    assert load_from_dict(data).lite_mode.restart_after_requests == 0

    data["lite_mode"] = {"enabled": True, "restart_after_jobs": -1}
    with pytest.raises(ConfigError):
        load_from_dict(data)


def test_lite_drains_must_be_positive() -> None:
    data = copy.deepcopy(MINIMAL_VALID_DATA)
    data["lite_mode"] = {"enabled": True, "job_drain_seconds": 0}
    with pytest.raises(ConfigError):
        load_from_dict(data)


def test_worker_queues_are_deduped_across_groups() -> None:
    data = copy.deepcopy(MINIMAL_VALID_DATA)
    data["workers"] = [
        {"queues": ["default", "short"], "count": 2},
        {"queues": ["long", "default"], "count": 1},
    ]
    assert load_from_dict(data).workers.queues == ["default", "short", "long"]


def test_toml_writer_production_emits_enabled_and_pm() -> None:
    data = copy.deepcopy(MINIMAL_VALID_DATA)
    data["production"] = {"enabled": True, "process_manager": "supervisor"}
    config = load_from_dict(data)
    toml = config.dumps()
    assert "enabled = true" in toml.split("[production]")[1].split("[")[0]
    assert 'process_manager = "supervisor"' in toml
    assert "nginx" not in toml.split("[production]")[1].split("[")[0]
    assert "lightweight" not in toml


def test_toml_writer_production_disabled_omits_pm() -> None:
    data = copy.deepcopy(MINIMAL_VALID_DATA)
    config = load_from_dict(data)
    section = config.dumps().split("[production]")[1].split("[")[0]
    assert "enabled = false" in section
    assert "process_manager" not in section


def test_admin_tls_roundtrip() -> None:
    data = copy.deepcopy(MINIMAL_VALID_DATA)
    data["admin"] = {"domain": "admin.example.com", "tls": False}
    config = load_from_dict(data)
    assert config.admin.tls is False
    assert "tls = false" in config.dumps()


@pytest.mark.parametrize(
    "section,field,url",
    [
        ("admin", "jwks_url", "http://169.254.169.254/token"),
        ("telemetry", "endpoint", "file:///etc/shadow"),
        ("llm", "api_base", "http://user:password@llm.example.com/v1"),
    ],
)
def test_endpoints_this_bench_fetches_refuse_unsafe_urls(section: str, field: str, url: str) -> None:
    config = BenchConfig._from_dict(copy.deepcopy(MINIMAL_VALID_DATA))
    setattr(getattr(config, section), field, url)
    with pytest.raises(ConfigError):
        config.validate()


def test_a_private_llm_endpoint_stays_allowed() -> None:
    config = BenchConfig._from_dict(copy.deepcopy(MINIMAL_VALID_DATA))
    config.llm.api_base = "http://127.0.0.1:11434/v1"
    config.validate()


def test_admin_allow_bench_management_defaults_to_true_on_a_dev_checkout() -> None:
    config = load_from_dict(copy.deepcopy(MINIMAL_VALID_DATA))
    assert config.admin.allow_bench_management is True
    assert "allow_bench_management = true" in config.dumps()


def test_admin_allow_bench_management_defaults_to_false_on_a_release_install(monkeypatch) -> None:
    import pilot

    monkeypatch.setattr(pilot, "is_dev_build", False)
    config = load_from_dict(copy.deepcopy(MINIMAL_VALID_DATA))
    assert config.admin.allow_bench_management is False
    assert "allow_bench_management = false" in config.dumps()


def test_admin_allow_bench_management_can_be_disabled() -> None:
    data = copy.deepcopy(MINIMAL_VALID_DATA)
    data["admin"] = {"domain": "admin.example.com", "allow_bench_management": False}
    config = load_from_dict(data)
    assert config.admin.allow_bench_management is False
    assert "allow_bench_management = false" in config.dumps()


def test_admin_internal_port_is_port_plus_one() -> None:
    from pilot.config import AdminConfig

    assert AdminConfig(port=8002).internal_port == 8003
    assert AdminConfig(port=9100).internal_port == 9101


def test_db_type_defaults_to_mariadb() -> None:
    config = load_from_dict(copy.deepcopy(MINIMAL_VALID_DATA))
    assert config.db_type == "mariadb"


def test_db_type_postgres_roundtrip() -> None:
    data = copy.deepcopy(MINIMAL_VALID_DATA)
    data["bench"]["db_type"] = "postgres"
    config = load_from_dict(data)
    assert config.db_type == "postgres"
    assert 'db_type = "postgres"' in config.dumps()


def test_db_type_sqlite_roundtrip() -> None:
    data = copy.deepcopy(MINIMAL_VALID_DATA)
    data["bench"]["db_type"] = "sqlite"
    config = load_from_dict(data)
    assert config.db_type == "sqlite"
    assert 'db_type = "sqlite"' in config.dumps()


def test_invalid_db_type_rejected() -> None:
    data = copy.deepcopy(MINIMAL_VALID_DATA)
    data["bench"]["db_type"] = "mongodb"
    with pytest.raises(ConfigError) as exc_info:
        load_from_dict(data)
    assert "bench.db_type" in str(exc_info.value)


def test_firewall_defaults_to_off_and_open() -> None:
    config = load_from_dict(copy.deepcopy(MINIMAL_VALID_DATA))
    assert config.firewall.enabled is False
    assert config.firewall.default == "allow"
    assert config.firewall.rules == []


def test_firewall_parses_rules() -> None:
    data = copy.deepcopy(MINIMAL_VALID_DATA)
    data["firewall"] = {
        "enabled": True,
        "default": "deny",
        "rules": [
            {"ip": "203.0.113.4", "action": "deny", "description": "bad"},
            {"ip": "2001:db8::/32", "action": "allow"},
        ],
    }
    config = load_from_dict(data)
    assert config.firewall.enabled is True
    assert config.firewall.default == "deny"
    assert [(r.ip, r.action) for r in config.firewall.rules] == [
        ("203.0.113.4", "deny"),
        ("2001:db8::/32", "allow"),
    ]


def test_firewall_accepts_ipv4_ipv6_and_cidr() -> None:
    for ip in ("203.0.113.4", "10.0.0.0/8", "2001:db8::1", "2001:db8::/32", "::1"):
        data = copy.deepcopy(MINIMAL_VALID_DATA)
        data["firewall"] = {"rules": [{"ip": ip, "action": "deny"}]}
        load_from_dict(data)  # must not raise


def test_firewall_rejects_bad_ip() -> None:
    data = copy.deepcopy(MINIMAL_VALID_DATA)
    data["firewall"] = {"rules": [{"ip": "not-an-ip", "action": "deny"}]}
    with pytest.raises(ConfigError):
        load_from_dict(data)


def test_firewall_rejects_bad_action_and_default() -> None:
    data = copy.deepcopy(MINIMAL_VALID_DATA)
    data["firewall"] = {"rules": [{"ip": "203.0.113.4", "action": "drop"}]}
    with pytest.raises(ConfigError):
        load_from_dict(data)
    data["firewall"] = {"default": "maybe", "rules": []}
    with pytest.raises(ConfigError):
        load_from_dict(data)


def test_firewall_toml_round_trip() -> None:
    data = copy.deepcopy(MINIMAL_VALID_DATA)
    data["firewall"] = {
        "enabled": True,
        "default": "deny",
        "rules": [{"ip": "203.0.113.4", "action": "deny", "description": "note"}],
    }
    config = load_from_dict(data)
    import tomllib

    reparsed = BenchConfig._from_dict(tomllib.loads(config.dumps()))
    reparsed.validate()
    assert reparsed.firewall.enabled is True
    assert reparsed.firewall.default == "deny"
    assert reparsed.firewall.rules[0].ip == "203.0.113.4"
    assert reparsed.firewall.rules[0].description == "note"


def test_firewall_section_omitted_when_off_and_empty() -> None:
    config = load_from_dict(copy.deepcopy(MINIMAL_VALID_DATA))
    assert "[firewall]" not in config.dumps()


def test_every_field_survives_a_round_trip(tmp_path: Path) -> None:
    """Regression guard: a field or section added to BenchConfig without being
    wired into both _from_dict and to_toml_dict should fail here immediately.

    nginx and monitor are deliberately excluded - both are fixed and never
    read from bench.toml.
    """
    config = BenchConfig.default("roundtrip-bench")

    config.python_version = "3.13"
    config.http_port = 8123
    config.socketio_port = 9123
    config.socketio_backend = "python"
    config.watch_apps_js = True
    config.reload_python = True
    config.watch_admin_js = True
    config.db_type = "postgres"
    config.default_branch = "develop"
    config.apps[0].branches = ["version-16", "develop"]

    config.mariadb.host = "db.example.com"
    config.mariadb.port = 3307
    config.mariadb.root_password = "mariadb-secret"
    config.mariadb.admin_user = "custom_root"
    config.mariadb.socket_path = "/tmp/mariadb.sock"
    config.mariadb.existing = True

    config.postgres.host = "pg.example.com"
    config.postgres.port = 5433
    config.postgres.root_password = "postgres-secret"
    config.postgres.admin_user = "custom_pg"
    config.postgres.existing = True

    config.redis.cache_port = 13001
    config.redis.queue_port = 11001
    config.redis.version = "7.2"
    config.redis.redisearch = False

    config.workers.groups = [WorkerGroup(queues=["default", "short"], count=3)]

    config.production.enabled = True
    config.production.process_manager = "systemd"

    config.gunicorn.workers = 9
    config.gunicorn.threads = 17
    config.gunicorn.timeout = 121
    config.gunicorn.worker_class = "sync"
    config.gunicorn.max_requests = 2001
    config.gunicorn.max_requests_jitter = 501
    config.gunicorn.malloc_arena_max = 4
    config.sqlite.busy_timeout_seconds = 30
    config.sqlite.synchronous = "NORMAL"
    config.sqlite.cache_size_kb = 65536
    config.sqlite.mmap_size = 268435456
    config.sqlite.temp_store = "MEMORY"
    config.sqlite.wal_autocheckpoint = 1000
    config.sqlite.journal_size_limit = 104857600

    config.letsencrypt.email = "ops@example.com"
    config.letsencrypt.webroot_path = Path("/custom/webroot")

    config.admin.port = 7001
    config.admin.timeout = 181
    config.admin.enabled = True
    config.admin.password = "admin-secret"
    config.admin.jwt_secret = "jwt-secret"
    config.admin.jwks_url = "https://issuer.example.com/jwks.json"
    config.admin.jwks_audience = "bench-fleet"
    config.admin.domain = "admin.example.com"
    config.admin.tls = True
    config.admin.allow_bench_management = False

    config.central.enabled = True

    config.firewall.enabled = True
    config.firewall.default = "deny"
    config.firewall.rules = [FirewallRule(ip="203.0.113.4", action="deny", description="note")]

    config.waf.enabled = True
    config.waf.mode = "On"
    config.waf.paranoia = 2
    config.waf.inbound_threshold = 7
    config.waf.body_limit = "60m"
    config.waf.inspect_responses = True
    config.waf.exclusions = ["941100"]
    config.waf.exempt_paths = ["/health"]
    config.waf.custom_rules = [
        WafRule(
            name="block-bad-agent",
            action="block",
            match="all",
            enabled=True,
            conditions=[WafCondition(field="user_agent", operator="contains", value="badbot")],
        )
    ]

    config.s3.access_key = "AKIAEXAMPLE"
    config.s3.secret_key = "s3-secret"
    config.s3.bucket = "backups"
    config.s3.provider = "aws"
    config.s3.region = "us-east-1"

    config.llm.provider = "self-hosted"
    config.llm.api_key = "sk-llm-secret"
    config.llm.model = "my-served-model"
    config.llm.max_tokens = 2048
    config.llm.api_base = "http://vllm:8000/v1"

    config.build.memory_limit_mb = 2048

    # mariadb/postgres/letsencrypt/admin.jwks_* are host-shared state in
    # common_config.toml, one level above the bench directory - nest under
    # tmp_path so this test's common config never leaks into another test's.
    bench_dir = tmp_path / "benches" / "roundtrip-bench"
    bench_dir.mkdir(parents=True)
    config.write(bench_dir)
    reloaded = BenchConfig.read(bench_dir)

    assert reloaded == config

