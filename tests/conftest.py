import os
from pathlib import Path

import pytest
from quart import Quart

import pilot
from pilot.internal import password_hash
from tests.admin.sync_client import end_open_requests, sync_test_client

Quart.test_client = sync_test_client  # type: ignore[assignment]


@pytest.fixture(autouse=True)
def _no_request_outlives_its_test():
    """A stream a test stops reading would poll on the shared loop for the rest of the run."""
    yield
    end_open_requests()


@pytest.fixture(autouse=True)
def _cheap_password_hashing(monkeypatch):
    """Hash at a token cost across the suite. Production keeps the real iteration
    count; hundreds of bench.toml writes at 600k iterations would add minutes."""
    monkeypatch.setattr(password_hash, "ITERATIONS", 1000)


@pytest.fixture(autouse=True)
def _dev_build(monkeypatch):
    """A release tarball's VERSION file left in a checkout must not change test defaults."""
    monkeypatch.setattr(pilot, "__version__", "dev")
    monkeypatch.setattr(pilot, "is_dev_build", True)


@pytest.fixture(autouse=True)
def _telemetry_records_in_tmp(monkeypatch, tmp_path):
    """Central calls and update results write local records for the monitor; keep a test's in its own folder."""
    from pilot.config import monitor

    monkeypatch.setattr(monitor, "monitor_log_dir", lambda: tmp_path / "monitor-logs")


@pytest.fixture(autouse=True)
def _no_host_nginx_lock(monkeypatch):
    """The host-wide nginx lock lives in the installation's benches folder, not a test's."""
    from contextlib import nullcontext

    from pilot.managers.nginx import NginxManager

    monkeypatch.setattr(NginxManager, "config_lock", lambda self: nullcontext())


@pytest.fixture(autouse=True)
def _no_privileged_certificate_reads(monkeypatch):
    """Certificate files are root-only, so reading them shells out to sudo. Tests that need a
    certificate patch these themselves; the cert_files_exist tests import it before this runs."""
    monkeypatch.setattr("pilot.managers.nginx.NginxManager.has_cert", lambda self, site: False)
    monkeypatch.setattr("pilot.managers.nginx.cert_files_exist", lambda domain: False)
    monkeypatch.setattr("pilot.core.bench.certificates.read_certificate", lambda cert_file: (None, []))


@pytest.fixture(scope="session")
def _empty_crontab(tmp_path_factory) -> Path:
    """A folder with a `crontab` command that has no entries and drops what it is given."""
    folder = tmp_path_factory.mktemp("crontab")
    command = folder / "crontab"
    command.write_text('#!/bin/sh\n[ "$1" = - ] && exec cat >/dev/null\necho "no crontab" >&2\nexit 1\n')
    command.chmod(0o755)
    return folder


@pytest.fixture(autouse=True)
def _no_host_crontab(monkeypatch, _empty_crontab):
    """The first registry refresh installs a cron entry, which must not reach the user's crontab."""
    monkeypatch.setenv("PATH", f"{_empty_crontab}{os.pathsep}{os.environ['PATH']}")


@pytest.fixture(autouse=True)
def _no_redisearch_download(monkeypatch):
    """Writing a bench's Redis config downloads RediSearch; tests that need it set the machines themselves."""
    from pilot.managers.redis import RediSearchModule

    monkeypatch.setattr(RediSearchModule, "machines", ())
