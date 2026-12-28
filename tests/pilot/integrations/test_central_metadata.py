from __future__ import annotations

import json
from pathlib import Path
from unittest.mock import ANY, call, patch

import pytest

from pilot.config.bench import BenchConfig
from pilot.exceptions import ConfigError
from pilot.integrations.central import CentralClientError, InstanceMetadata, apply_central_config
from pilot.integrations.central.metadata import CONFIG_ATTRIBUTES
from tests.pilot.integrations.test_central_client import _bench

_ATTRIBUTE = {
    "central_endpoint": "https://central.test",
    "central_auth_token": "pilot-token-abc",
    "jwks_url": "https://central.test/api/method/central.api.jwks.get_jwks",
    "jwks_audience_id": "vm-boot-1",
}

# Pilot only checks the shape; the admin validates the keys.
_KEY_SET = {"keys": [{"kid": "atlas-key"}]}
_S3 = {"bucket": "team-42-backups", "endpoint_url": "https://s3.example.test"}
_TELEMETRY = {"endpoint": "https://datum.example.test", "token": "datum-token"}


@pytest.fixture(autouse=True)
def mariadb_manager():
    """Keep bootstrap from changing a real MariaDB or site on the machine running the tests."""
    with (
        patch("pilot.managers.database.mariadb.MariaDBManager") as manager_class,
        patch("pilot.core.site.commands.SiteCommands.set_admin_password", autospec=True),
        patch(
            "pilot.integrations.central.metadata.retire_image_database_users_later",
            autospec=True,
        ),
    ):
        yield manager_class


class _FakeMetadata(InstanceMetadata):
    """The metadata service. A None value means the attribute is unset."""

    def __init__(self, value: str | None, **config: dict) -> None:
        super().__init__()
        self.value = value
        self.config = {CONFIG_ATTRIBUTES[target]: json.dumps(patch) for target, patch in config.items()}
        self.requested: list[str] = []

    def get_attribute(self, name: str) -> str | None:
        self.requested.append(name)
        if name in CONFIG_ATTRIBUTES.values():
            return self.config.get(name)
        return self.value


def test_credentials_come_back_from_the_configured_attribute(monkeypatch) -> None:
    monkeypatch.setenv("PILOT_METADATA_KEY", "my-key")
    metadata = _FakeMetadata(json.dumps(_ATTRIBUTE))

    assert metadata.get_credentials() == _ATTRIBUTE
    assert metadata.requested == ["my-key"]


def test_an_unset_attribute_is_not_an_error() -> None:
    assert _FakeMetadata(None).get_credentials() is None


def _awaiting_bench(tmp_path: Path):
    """A host Central manages but has not yet given a credential to.

    `central.enabled` is host-shared, so it has to be on disk and not only on
    this object: bootstrap re-reads it while holding the shared file's lock, so
    that two watchers cannot both apply the credential.
    """
    from pilot.config.common import CommonConfig

    bench = _bench(tmp_path)
    with CommonConfig.open(bench.path.parent) as common:
        common.central.enabled = True
    bench.config.central.enabled = True
    return bench


def test_apply_marks_the_host_bootstrapped_and_saves_the_jwks_issuer(tmp_path: Path) -> None:
    bench = _awaiting_bench(tmp_path)

    assert apply_central_config(bench, _FakeMetadata(json.dumps(_ATTRIBUTE))) is True

    assert bench.config.central.bootstrapped is True
    assert bench.config.admin.jwks_url == _ATTRIBUTE["jwks_url"]
    assert bench.config.admin.jwks_audience == "vm-boot-1"

    # Host-shared, so it lands in common_config.toml.
    saved = BenchConfig.read(bench.path)
    assert saved.central.bootstrapped is True
    assert saved.admin.jwks_audience == "vm-boot-1"


def test_the_endpoint_and_token_are_never_persisted(tmp_path: Path) -> None:
    bench = _awaiting_bench(tmp_path)

    apply_central_config(bench, _FakeMetadata(json.dumps(_ATTRIBUTE)))

    saved = (bench.path.parent / "common_config.toml").read_text()
    assert "pilot-token-abc" not in saved
    assert "central_auth_token" not in saved
    assert "endpoint" not in saved.split("[datum]")[0]


def test_apply_waits_while_the_cloud_has_not_published_yet(tmp_path: Path) -> None:
    bench = _awaiting_bench(tmp_path)

    assert apply_central_config(bench, _FakeMetadata(None)) is False
    assert bench.config.central.bootstrapped is False


def test_apply_skips_a_host_that_is_not_central_managed(tmp_path: Path) -> None:
    bench = _bench(tmp_path)  # central.enabled is False
    metadata = _FakeMetadata(json.dumps(_ATTRIBUTE))

    assert apply_central_config(bench, metadata) is False
    assert metadata.requested == []


def test_apply_leaves_an_already_bootstrapped_host_alone(tmp_path: Path) -> None:
    bench = _awaiting_bench(tmp_path)
    bench.config.central.bootstrapped = True
    metadata = _FakeMetadata(json.dumps(_ATTRIBUTE))

    assert apply_central_config(bench, metadata) is False
    assert metadata.requested == []


def test_an_incomplete_attribute_raises(tmp_path: Path) -> None:
    bench = _awaiting_bench(tmp_path)
    incomplete = json.dumps({"central_auth_token": "t"})  # no endpoint / jwks_url / audience

    with pytest.raises(CentralClientError, match="missing"):
        apply_central_config(bench, _FakeMetadata(incomplete))

    assert bench.config.central.bootstrapped is False


def test_the_initial_jwks_cache_comes_back_with_the_credentials() -> None:
    attribute = {**_ATTRIBUTE, "initial_jwks_cache": _KEY_SET}

    credentials = _FakeMetadata(json.dumps(attribute)).get_credentials()

    assert credentials["initial_jwks_cache"] == _KEY_SET


def test_an_initial_jwks_cache_that_is_not_an_object_raises() -> None:
    malformed = json.dumps({**_ATTRIBUTE, "initial_jwks_cache": "keys"})

    with pytest.raises(CentralClientError, match="initial_jwks_cache"):
        _FakeMetadata(malformed).get_credentials()


def test_apply_hands_over_the_credentials_before_the_host_reads_as_bootstrapped(tmp_path: Path) -> None:
    from pilot.config.common import CommonConfig

    bench = _awaiting_bench(tmp_path)
    seen: list[tuple[dict, bool]] = []

    def on_credentials(credentials) -> None:
        seen.append(
            (credentials["initial_jwks_cache"], CommonConfig.read(bench.path.parent).central.bootstrapped)
        )

    attribute = {**_ATTRIBUTE, "initial_jwks_cache": _KEY_SET}
    assert apply_central_config(bench, _FakeMetadata(json.dumps(attribute)), on_credentials) is True

    assert seen == [(_KEY_SET, False)]


def test_apply_merges_the_config_patches(tmp_path: Path) -> None:
    bench = _awaiting_bench(tmp_path)
    metadata = _FakeMetadata(
        json.dumps(_ATTRIBUTE),
        common_config={"telemetry": _TELEMETRY},
        bench_config={"s3": _S3},
        common_site_config={"max_file_size": 1024},
    )

    assert apply_central_config(bench, metadata) is True

    saved = BenchConfig.read(bench.path)
    assert saved.telemetry.token == "datum-token"
    assert saved.s3.bucket == "team-42-backups"
    assert json.loads((bench.sites_path / "common_site_config.json").read_text())["max_file_size"] == 1024


def _site_config(bench, name: str, config: dict) -> Path:
    path = bench.sites_path / name / "site_config.json"
    path.parent.mkdir(parents=True)
    path.write_text(json.dumps({"db_name": f"_{name.split('.')[0]}", "db_password": "image", **config}))
    return path


def test_apply_mints_the_admin_tokens_an_image_left_out(tmp_path: Path) -> None:
    from admin.backend.internal.session import Session
    from pilot.core.bench import Bench

    bench = _awaiting_bench(tmp_path)
    site_config = _site_config(bench, "site.local", {"db_name": "site"})

    assert apply_central_config(bench, _FakeMetadata(json.dumps(_ATTRIBUTE))) is True

    saved = Bench(bench.path)
    assert saved.config.admin.jwt_secret
    token = json.loads(site_config.read_text())["pilot_auth_token"]
    assert Session(saved).verify_token(token)["site"] == "site.local"


def test_apply_replaces_the_admin_tokens_that_came_with_the_image(tmp_path: Path) -> None:
    from admin.backend.internal.session import Session
    from pilot.core.bench import Bench

    bench = _awaiting_bench(tmp_path)
    secret = Session(bench).ensure_jwt_secret()
    site_config = _site_config(bench, "site.local", {"pilot_auth_token": "from-the-image"})

    assert apply_central_config(bench, _FakeMetadata(json.dumps(_ATTRIBUTE))) is True

    applied = Bench(bench.path)
    token = json.loads(site_config.read_text())["pilot_auth_token"]
    assert applied.config.admin.jwt_secret not in ("", secret)
    assert Session(applied).verify_token(token)["site"] == "site.local"


def test_apply_gives_the_host_its_own_database_root_password(tmp_path: Path, mariadb_manager) -> None:
    bench = _awaiting_bench(tmp_path)

    assert apply_central_config(bench, _FakeMetadata(json.dumps(_ATTRIBUTE))) is True

    mariadb_manager.return_value.rotate_root_password.assert_called_once_with(bench.path.parent)


def test_apply_leaves_an_existing_database_server_alone(tmp_path: Path, mariadb_manager) -> None:
    from pilot.config.common import CommonConfig

    bench = _awaiting_bench(tmp_path)
    with CommonConfig.open(bench.path.parent) as common:
        common.mariadb.existing = True

    assert apply_central_config(bench, _FakeMetadata(json.dumps(_ATTRIBUTE))) is True

    mariadb_manager.assert_not_called()
    assert CommonConfig.read(bench.path.parent).mariadb.root_password == "root"


def test_apply_gives_the_host_its_own_pilot_admin_password(tmp_path: Path) -> None:
    bench = _awaiting_bench(tmp_path)
    with BenchConfig.open(bench.path) as config:
        config.admin.set_password("image-password")

    assert apply_central_config(bench, _FakeMetadata(json.dumps(_ATTRIBUTE))) is True

    saved = BenchConfig.read(bench.path).admin
    assert saved.password
    assert not saved.verify_password("image-password")


def test_an_update_after_bootstrap_does_not_rotate_the_secrets_again(tmp_path: Path) -> None:
    from pilot.patches.rotate_image_secrets import run

    bench = _awaiting_bench(tmp_path)
    assert apply_central_config(bench, _FakeMetadata(json.dumps(_ATTRIBUTE))) is True
    bootstrapped = BenchConfig.read(bench.path).admin

    run(bench.path.parent)

    saved = BenchConfig.read(bench.path).admin
    assert saved.jwt_secret == bootstrapped.jwt_secret
    assert saved.password == bootstrapped.password


def test_apply_gives_each_site_its_own_administrator_and_database_passwords(
    tmp_path: Path, mariadb_manager
) -> None:
    from pilot.core.site.commands import SiteCommands
    from pilot.integrations.central import metadata

    bench = _awaiting_bench(tmp_path)
    configs = {
        name: _site_config(bench, name, {"pilot_auth_token": "kept", "db_password": "image"})
        for name in ("a.local", "b.local")
    }

    assert apply_central_config(bench, _FakeMetadata(json.dumps(_ATTRIBUTE))) is True

    calls = SiteCommands.set_admin_password.call_args_list
    assert sorted(call.args[0].site.config.name for call in calls) == ["a.local", "b.local"]
    assert len({call.args[1] for call in calls}) == 2
    saved = {name: json.loads(path.read_text()) for name, path in configs.items()}
    assert mariadb_manager.return_value.create_site_user.call_args_list == [
        call(saved[name]["db_user"], saved[name]["db_password"], f"_{name[0]}", like=f"_{name[0]}")
        for name in ("a.local", "b.local")
    ]
    assert all(config["retiring_db_user"] == config["db_name"] for config in saved.values())
    mariadb_manager.return_value.drop_user.assert_not_called()
    metadata.retire_image_database_users_later.assert_called_once_with(ANY)
    assert "image" not in {config["db_password"] for config in saved.values()}


def test_apply_gives_each_site_its_own_link_signing_secret(tmp_path: Path) -> None:
    bench = _awaiting_bench(tmp_path)
    configs = [_site_config(bench, name, {"pilot_auth_token": "kept"}) for name in ("a.local", "b.local")]

    assert apply_central_config(bench, _FakeMetadata(json.dumps(_ATTRIBUTE))) is True

    secrets_set = [json.loads(path.read_text())["secret"] for path in configs]
    assert all(secrets_set) and len(set(secrets_set)) == 2


def test_only_the_first_of_racing_bootstraps_changes_credentials(tmp_path: Path) -> None:
    import threading
    import time

    from pilot.core.bench import Bench
    from pilot.core.site.commands import SiteCommands

    bench = _awaiting_bench(tmp_path)
    _site_config(bench, "site.local", {"pilot_auth_token": "kept"})
    SiteCommands.set_admin_password.side_effect = lambda *args: time.sleep(0.2)
    start = threading.Barrier(2)
    results: list[bool] = []

    def bootstrap() -> None:
        racer = Bench(bench.path)  # each racer checks its own read, as a watcher does
        start.wait()
        results.append(apply_central_config(racer, _FakeMetadata(json.dumps(_ATTRIBUTE))))

    racers = [threading.Thread(target=bootstrap) for _ in range(2)]
    for racer in racers:
        racer.start()
    for racer in racers:
        racer.join()

    assert sorted(results) == [False, True]
    SiteCommands.set_admin_password.assert_called_once()


def test_a_bad_config_patch_leaves_the_host_awaiting(tmp_path: Path) -> None:
    bench = _awaiting_bench(tmp_path)
    hostile = {"telemetry": {**_TELEMETRY, "endpoint": "http://169.254.169.254/"}}

    with pytest.raises(ConfigError):
        apply_central_config(bench, _FakeMetadata(json.dumps(_ATTRIBUTE), common_config=hostile))

    assert BenchConfig.read(bench.path).central.bootstrapped is False


@pytest.mark.parametrize("central", [{"bootstrapped": True}, {"enabled": False}, None])
def test_a_patch_cannot_change_the_bootstrap_state(tmp_path: Path, central) -> None:
    bench = _awaiting_bench(tmp_path)

    with pytest.raises(CentralClientError, match="central settings"):
        apply_central_config(bench, _FakeMetadata(json.dumps(_ATTRIBUTE), common_config={"central": central}))

    assert BenchConfig.read(bench.path).central.is_awaiting_bootstrap is True


def test_a_config_attribute_that_is_not_an_object_raises() -> None:
    metadata = _FakeMetadata(json.dumps(_ATTRIBUTE), bench_config=["s3"])

    with pytest.raises(CentralClientError, match="pilot-config"):
        metadata.get_config_patch()


def test_a_metadata_flavoured_endpoint_is_rejected() -> None:
    hostile = json.dumps({**_ATTRIBUTE, "central_endpoint": "http://169.254.169.254/"})

    with pytest.raises(CentralClientError):
        _FakeMetadata(hostile).get_credentials()


def test_a_non_json_attribute_raises() -> None:
    with pytest.raises(CentralClientError, match="not JSON"):
        _FakeMetadata("not json at all").get_credentials()


def test_the_token_exchange_uses_the_metadata_headers() -> None:
    calls: list[tuple[str, str, dict]] = []

    class _Response:
        def __init__(self, body: str) -> None:
            self.body = body

        def read(self) -> bytes:
            return self.body.encode()

        def __enter__(self):
            return self

        def __exit__(self, *_):
            return False

    def fake_urlopen(request, timeout=None):
        calls.append((request.method, request.full_url, dict(request.headers)))
        if request.full_url.endswith("/api/token"):
            return _Response("imds-token")
        return _Response(json.dumps(_ATTRIBUTE))

    with patch("pilot.integrations.central.metadata.urllib.request.urlopen", side_effect=fake_urlopen):
        value = InstanceMetadata().get_attribute("my-key")

    assert json.loads(value) == _ATTRIBUTE
    token_call, attribute_call = calls
    assert token_call[0] == "PUT"
    assert token_call[1] == "http://169.254.169.254/latest/api/token"
    assert token_call[2]["X-metadata-token-ttl-seconds"] == "21600"
    assert attribute_call[1] == "http://169.254.169.254/latest/meta-data/attributes/my-key"
    assert attribute_call[2]["X-metadata-token"] == "imds-token"


def test_an_unreachable_metadata_service_is_not_an_error() -> None:
    with patch(
        "pilot.integrations.central.metadata.urllib.request.urlopen",
        side_effect=OSError("no route to host"),
    ):
        assert InstanceMetadata(timeout=0.1).get_attribute("my-key") is None
