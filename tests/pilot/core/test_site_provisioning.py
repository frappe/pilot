"""Cert issuance during site provisioning must not disturb sibling vhosts."""

from __future__ import annotations

import json
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest

from pilot.config import BenchConfig, RoutePolicy, S3Config, SiteConfig
from pilot.config.site import email_sender_name
from pilot.core.bench import Bench
from pilot.core.site import Site
from pilot.core.site.provisioning import SiteProvisioner

_BASE_DATA: dict = {
    "bench": {"name": "test-bench", "python": "3.14"},
    "apps": [{"name": "frappe", "repo": "https://github.com/frappe/frappe", "branch": "version-16"}],
    "mariadb": {"root_password": "root"},
    "redis": {"cache_port": 13000, "queue_port": 11000},
    "production": {"enabled": True},
}


def _provisioner(tmp_path: Path, skip_assets: bool = False) -> SiteProvisioner:
    bench = Bench(BenchConfig._from_dict(_BASE_DATA), tmp_path)
    bench.config.letsencrypt.email = "ops@example.com"
    return SiteProvisioner(bench, "site1.example.com", ["frappe"], "admin", "mariadb", skip_assets)


@pytest.mark.parametrize("case", ["new", "existing", "partial", "incomplete", "unconfigured"])
def test_new_sites_inherit_bench_storage_credentials(tmp_path: Path, case: str) -> None:
    # Distinct dummy values catch incorrect translations from Pilot's S3 field names.
    provisioner = _provisioner(tmp_path)
    provisioner.bench.config.admin.allow_site_to_pilot_communication = False
    defaults = {
        "access_key_id": "bench-access",
        "secret_access_key": "bench-secret",
        "bucket": "bench-backups",
        "region": "eu-west-1",
        "endpoint_url": "https://s3.example.com",
    }
    if case != "unconfigured":
        provisioner.bench.config.s3 = S3Config(
            access_key="bench-access",
            secret_key="" if case == "incomplete" else "bench-secret",
            bucket="bench-backups",
            provider="aws",
            region="eu-west-1",
            endpoint_url="https://s3.example.com",
        )

    initial = {"db_name": "site1", "custom_setting": "preserved"}
    if case in {"existing", "partial"}:
        # Storage flags and extra driver options belong to the site, not this inheritance step.
        initial.update(storage_driver="local", storage_v2=0, storage_local_cache=1)
        initial["storage_driver_config"] = (
            {key: f"site-{key}" for key in defaults}
            if case == "existing"
            else {"access_key_id": "", "endpoint_url": None}
        ) | {"prefix": "preserved"}

    expected = {**initial, "email_sender_name": "Site1"}
    if case not in {"incomplete", "unconfigured"}:
        # Existing keys win even when empty or None; only absent connection fields inherit.
        expected["storage_driver_config"] = defaults | initial.get("storage_driver_config", {})

    def create_site(site: Site, db_type: str | None = None) -> None:
        site.path.mkdir(parents=True)
        (site.path / "site_config.json").write_text(json.dumps(initial))

    def install_apps(site: Site, on_progress) -> None:
        # App installation must already see the inherited config without storage being enabled.
        assert site.config_file.read() == expected

    with (
        patch("pilot.core.site.provisioning.validate_new_site", return_value=False),
        patch.object(Site, "create", create_site),
        patch.object(provisioner, "install_apps", side_effect=install_apps) as install,
        patch.object(provisioner, "build_missing_assets"),
        patch.object(provisioner, "add_to_hosts"),
        patch.object(provisioner, "reload_nginx"),
        patch.object(provisioner, "obtain_cert"),
        patch.object(provisioner.bench, "write_common_site_config"),
        patch.object(Site, "enable_scheduler"),
    ):
        site = provisioner.provision(lambda _: None, schedule_backups=False)

    # Later provisioning must preserve both copied credentials and unrelated site settings.
    install.assert_called_once()
    assert site.config_file.read() == expected
    # Site configs containing inherited credentials remain readable only by their owner.
    if case not in {"incomplete", "unconfigured"}:
        assert site.config_file.path.stat().st_mode & 0o777 == 0o600


def test_provisioning_records_its_owner_before_site_creation_starts(tmp_path, monkeypatch):
    from pilot.core.site.creation import SiteCreationOwner

    provisioner = _provisioner(tmp_path)
    monkeypatch.setenv("BENCH_TASK_ID", "creating-task")

    def fail_during_creation(*args):
        assert SiteCreationOwner(tmp_path, provisioner.name).is_owned_by("creating-task")
        raise RuntimeError("injected creation failure")

    with (
        patch("pilot.core.site.provisioning.validate_new_site", return_value=False),
        patch.object(provisioner, "_provision", side_effect=fail_during_creation),
        pytest.raises(RuntimeError, match="injected creation failure"),
    ):
        provisioner.provision(lambda message: None)

    assert SiteCreationOwner(tmp_path, provisioner.name).is_owned_by("creating-task")


def test_obtain_cert_never_regenerates_without_ssl(tmp_path: Path) -> None:
    """An ssl_ready=False pass would strip 443 bench-wide while certbot runs."""
    site = MagicMock()
    site.config = SiteConfig(name="site1.example.com", apps=["frappe"])

    with (
        patch("pilot.managers.nginx.NginxManager") as mock_nginx,
        patch("pilot.managers.letsencrypt.LetsEncryptManager") as mock_letsencrypt,
    ):
        _provisioner(tmp_path).obtain_cert(site, lambda _: None)

    manager = mock_nginx.return_value
    manager.generate_config.assert_not_called()
    mock_letsencrypt.return_value.obtain.assert_called_once_with(site.config)
    manager.apply_config.assert_called_once_with()


def test_a_failed_certificate_keeps_the_new_site_on_http(tmp_path: Path) -> None:
    from pilot.exceptions import CommandError

    site = MagicMock()
    site.config = SiteConfig(name="site1.example.com", apps=["frappe"])
    messages: list[str] = []

    with (
        patch("pilot.managers.nginx.NginxManager") as mock_nginx,
        patch("pilot.managers.letsencrypt.LetsEncryptManager") as mock_letsencrypt,
    ):
        mock_letsencrypt.return_value.obtain.side_effect = CommandError("DNS problem")
        _provisioner(tmp_path).obtain_cert(site, messages.append)

    assert [call.args for call in site.set_ssl.call_args_list] == [(True,), (False,)]
    mock_nginx.return_value.generate_config.assert_not_called()
    assert "stays on HTTP" in messages[-1]


def test_no_certificate_email_keeps_the_new_site_on_http(tmp_path: Path) -> None:
    provisioner = _provisioner(tmp_path)
    provisioner.bench.config.letsencrypt.email = ""
    site = MagicMock()

    with patch("pilot.managers.letsencrypt.LetsEncryptManager") as mock_letsencrypt:
        provisioner.obtain_cert(site, lambda _: None)

    site.set_ssl.assert_not_called()
    mock_letsencrypt.return_value.obtain.assert_not_called()


def test_edge_tls_site_sets_ssl_without_obtaining_a_certificate(tmp_path: Path) -> None:
    provisioner = _provisioner(tmp_path)
    route = RoutePolicy("https", "http", "x_forwarded_for")

    def create_site(site: Site, db_type: str | None = None) -> None:
        site.path.mkdir(parents=True)
        (site.path / "site_config.json").write_text(json.dumps({"db_name": "site1"}))

    with (
        patch("pilot.core.site.provisioning.validate_new_site", return_value=True),
        patch("pilot.core.site.provisioning.register_with_provider", return_value=route),
        patch.object(Site, "create", create_site),
        patch.object(provisioner, "install_apps"),
        patch.object(provisioner, "write_pilot_communication_config"),
        patch.object(provisioner, "build_missing_assets"),
        patch.object(provisioner, "add_to_hosts"),
        patch.object(provisioner, "reload_nginx"),
        patch.object(provisioner, "obtain_cert") as obtain_cert,
        patch.object(provisioner.bench, "write_common_site_config"),
        patch.object(Site, "enable_scheduler") as enable_scheduler,
        patch("pilot.core.bench.backups.BenchBackups.install_schedule"),
    ):
        site = provisioner.provision(lambda _: None)

    enable_scheduler.assert_called_once_with()

    assert site.config.ssl is True
    assert site.config.route == route
    persisted = json.loads((site.path / "site_config.json").read_text())
    assert persisted["ssl"] is True
    assert persisted["route"]["origin_scheme"] == "http"
    obtain_cert.assert_not_called()


def test_only_a_successful_new_site_gets_default_backups(tmp_path: Path) -> None:
    from pilot.config.site_backup import read_retention
    from pilot.exceptions import BenchError

    provisioner = _provisioner(tmp_path)

    def create_site(site: Site, db_type: str | None = None) -> None:
        site.path.mkdir(parents=True)
        (site.path / "site_config.json").write_text('{"db_name": "site1"}')

    with (
        patch("pilot.core.site.provisioning.validate_new_site", return_value=False),
        patch.object(Site, "create", create_site),
        patch.object(Site, "enable_scheduler"),
        patch.object(provisioner, "install_apps") as install_apps,
        patch.object(provisioner, "write_pilot_communication_config"),
        patch.object(provisioner, "build_missing_assets"),
        patch.object(provisioner, "add_to_hosts"),
        patch.object(provisioner, "reload_nginx"),
        patch.object(provisioner.bench, "write_common_site_config"),
        patch("pilot.core.bench.backups.BenchBackups.install_schedule") as install_schedule,
    ):
        site = provisioner.provision(lambda _: None)
        assert read_retention(site.path / "site_config.json").calendar_rotation is True
        install_schedule.assert_called_once()

        install_schedule.reset_mock()
        provisioner.name = "failed.example.com"
        install_apps.side_effect = BenchError("app installation failed")
        with pytest.raises(BenchError, match="app installation failed"):
            provisioner.provision(lambda _: None)
        install_schedule.assert_not_called()


@pytest.mark.parametrize("restore_fails", [False, True])
def test_restore_only_enables_backups_after_the_database_and_apps_are_ready(restore_fails: bool) -> None:
    from pilot.core.site.provisioning import provision_from_backup
    from pilot.exceptions import BenchError

    bench = MagicMock()
    site = MagicMock()
    operations = MagicMock()
    site.restore = operations.restore
    site.backups.enable_default_schedule = operations.schedule
    if restore_fails:
        operations.restore.side_effect = BenchError("restore failed")
    with (
        patch.object(Site, "provision", return_value=site) as provision,
        patch("pilot.core.site.apps.SiteApps.restore_installed_apps_copy", operations.apps),
    ):
        if restore_fails:
            with pytest.raises(BenchError, match="restore failed"):
                provision_from_backup(bench, "new.example.com", "database.sql.gz", "admin")
            operations.schedule.assert_not_called()
        else:
            provision_from_backup(bench, "new.example.com", "database.sql.gz", "admin")
            assert [call[0] for call in operations.mock_calls] == ["restore", "apps", "schedule"]
        assert provision.call_args.kwargs["schedule_backups"] is False


@pytest.mark.parametrize("allow_site_to_pilot_communication", [True, False])
def test_allow_site_to_pilot_communication_controls_the_cloud_markers(
    tmp_path: Path, allow_site_to_pilot_communication: bool
) -> None:
    provisioner = _provisioner(tmp_path)
    provisioner.bench.config.admin.allow_site_to_pilot_communication = allow_site_to_pilot_communication
    provisioner.bench.config.admin.domain = "admin.local"
    site = provisioner.bench.site("site1.example.com")
    site.path.mkdir(parents=True)
    (site.path / "site_config.json").write_text("{}")

    with patch("admin.backend.internal.session.Session.issue_pilot_token", return_value="site-token"):
        provisioner.write_pilot_communication_config(site)

    persisted = json.loads((site.path / "site_config.json").read_text())
    if not allow_site_to_pilot_communication:
        assert persisted == {}
        return
    assert persisted == {
        "pilot_endpoint": (f"http://127.0.0.1:{provisioner.bench.config.admin.internal_port}"),
        "cloud_server_url": "http://admin.local",
        "cloud_settings_embed_url": "/_pilot",
        "pilot_auth_token": "site-token",
    }


def test_enable_scheduler_runs_frappe_for_the_site(tmp_path: Path) -> None:
    bench = Bench(BenchConfig._from_dict(_BASE_DATA), tmp_path)
    site = Site(SiteConfig(name="site1.example.com", apps=["frappe"]), bench)

    with patch("pilot.core.site.commands.run_command", return_value=MagicMock(returncode=0)) as run:
        site.enable_scheduler()

    command = run.call_args.args[0]
    assert command[-3:] == ["--site", "site1.example.com", "enable-scheduler"]
    assert run.call_args.kwargs["cwd"] == bench.sites_path


def test_enable_scheduler_fails_loudly(tmp_path: Path) -> None:
    from pilot.exceptions import BenchError

    bench = Bench(BenchConfig._from_dict(_BASE_DATA), tmp_path)
    site = Site(SiteConfig(name="site1.example.com", apps=["frappe"]), bench)

    with patch("pilot.core.site.commands.run_command", return_value=MagicMock(returncode=1)):
        try:
            site.enable_scheduler()
        except BenchError as error:
            assert "site1.example.com" in str(error)
        else:
            raise AssertionError("expected BenchError")


@pytest.mark.parametrize(
    ("returncode", "stdout", "expected"),
    [
        (0, "READY for migration: site site1.example.com does not have any background jobs", False),
        (1, "NOT READY for migration: site site1.example.com has pending background jobs", True),
    ],
)
def test_pending_background_jobs_come_from_ready_for_migration(
    tmp_path, returncode, stdout, expected
) -> None:
    from pilot.exceptions import CommandError

    bench = Bench(BenchConfig._from_dict(_BASE_DATA), tmp_path)
    site = Site(SiteConfig(name="site1.example.com", apps=["frappe"]), bench)

    error = CommandError(stdout, returncode=returncode) if returncode else None
    with patch("pilot.core.site.commands.run_command", side_effect=error) as run:
        assert site.has_pending_background_jobs is expected

    assert run.call_args.args[0][-3:] == ["--site", "site1.example.com", "ready-for-migration"]


def test_a_failed_background_job_check_fails_loudly(tmp_path: Path) -> None:
    from pilot.exceptions import BenchError, CommandError

    bench = Bench(BenchConfig._from_dict(_BASE_DATA), tmp_path)
    site = Site(SiteConfig(name="site1.example.com", apps=["frappe"]), bench)
    stderr = 'Traceback (most recent call last):\n  File "x.py", line 1\nredis.exceptions.ConnectionError: refused\n'

    with (
        patch("pilot.core.site.commands.run_command", side_effect=CommandError(stderr)),
        pytest.raises(BenchError, match=r"example\.com: redis\.exceptions\.ConnectionError: refused$"),
    ):
        _ = site.has_pending_background_jobs


def test_a_new_site_sends_mail_under_its_first_label_in_title_case(tmp_path: Path) -> None:
    provisioner = _provisioner(tmp_path)
    site = Site(SiteConfig(name="site1.example.com", apps=["frappe"]), provisioner.bench)
    site.path.mkdir(parents=True)
    (site.path / "site_config.json").write_text(json.dumps({"db_name": "site1"}))

    provisioner.write_email_sender_name(site)

    persisted = json.loads((site.path / "site_config.json").read_text())
    assert persisted == {"db_name": "site1", "email_sender_name": "Site1"}


def test_the_sender_name_turns_dashes_and_underscores_into_spaces() -> None:
    assert email_sender_name("north_star--labs.example.com") == "North Star Labs"


@pytest.mark.parametrize(("skip_assets", "builds"), [(False, 1), (True, 0)])
def test_skip_assets_controls_the_post_provisioning_build(
    tmp_path: Path, skip_assets: bool, builds: int
) -> None:
    data = {**_BASE_DATA, "production": {"enabled": False}}
    bench = Bench(BenchConfig._from_dict(data), tmp_path)
    provisioner = SiteProvisioner(bench, "site1.example.com", ["frappe"], "admin", "mariadb", skip_assets)

    with (
        patch.object(provisioner, "install_apps"),
        patch.object(provisioner, "write_pilot_communication_config"),
        patch.object(provisioner, "build_missing_assets") as build_missing_assets,
        patch.object(provisioner, "add_to_hosts"),
        patch.object(provisioner, "reload_nginx"),
        patch.object(provisioner.bench, "write_common_site_config"),
        patch.object(Site, "enable_scheduler"),
    ):
        provisioner.finish(MagicMock(), lambda _: None)

    assert build_missing_assets.call_count == builds


@pytest.mark.parametrize("declares", [True, False])
def test_a_new_site_applies_the_processes_the_framework_declares(tmp_path: Path, declares: bool) -> None:
    from pilot.core.bench.processes import BenchProcesses

    provisioner = _provisioner(tmp_path)
    with (
        patch.object(BenchProcesses, "has_declarations", return_value=declares) as has_declarations,
        patch.object(BenchProcesses, "apply") as apply,
        patch.object(Site, "install_app") as install_app,
    ):
        provisioner.install_apps(MagicMock(), lambda _: None)

    has_declarations.assert_called_once_with(["frappe"])
    assert apply.call_count == int(declares)
    install_app.assert_not_called()


def test_skip_assets_refuses_a_production_bench(tmp_path: Path) -> None:
    from pilot.exceptions import BenchError

    with pytest.raises(BenchError, match="production bench"):
        _provisioner(tmp_path, skip_assets=True)


@pytest.mark.parametrize(
    ("cpus", "mem_mb", "readable", "expected"),
    [
        (1, 8192, True, False),
        (4, 2048, True, False),
        (4, 3100, True, False),
        (4, 8192, False, False),
        (2, 4608, True, True),
    ],
)
def test_can_overlap_asset_build_requires_cpu_and_memory_headroom(
    monkeypatch: pytest.MonkeyPatch, cpus: int, mem_mb: int, readable: bool, expected: bool
) -> None:
    from pilot.managers.platform import HostPlatform

    monkeypatch.setattr(HostPlatform, "available_cpu_count", property(lambda self: cpus))
    monkeypatch.setattr("pilot.core.build_memory.can_read_memory", lambda: readable)
    monkeypatch.setattr("pilot.core.build_memory.available_memory_mb", lambda: mem_mb)
    assert SiteProvisioner.can_overlap_asset_build() is expected


def _stub_provisioner_side_effects(provisioner: SiteProvisioner, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(Site, "enable_scheduler", MagicMock())
    for attr in (
        "write_storage_credentials",
        "write_email_sender_name",
        "write_route_policy",
        "install_apps",
        "write_pilot_communication_config",
        "add_to_hosts",
        "reload_nginx",
    ):
        monkeypatch.setattr(provisioner, attr, MagicMock())
    monkeypatch.setattr(provisioner.bench, "write_common_site_config", MagicMock())


def test_provision_overlaps_asset_build_when_host_has_headroom(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import threading

    provisioner = _provisioner(tmp_path)
    barrier = threading.Barrier(2, timeout=5)

    monkeypatch.setattr(SiteProvisioner, "can_overlap_asset_build", staticmethod(lambda: True))
    monkeypatch.setattr(provisioner, "missing_asset_apps", lambda: [MagicMock()])
    monkeypatch.setattr(Site, "create", lambda self, db_type=None: barrier.wait())
    monkeypatch.setattr(provisioner, "build_missing_assets", lambda apps=None: barrier.wait())
    _stub_provisioner_side_effects(provisioner, monkeypatch)

    provisioner._provision(via_wildcard=False, on_progress=lambda _: None, schedule_backups=False)


def test_provision_runs_assets_sequentially_when_overlap_disabled(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    provisioner = _provisioner(tmp_path)
    events: list[str] = []

    monkeypatch.setattr(SiteProvisioner, "can_overlap_asset_build", staticmethod(lambda: False))
    monkeypatch.setattr(Site, "create", lambda self, db_type=None: events.append("create"))
    monkeypatch.setattr(Site, "enable_scheduler", lambda self: events.append("scheduler"))
    monkeypatch.setattr(provisioner, "build_missing_assets", lambda apps=None: events.append("assets"))
    monkeypatch.setattr(provisioner, "add_to_hosts", lambda site: events.append("hosts"))
    for attr in (
        "write_storage_credentials",
        "write_email_sender_name",
        "write_route_policy",
        "install_apps",
        "write_pilot_communication_config",
        "reload_nginx",
    ):
        monkeypatch.setattr(provisioner, attr, MagicMock())
    monkeypatch.setattr(provisioner.bench, "write_common_site_config", MagicMock())

    provisioner._provision(via_wildcard=False, on_progress=lambda _: None, schedule_backups=False)
    assert events == ["create", "scheduler", "assets", "hosts"]


def test_provision_attaches_overlap_build_error_without_self_noting(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    provisioner = _provisioner(tmp_path)
    monkeypatch.setattr(SiteProvisioner, "can_overlap_asset_build", staticmethod(lambda: True))
    monkeypatch.setattr(provisioner, "missing_asset_apps", lambda: [MagicMock()])
    _stub_provisioner_side_effects(provisioner, monkeypatch)
    monkeypatch.setattr(
        provisioner,
        "build_missing_assets",
        lambda apps=None: (_ for _ in ()).throw(RuntimeError("build failed")),
    )

    monkeypatch.setattr(Site, "create", lambda self, db_type=None: None)
    with pytest.raises(RuntimeError, match="build failed") as build_only:
        provisioner._provision(via_wildcard=False, on_progress=lambda _: None, schedule_backups=False)
    assert not getattr(build_only.value, "__notes__", [])

    monkeypatch.setattr(
        Site, "create", lambda self, db_type=None: (_ for _ in ()).throw(RuntimeError("create failed"))
    )
    with pytest.raises(RuntimeError, match="create failed") as both_failed:
        provisioner._provision(via_wildcard=False, on_progress=lambda _: None, schedule_backups=False)
    assert any("build failed" in note for note in both_failed.value.__notes__)
