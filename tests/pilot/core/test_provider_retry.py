from __future__ import annotations

import json
from pathlib import Path
from unittest.mock import patch

import pytest

from pilot.config import BenchConfig, RoutePolicy
from pilot.core.adapters import provider_retry
from pilot.core.adapters.domain_provider import DomainRouteProvider
from pilot.core.adapters.provider_retry import ProviderRetry
from pilot.core.bench import Bench
from pilot.core.bench.admin_domain import AdminDomainChange
from pilot.core.site.rename import SiteRename
from pilot.exceptions import DomainConflictError, DomainProviderError, DomainProviderUnavailableError
from pilot.tasks.change_admin_domain import ChangeAdminDomainTask
from pilot.tasks.rename_site import RenameSiteTask
from tests.pilot.integrations.test_central_client import _bench

ROUTE = RoutePolicy(public_scheme="https", origin_scheme="http", client_ip_source="direct")


class Network:
    """A clock that only sleep moves, and an internet connection that starts at `up_at`."""

    def __init__(self) -> None:
        self.now = 0.0
        self.up_at = 0.0
        self.answering_addresses = {"1.1.1.1", "8.8.8.8"}
        self.has_been_tested = False

    def monotonic(self) -> float:
        return self.now

    def sleep(self, seconds: float) -> None:
        self.now += seconds

    def create_connection(self, address: tuple[str, int], timeout: float) -> Network:
        self.has_been_tested = True
        if self.now < self.up_at or address[0] not in self.answering_addresses:
            raise OSError("Network is unreachable")
        return self

    def close(self) -> None:
        pass


class Provider:
    """A domain provider that gives no answer for the first `failures` registrations."""

    def __init__(self, failures: int) -> None:
        self.failures = failures
        self.routes: list[str] = []

    def register(self, name: str, domain: str) -> RoutePolicy:
        if self.failures:
            self.failures -= 1
            raise DomainProviderUnavailableError("Temporary failure in name resolution")
        self.routes.append(domain)
        return ROUTE


@pytest.fixture
def network(monkeypatch) -> Network:
    network = Network()
    monkeypatch.setattr(provider_retry, "time", network)
    monkeypatch.setattr(provider_retry, "socket", network)
    return network


@pytest.fixture
def bench(tmp_path: Path) -> Bench:
    bench = _bench(tmp_path)
    bench.config.central.enabled = True
    return bench


def _ignore(message: str) -> None:
    pass


def test_the_change_starts_only_after_the_internet_answers(bench: Bench, network: Network) -> None:
    network.up_at = 20
    started_at = []

    ProviderRetry(bench, _ignore).run(lambda: started_at.append(network.now))

    assert started_at == [20]


def test_one_answering_address_is_enough(bench: Bench, network: Network) -> None:
    network.answering_addresses = {"8.8.8.8"}
    started_at = []

    ProviderRetry(bench, _ignore).run(lambda: started_at.append(network.now))

    assert started_at == [0]


def test_a_host_whose_firewall_blocks_the_test_still_runs_the_change(bench: Bench, network: Network) -> None:
    network.answering_addresses = set()
    started_at = []

    ProviderRetry(bench, _ignore).run(lambda: started_at.append(network.now))

    assert started_at == [60]


def test_a_provider_that_never_answers_fails_the_change_after_two_minutes(
    bench: Bench, network: Network
) -> None:
    def change() -> None:
        raise DomainProviderUnavailableError("no answer")

    with pytest.raises(DomainProviderUnavailableError, match="no answer"):
        ProviderRetry(bench, _ignore).run(change)

    assert network.now == 120


@pytest.mark.parametrize("error", [DomainConflictError("taken"), DomainProviderError("reserved")])
def test_a_refusal_is_final(bench: Bench, network: Network, error: Exception) -> None:
    def change() -> None:
        raise error

    with pytest.raises(type(error)):
        ProviderRetry(bench, _ignore).run(change)

    assert network.now == 0


def test_a_host_without_central_does_not_test_the_internet_or_retry(bench: Bench, network: Network) -> None:
    bench.config.central.enabled = False

    def change() -> None:
        raise DomainProviderUnavailableError("no answer")

    with pytest.raises(DomainProviderUnavailableError):
        ProviderRetry(bench, _ignore).run(change)

    assert not network.has_been_tested
    assert network.now == 0


def test_a_rename_finishes_in_the_same_task_once_the_provider_answers(
    bench: Bench, network: Network, monkeypatch
) -> None:
    provider = Provider(failures=2)
    monkeypatch.setattr(
        DomainRouteProvider, "register", lambda self, name, domain: provider.register(name, domain)
    )
    old_path = bench.sites_path / "site.local"
    old_path.mkdir(parents=True)
    (old_path / "site_config.json").write_text(json.dumps({"db_name": "x"}))
    task = RenameSiteTask(bench=bench, bench_root=bench.path, site="site.local", new_name="acme.example.com")

    with (
        patch.object(SiteRename, "_reload_nginx"),
        patch.object(SiteRename, "run_followups"),
        patch("pilot.managers.cron.CronManager.move_schedule"),
    ):
        task.run()

    assert (bench.sites_path / "acme.example.com" / "site_config.json").is_file()
    assert provider.routes == ["acme.example.com"]
    assert network.now == 10


def test_an_admin_domain_change_still_registers_its_route_on_the_second_try(
    bench: Bench, network: Network, monkeypatch
) -> None:
    """A failed try must restore the old domain. Else the next try sees no change and skips the route."""
    provider = Provider(failures=1)
    monkeypatch.setattr(
        DomainRouteProvider, "register", lambda self, name, domain: provider.register(name, domain)
    )
    monkeypatch.setattr(AdminDomainChange, "_clear_site_cache", lambda self, on_progress: None)
    bench.config.admin.domain = "admin.local"
    bench.config.write(bench.path)
    task = ChangeAdminDomainTask(bench=bench, bench_root=bench.path, domain="admin-vm.example.com", tls=False)

    task.run()

    admin = BenchConfig.read(bench.path).admin
    assert provider.routes == ["admin-vm.example.com"]
    assert admin.domain == "admin-vm.example.com"
    assert admin.route == ROUTE
