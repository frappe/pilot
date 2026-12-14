from __future__ import annotations

import json
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest

from pilot.exceptions import BenchError
from pilot.managers.redis import RediSearchModule, RedisManager
from tests.pilot.managers.test_managers_extra import make_bench


@pytest.fixture
def manager(tmp_path: Path) -> RedisManager:
    bench = make_bench(tmp_path)
    return RedisManager(bench.config.redis, bench)


@contextmanager
def fake_servers(
    manager: RedisManager,
    listening: set[int],
    fail_for: str = "",
    starts: bool = True,
    binary: str | None = "redis-server",
) -> Iterator[list[MagicMock]]:
    """Patch Popen and the port check. A started server listens on its port unless `starts` is
    False, and starting the server for the `fail_for` config file raises OSError."""
    started: list[MagicMock] = []

    def popen(argv: list[str], **_) -> MagicMock:
        name = Path(argv[-1]).name
        if name == fail_for:
            raise OSError(f"cannot start {name}")
        if starts:
            listening.add(manager.servers[name])
        started.append(MagicMock(name=name))
        return started[-1]

    with (
        patch("pilot.managers.redis.subprocess.Popen", side_effect=popen),
        patch(
            "pilot.internal.host_resources.LocalPort.is_listening",
            property(lambda self: self.number in listening),
        ),
        patch("pilot.managers.redis.redis_server_binary", return_value=binary),
    ):
        yield started


def test_servers_already_listening_are_reused_and_left_running(manager: RedisManager) -> None:
    with fake_servers(manager, {13000, 11000}) as started, manager.running():
        pass

    assert started == []


def test_stopped_servers_are_started_for_the_duration_and_stopped_after(manager: RedisManager) -> None:
    with fake_servers(manager, {13000}) as started:
        with manager.running():
            [queue] = started
            assert queue.mock_calls == []
        queue.terminate.assert_called_once()
        queue.wait.assert_called_once()


def test_a_server_that_never_listens_fails_and_is_stopped(manager: RedisManager) -> None:
    with (
        fake_servers(manager, set(), starts=False) as started,
        patch("pilot.managers.redis.time.sleep"),
        patch("pilot.managers.redis.time.monotonic", side_effect=[0, 5, 11]),
        pytest.raises(BenchError, match="did not start on port 13000"),
        manager.running(),
    ):
        pass

    [cache] = started
    cache.terminate.assert_called_once()


def test_a_failure_starting_the_second_server_stops_the_first(manager: RedisManager) -> None:
    with (
        fake_servers(manager, set(), fail_for="redis_queue.conf") as started,
        pytest.raises(OSError, match=r"cannot start redis_queue\.conf"),
        manager.running(),
    ):
        pass

    [cache] = started
    cache.terminate.assert_called_once()
    cache.wait.assert_called_once()


def test_a_missing_redis_binary_fails_before_starting_any_server(manager: RedisManager) -> None:
    with (
        fake_servers(manager, set(), binary=None) as started,
        pytest.raises(BenchError, match="redis-server is not installed"),
        manager.running(),
    ):
        pass

    assert started == []


def test_a_missing_redis_binary_is_fine_when_every_server_is_already_up(manager: RedisManager) -> None:
    with fake_servers(manager, {13000, 11000}, binary=None) as started, manager.running():
        pass

    assert started == []


MODULE = b"redisearch module"


@contextmanager
def redisearch_host(redis_version: str = "7.0.15", linux: bool = True) -> Iterator[MagicMock]:
    """An x86_64 host that RediSearch supports. Yields the patched download."""
    with (
        patch.object(RediSearchModule, "machines", ("x86_64",)),
        patch("pilot.managers.redis.platform.machine", return_value="x86_64"),
        patch("pilot.managers.redis.HostPlatform.is_linux", property(lambda self: linux)),
        patch.object(RedisManager, "installed_version", return_value=redis_version),
        patch.object(RediSearchModule, "get_latest_build", return_value=MODULE) as download,
    ):
        yield download


def test_the_cache_redis_loads_redisearch_and_the_queue_redis_does_not(manager: RedisManager) -> None:
    with redisearch_host():
        manager.generate_configs()

    module = RediSearchModule(manager.bench).path
    assert module.read_bytes() == MODULE
    assert module.stat().st_mode & 0o777 == 0o755
    assert f"loadmodule {module}\n" in (manager.bench.config_path / "redis_cache.conf").read_text()
    assert "loadmodule" not in (manager.bench.config_path / "redis_queue.conf").read_text()


def test_a_downloaded_module_is_not_downloaded_again(manager: RedisManager) -> None:
    with redisearch_host() as download:
        manager.generate_configs()
        manager.generate_configs()

    download.assert_called_once()


def test_redisearch_can_be_turned_off(manager: RedisManager) -> None:
    manager.config.redisearch = False
    with redisearch_host() as download:
        manager.generate_configs()

    download.assert_not_called()
    assert "loadmodule" not in (manager.bench.config_path / "redis_cache.conf").read_text()


@pytest.mark.parametrize(("redis_version", "linux"), [("5.0.7", True), ("", True), ("7.0.15", False)])
def test_hosts_that_cannot_load_the_module_skip_it(
    manager: RedisManager, redis_version: str, linux: bool
) -> None:
    with redisearch_host(redis_version, linux) as download:
        manager.generate_configs()

    download.assert_not_called()
    assert "loadmodule" not in (manager.bench.config_path / "redis_cache.conf").read_text()


def test_a_redisearch_the_user_loads_is_not_loaded_twice(manager: RedisManager) -> None:
    cache_config = manager.bench.config_path / "redis_cache.conf"
    cache_config.parent.mkdir(parents=True, exist_ok=True)
    cache_config.write_text("loadmodule /opt/redis/redisearch.so\n")
    with redisearch_host() as download:
        manager.generate_configs()

    download.assert_not_called()
    assert cache_config.read_text().count("loadmodule") == 1


def test_a_failed_download_names_the_setting_that_turns_redisearch_off(manager: RedisManager) -> None:
    with redisearch_host() as download, pytest.raises(BenchError, match="redisearch = false"):
        download.side_effect = OSError("network is unreachable")
        manager.generate_configs()

    assert not RediSearchModule(manager.bench).path.exists()


def test_the_latest_build_is_the_file_for_this_machine(manager: RedisManager) -> None:
    manifest = {
        "layers": [
            {
                "digest": "sha256:arm",
                "annotations": {"org.opencontainers.image.title": "redisearch-v2.6.38-linux-aarch64.so"},
            },
            {
                "digest": "sha256:x86",
                "annotations": {"org.opencontainers.image.title": "redisearch-v2.6.38-linux-x86_64.so"},
            },
        ]
    }
    responses = {
        "https://ghcr.io/token?scope=repository:frappe/pilot/redisearch:pull": b'{"token": "anonymous"}',
        "https://ghcr.io/v2/frappe/pilot/redisearch/manifests/latest": json.dumps(manifest).encode(),
        "https://ghcr.io/v2/frappe/pilot/redisearch/blobs/sha256:x86": MODULE,
    }
    requests = []

    def urlopen(request, timeout: int) -> MagicMock:
        requests.append(request)
        response = MagicMock()
        response.__enter__.return_value.read.return_value = responses[request.full_url]
        return response

    with (
        patch("pilot.managers.redis.platform.machine", return_value="x86_64"),
        patch("pilot.managers.redis.urllib.request.urlopen", side_effect=urlopen),
    ):
        assert RediSearchModule(manager.bench).get_latest_build() == MODULE

    assert requests[2].get_header("Authorization") == "Bearer anonymous"


def test_a_latest_tag_without_this_machine_fails(manager: RedisManager) -> None:
    with (
        patch("pilot.managers.redis.platform.machine", return_value="x86_64"),
        patch.object(RediSearchModule, "_fetch", side_effect=[b'{"token": "t"}', b'{"layers": []}']),
        pytest.raises(ValueError, match="no file for x86_64"),
    ):
        RediSearchModule(manager.bench).get_latest_build()
