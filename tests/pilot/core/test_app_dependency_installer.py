"""Tests for pilot.core.app.dependency_installer.AppDependencyInstaller."""

from __future__ import annotations

from pathlib import Path
from unittest.mock import patch

import pytest

from pilot.core.app import App
from pilot.core.app.dependency_installer import AppDependencyInstaller
from pilot.exceptions import (
    AppValidationError,
    BenchError,
    DependencyResolutionError,
    RegistryUnavailableError,
)
from pilot.integrations.marketplace import Marketplace, Resolver
from tests.pilot.commands.test_commands import make_bench
from tests.pilot.commands.test_get_app import make_resolver


def make_app(bench, name: str):
    from pilot.config import AppConfig
    from pilot.core.app import App

    return App(AppConfig(name=name, repo=f"https://github.com/frappe/{name}", branch="main"), bench)


def test_install_returns_empty_when_app_not_in_marketplace_and_no_required_apps(
    tmp_path: Path,
) -> None:
    bench = make_bench(tmp_path)
    bench.create_directories()
    app = make_app(bench, "custom_app")
    (bench.apps_path / "custom_app").mkdir(parents=True)
    (bench.apps_path / "custom_app" / "pyproject.toml").write_text('[project]\nname = "custom_app"\n')

    with (
        patch.object(Marketplace, "read_all_apps", return_value=[]),
        patch.object(Marketplace, "get_current_frappe_version", return_value="16.0.0"),
        patch.object(Marketplace, "_load_registry", return_value=[]),
    ):
        result = AppDependencyInstaller(bench, app).install()

    assert result == []


def test_install_installs_missing_dependency(tmp_path: Path) -> None:
    bench = make_bench(tmp_path)
    bench.create_directories()
    app = make_app(bench, "helpdesk")

    telephony = make_resolver("telephony")
    helpdesk = make_resolver("helpdesk", deps={"telephony": ""})
    helpdesk._registry = {"telephony": [telephony]}

    with (
        patch.object(Marketplace, "read_all_apps", return_value=[helpdesk]),
        patch.object(Marketplace, "get_current_frappe_version", return_value="16.0.0"),
        patch.object(Marketplace, "_load_registry", return_value=[]),
        patch.object(App, "install") as mock_install,
    ):
        result = AppDependencyInstaller(bench, app).install()

    mock_install.assert_called_once()
    _, kwargs = mock_install.call_args
    assert kwargs["install_dependencies"] is False
    assert kwargs["skip_assets"] is False
    # A dependency is validated like any other app - nothing installs unvalidated.
    assert result == []  # dep wasn't actually created on disk by the mocked install()


def test_install_skips_already_installed_dependency(tmp_path: Path) -> None:
    bench = make_bench(tmp_path)
    bench.create_directories()
    (bench.apps_path / "telephony").mkdir(parents=True)
    (bench.sites_path / "apps.txt").write_text("frappe\ntelephony\n")
    app = make_app(bench, "helpdesk")

    telephony = make_resolver("telephony")
    helpdesk = make_resolver("helpdesk", deps={"telephony": ""})
    helpdesk._registry = {"telephony": [telephony]}

    with (
        patch.object(Marketplace, "read_all_apps", return_value=[helpdesk]),
        patch.object(Marketplace, "get_current_frappe_version", return_value="16.0.0"),
        patch.object(Marketplace, "_load_registry", return_value=[]),
        patch.object(App, "install") as mock_install,
    ):
        result = AppDependencyInstaller(bench, app).install()

    mock_install.assert_not_called()
    assert [a.config.name for a in result] == ["telephony"]


def test_dependency_apps_falls_back_to_direct_deps_on_transitive_conflict(tmp_path: Path) -> None:
    """Regression: transitive conflicts keep direct installed dependencies."""
    bench = make_bench(tmp_path)
    bench.create_directories()
    (bench.apps_path / "telephony").mkdir(parents=True)
    (bench.sites_path / "apps.txt").write_text("frappe\ntelephony\n")
    app = make_app(bench, "helpdesk")

    telephony = make_resolver("telephony")
    helpdesk = make_resolver("helpdesk", deps={"telephony": ""})
    helpdesk._registry = {"telephony": [telephony]}

    with (
        patch.object(Marketplace, "read_all_apps", return_value=[helpdesk]),
        patch.object(Marketplace, "get_current_frappe_version", return_value="16.0.0"),
        patch.object(Marketplace, "_load_registry", return_value=[]),
        patch.object(
            Resolver, "resolve", side_effect=DependencyResolutionError("conflict deep in the graph")
        ),
    ):
        result = AppDependencyInstaller(bench, app).install()

    assert [a.config.name for a in result] == ["telephony"]


def test_install_propagates_registry_unavailable_instead_of_swallowing_as_not_found(
    tmp_path: Path,
) -> None:
    """RegistryUnavailableError propagates instead of looking like not-found."""
    bench = make_bench(tmp_path)
    bench.create_directories()
    app = make_app(bench, "helpdesk")

    with (
        patch.object(Marketplace, "get_current_frappe_version", return_value="16.0.0"),
        patch.object(Marketplace, "_load_registry", side_effect=RegistryUnavailableError("tampered")),
        pytest.raises(RegistryUnavailableError),
    ):
        AppDependencyInstaller(bench, app).install()


def test_install_raises_when_app_not_in_marketplace_but_requires_missing_apps(
    tmp_path: Path,
) -> None:
    bench = make_bench(tmp_path)
    bench.create_directories()
    app_dir = bench.apps_path / "india_compliance"
    app_dir.mkdir(parents=True)
    app_dir.joinpath("pyproject.toml").write_text(
        '[project]\nname = "india_compliance"\n\n[tool.bench.frappe-dependencies]\nerpnext = ">=15"\n'
    )
    app = make_app(bench, "india_compliance")

    with (
        patch.object(Marketplace, "read_all_apps", return_value=[]),
        patch.object(Marketplace, "get_current_frappe_version", return_value="16.0.0"),
        patch.object(Marketplace, "_load_registry", return_value=[]),
        pytest.raises(BenchError, match="isn't in the marketplace registry"),
    ):
        AppDependencyInstaller(bench, app).install()


def test_install_uses_the_dependency_ranges_the_checkout_declares(tmp_path: Path) -> None:
    bench = make_bench(tmp_path)
    bench.create_directories()
    app = make_app(bench, "crm")
    (bench.apps_path / "crm").mkdir(parents=True)
    # The branch head needs a newer whatsapp than the marketplace entry for crm says.
    (bench.apps_path / "crm" / "pyproject.toml").write_text(
        '[project]\nname = "crm"\n\n[tool.bench.frappe-dependencies]\n'
        'frappe = ">=16.0.0-dev"\nwhatsapp = ">=1.3.0,<2.0.0"\n'
    )
    old_whatsapp = make_resolver("whatsapp")
    crm = make_resolver("crm", deps={"whatsapp": ">=1.0.0,<2.0.0"})
    crm._registry = {"whatsapp": [old_whatsapp]}

    with (
        patch.object(Marketplace, "read_all_apps", return_value=[crm]),
        patch.object(Marketplace, "get_current_frappe_version", return_value="17.0.0-dev"),
        patch.object(Marketplace, "_load_registry", return_value=[]),
        patch.object(App, "install") as install,
        pytest.raises(DependencyResolutionError, match=r"whatsapp' has no version satisfying '>=1.3.0,<2.0.0'"),
    ):
        AppDependencyInstaller(bench, app).install()

    install.assert_not_called()


@pytest.mark.parametrize("pyproject", [None, '[project]\nname = "helpdesk"\n'])
def test_marketplace_dependencies_stay_when_the_checkout_declares_none(tmp_path: Path, pyproject: str | None) -> None:
    bench = make_bench(tmp_path)
    bench.create_directories()
    app = make_app(bench, "helpdesk")
    if pyproject is not None:
        (bench.apps_path / "helpdesk").mkdir(parents=True)
        (bench.apps_path / "helpdesk" / "pyproject.toml").write_text(pyproject)

    assert AppDependencyInstaller(bench, app).get_declared_dependencies() is None


def test_an_integration_is_not_a_dependency_to_install(tmp_path: Path) -> None:
    bench = make_bench(tmp_path)
    bench.create_directories()
    app = make_app(bench, "helpdesk")
    (bench.apps_path / "helpdesk").mkdir(parents=True)
    (bench.apps_path / "helpdesk" / "pyproject.toml").write_text(
        '[project]\nname = "helpdesk"\n\n[tool.bench.frappe-dependencies]\nfrappe = ">=16.0.0-dev"\n\n'
        '[tool.bench.frappe-integrations]\nwhatsapp = ">=1.7.0,<2.0.0"\n'
    )
    installer = AppDependencyInstaller(bench, app)

    assert installer.get_declared_dependencies() == {}
    assert "whatsapp" not in installer._missing_required_apps()


def test_a_malformed_dependency_table_fails_instead_of_using_the_marketplace(tmp_path: Path) -> None:
    bench = make_bench(tmp_path)
    bench.create_directories()
    app = make_app(bench, "crm")
    (bench.apps_path / "crm").mkdir(parents=True)
    (bench.apps_path / "crm" / "pyproject.toml").write_text('[tool.bench]\nfrappe-dependencies = "16"\n')

    with pytest.raises(AppValidationError, match="frappe-dependencies"):
        AppDependencyInstaller(bench, app).get_declared_dependencies()
