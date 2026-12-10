from __future__ import annotations

import json
import subprocess
from pathlib import Path

import pytest

from pilot.config import AppConfig
from pilot.core.app import App
from pilot.internal.git import GitRepo
from tests.pilot.managers.test_managers_extra import make_bench

_PYPROJECT = """[tool.bench.assets]
build_dir = "./frontend"
out_dir = "../crm/public/frontend"
index_html_path = "../crm/www/crm.html"
"""


def _git(path: Path, *args: str) -> None:
    subprocess.run(["git", "-C", str(path), "-c", "user.email=t@t", "-c", "user.name=t", *args], check=True)


@pytest.fixture
def app(tmp_path: Path) -> App:
    """A committed app with a SPA declared the Vite way, relative to its build_dir."""
    bench = make_bench(tmp_path)
    path = bench.apps_path / "crm"
    files = {
        "pyproject.toml": _PYPROJECT,
        "crm/www/crm.html": "<html>",
        "crm/public/frontend/index.js": "built",
        "frontend/components.d.ts": "declare",
        "frontend/src/App.vue": "<template/>",
        "yarn.lock": "lock",
    }
    for name, content in files.items():
        (path / name).parent.mkdir(parents=True, exist_ok=True)
        (path / name).write_text(content)
    subprocess.run(["git", "init", "-q", str(path)], check=True)
    _git(path, "add", "-A")
    _git(path, "commit", "-q", "-m", "init")
    return App(AppConfig(name="crm", repo="https://github.com/frappe/crm", branch="develop"), bench)


def test_a_clean_checkout_has_no_source_changes(app: App) -> None:
    assert app.has_source_changes is False


def test_a_commit_pinned_behind_a_shallow_clone_s_tip_has_no_source_changes(app: App, tmp_path: Path) -> None:
    """Pilot clones the branch tip with depth 1, then fetches the pinned commit with depth 1;
    the two share no history, so the pinned commit reads as ahead of its upstream."""
    origin = tmp_path / "origin"
    app.path.rename(origin)
    pinned = GitRepo(origin).head_sha
    branch = GitRepo(origin).branch
    _git(origin, "commit", "-q", "--allow-empty", "-m", "tip")
    _git(tmp_path, "clone", "-q", "--depth", "1", "--branch", branch, f"file://{origin}", str(app.path))
    _git(app.path, "fetch", "-q", "--depth", "1", "origin", pinned)
    _git(app.path, "checkout", "-q", "-B", branch, "FETCH_HEAD")

    assert GitRepo(app.path).has_unpushed_commits is True
    assert app.has_source_changes is False


def test_files_the_asset_build_rewrites_do_not_count(app: App) -> None:
    for name in ("crm/www/crm.html", "crm/public/frontend/index.js", "frontend/components.d.ts"):
        (app.path / name).write_text("rebuilt")
    (app.path / "crm/public/frontend/new-chunk.js").write_text("new")

    assert app.has_source_changes is False


@pytest.mark.parametrize("name", ["frontend/src/App.vue", "yarn.lock"])
def test_an_edit_outside_the_build_outputs_counts(app: App, name: str) -> None:
    # A changed lockfile is a dependency change the published assets did not build with.
    (app.path / name).write_text("edited")

    assert app.has_source_changes is True


def test_a_rename_lists_only_its_new_path(app: App) -> None:
    _git(app.path, "mv", "frontend/src/App.vue", "frontend/src/Main.vue")

    assert GitRepo(app.path).changed_paths == ["frontend/src/Main.vue"]


def _write_page(app: App, name: str, **fields: str) -> None:
    page = app.path / "crm" / "crm" / "page" / name
    page.mkdir(parents=True)
    (page / f"{name}.json").write_text(json.dumps({"doctype": "Page", "name": name, **fields}))


def test_an_app_with_a_frappe_ui_page_has_page_islands(app: App) -> None:
    assert app.has_page_islands is False

    _write_page(app, "board", type="Frappe UI")

    assert app.has_page_islands is True


def test_page_islands_in_the_app_s_own_dist_are_built(app: App) -> None:
    assert app.has_built_page_islands is False

    (app.path / "crm" / "public" / "dist" / "island" / "pages").mkdir(parents=True)

    assert app.has_built_page_islands is True


def test_pages_frappe_does_not_build_are_not_page_islands(app: App) -> None:
    _write_page(app, "pipeline", type="Frappe UI", island="crm.pipeline")
    _write_page(app, "legacy", type="Page")

    assert app.has_page_islands is False


def test_an_app_with_an_exported_studio_app_has_studio_apps(app: App) -> None:
    # Frappe keeps its Studio editor in studio/frontend, which is not a Studio app.
    (app.path / "studio" / "frontend").mkdir(parents=True)
    (app.path / "studio" / "frontend" / "package.json").write_text("{}")
    assert app.has_studio_apps is False

    (app.path / "studio" / "Help-Desk").mkdir()
    (app.path / "studio" / "Help-Desk" / "help_desk.json").write_text("{}")

    assert app.has_studio_apps is True


def test_a_studio_build_does_not_count_even_when_git_does_not_ignore_it(app: App) -> None:
    build = app.path / "crm" / "public" / "app_builds" / "portal" / "index.js"
    build.parent.mkdir(parents=True)
    build.write_text("built")

    assert app.has_source_changes is False


def test_a_failed_build_leaves_its_lockfiles_and_they_do_not_count(app: App) -> None:
    with pytest.raises(RuntimeError), app.record_lockfiles_on_failure():
        (app.path / "yarn.lock").write_text("rewritten by yarn install")
        (app.path / "frontend/yarn.lock").write_text("created by yarn install")
        raise RuntimeError("build ran out of memory")

    assert (app.path / "yarn.lock").read_text() == "rewritten by yarn install"
    assert (app.path / "frontend/yarn.lock").read_text() == "created by yarn install"
    assert app.has_source_changes is False


def test_an_edit_after_a_failed_build_counts_again(app: App) -> None:
    with pytest.raises(RuntimeError), app.record_lockfiles_on_failure():
        (app.path / "yarn.lock").write_text("rewritten by yarn install")
        raise RuntimeError("build failed")

    (app.path / "yarn.lock").write_text("edited by a developer")

    assert app.has_source_changes is True


def test_a_lockfile_edit_made_before_a_failed_build_still_counts(app: App) -> None:
    (app.path / "yarn.lock").write_text("edited by a developer")

    with pytest.raises(RuntimeError), app.record_lockfiles_on_failure():
        raise RuntimeError("build failed")

    assert app.failed_build_lockfiles == {}
    assert app.has_source_changes is True


def test_a_successful_build_records_nothing(app: App) -> None:
    with app.record_lockfiles_on_failure():
        (app.path / "yarn.lock").write_text("updated")

    assert app.failed_build_lockfiles == {}
    assert app.has_source_changes is True
