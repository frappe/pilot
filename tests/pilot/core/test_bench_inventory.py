"""Tests for BenchInventory.app()/apps() branch resolution."""

from __future__ import annotations

import json
import subprocess
from pathlib import Path
from unittest.mock import MagicMock

from pilot.config import AppConfig
from pilot.core.bench.inventory import BenchInventory


def _git(path: Path, *args: str) -> None:
    subprocess.run(["git", "-C", str(path), *args], check=True, capture_output=True)


def _init_repo(path: Path) -> None:
    path.mkdir(parents=True)
    subprocess.run(["git", "init", "-q", "-b", "develop", str(path)], check=True)
    _git(path, "config", "user.email", "t@t.com")
    _git(path, "config", "user.name", "t")
    (path / "file").write_text("init")
    _git(path, "add", "file")
    _git(path, "commit", "-q", "-m", "init")


def test_app_falls_back_to_configured_branch_when_detached(tmp_path: Path) -> None:
    """A revert leaves the repo in detached HEAD; the configured branch should still resolve."""
    apps_path = tmp_path / "apps"
    app_path = apps_path / "frappe"
    _init_repo(app_path)
    _git(app_path, "checkout", "--detach", "HEAD")

    mock_bench = MagicMock()
    mock_bench.apps_path = apps_path
    mock_bench.config.apps = [AppConfig(name="frappe", repo="", branch="develop")]

    app = BenchInventory(mock_bench).app("frappe")

    assert app.config.branch == "develop"


def test_app_prefers_live_branch_over_configured_branch(tmp_path: Path) -> None:
    apps_path = tmp_path / "apps"
    app_path = apps_path / "frappe"
    _init_repo(app_path)

    mock_bench = MagicMock()
    mock_bench.apps_path = apps_path
    mock_bench.config.apps = [AppConfig(name="frappe", repo="", branch="version-15")]

    app = BenchInventory(mock_bench).app("frappe")

    assert app.config.branch == "develop"


def test_apps_carry_follow_branch_from_bench_toml(tmp_path: Path) -> None:
    apps_path = tmp_path / "apps"
    _init_repo(apps_path / "myapp")
    _init_repo(apps_path / "frappe")

    mock_bench = MagicMock()
    mock_bench.apps_path = apps_path
    mock_bench.config.apps = [AppConfig(name="myapp", repo="", branch="develop", follow_branch=True)]

    inventory = BenchInventory(mock_bench)
    follow_branch_by_name = {app.config.name: app.config.follow_branch for app in inventory.apps()}

    assert inventory.app("myapp").config.follow_branch is True
    assert follow_branch_by_name == {"frappe": False, "myapp": True}


def test_names_that_nginx_cannot_serve_are_left_out(tmp_path: Path) -> None:
    config = {"domains": ["ok.example.com", "a.com; }"], "host_name": "https://x.com; }"}
    for name in ("site_1.localhost", "bad name"):
        (tmp_path / "sites" / name).mkdir(parents=True)
        (tmp_path / "sites" / name / "site_config.json").write_text(json.dumps(config))
    bench = MagicMock(sites_path=tmp_path / "sites")

    (site,) = BenchInventory(bench).sites()

    assert site.config.name == "site_1.localhost"
    assert [domain.name for domain in site.config.domains] == ["ok.example.com"]
    assert site.config.primary_domain == ""
