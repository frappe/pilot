from __future__ import annotations

import os
from pathlib import Path
from unittest.mock import patch

import pytest

import pilot
from admin.backend import frontend
from pilot.exceptions import BenchError


def _layout(root: Path, *, source: bool, dist: bool) -> None:
    if source:
        pkg = root / "admin" / "frontend" / "dashboard" / "package.json"
        pkg.parent.mkdir(parents=True, exist_ok=True)
        pkg.write_text("{}")
    if dist:
        assets = root / "admin" / "backend" / "static" / "dashboard" / "assets"
        assets.mkdir(parents=True, exist_ok=True)
        (assets.parent / "index.html").write_text("<!doctype html>")


def write_build_output(argv, **kwargs) -> None:
    if argv[:3] != ["npm", "run", "build"]:
        return
    staged = Path(argv[-1])
    (staged / "assets").mkdir(parents=True)
    (staged / "assets" / "new.js").write_text("new asset")
    (staged / "index.html").write_text("new index")


def _ensure(root: Path, *, is_dev: bool) -> object:
    with (
        patch.object(pilot, "is_dev_build", is_dev),
        patch("pilot.core.server.Server.root", root),
        patch.object(frontend, "build_admin_frontend") as build,
    ):
        frontend.ensure_admin_frontend()
    return build


def test_released_install_serves_dist_without_building(tmp_path: Path) -> None:
    _layout(tmp_path, source=True, dist=True)
    build = _ensure(tmp_path, is_dev=False)
    build.assert_not_called()


def test_dev_build_compiles_from_source(tmp_path: Path) -> None:
    _layout(tmp_path, source=True, dist=True)
    build = _ensure(tmp_path, is_dev=True)
    build.assert_called_once()


def test_build_frontend_skips_when_dist_already_exists(tmp_path: Path) -> None:
    frontend_dir = tmp_path / "frontend" / "dashboard"
    dist_dir = tmp_path / "dist"
    frontend_dir.mkdir(parents=True)
    (dist_dir / "assets").mkdir(parents=True)
    (dist_dir / "index.html").write_text("old index")

    with patch("pilot.internal.command.run_command") as run_command:
        frontend._build_frontend(frontend_dir, dist_dir, "dashboard", lambda message: None)
    run_command.assert_not_called()


def test_build_frontend_rebuilds_when_source_changed_after_the_build(tmp_path: Path) -> None:
    frontend_dir = tmp_path / "frontend" / "dashboard"
    dist_dir = tmp_path / "dist"
    frontend_dir.mkdir(parents=True)
    (dist_dir / "assets").mkdir(parents=True)
    (dist_dir / "index.html").write_text("old index")
    source = frontend_dir / "src" / "App.vue"
    source.parent.mkdir()
    source.write_text("<template/>")
    built_at = (dist_dir / "index.html").stat().st_mtime
    os.utime(source, (built_at + 60, built_at + 60))

    with patch("pilot.internal.command.run_command", side_effect=write_build_output):
        frontend._build_frontend(frontend_dir, dist_dir, "dashboard", lambda message: None)
    assert (dist_dir / "index.html").read_text() == "new index"


def test_build_frontend_rebuilds_when_an_extra_source_changed_after_the_build(tmp_path: Path) -> None:
    frontend_dir = tmp_path / "frontend" / "in-app-embed"
    dist_dir = tmp_path / "dist"
    frontend_dir.mkdir(parents=True)
    (dist_dir / "assets").mkdir(parents=True)
    (dist_dir / "index.html").write_text("old index")
    shared_source = tmp_path / "frontend" / "cloud-sdk" / "index.ts"
    shared_source.parent.mkdir()
    shared_source.write_text("export {}")
    built_at = (dist_dir / "index.html").stat().st_mtime
    os.utime(shared_source, (built_at + 60, built_at + 60))

    with patch("pilot.internal.command.run_command", side_effect=write_build_output):
        frontend._build_frontend(
            frontend_dir,
            dist_dir,
            "in-app-embed",
            lambda message: None,
            extra_sources=[shared_source.parent],
        )
    assert (dist_dir / "index.html").read_text() == "new index"


def test_build_frontend_ignores_changes_outside_its_own_source(tmp_path: Path) -> None:
    frontend_dir = tmp_path / "frontend" / "dashboard"
    dist_dir = tmp_path / "dist"
    frontend_dir.mkdir(parents=True)
    (dist_dir / "assets").mkdir(parents=True)
    (dist_dir / "index.html").write_text("old index")
    sibling_source = tmp_path / "frontend" / "editor" / "src" / "App.vue"
    sibling_source.parent.mkdir(parents=True)
    sibling_source.write_text("<template/>")
    built_at = (dist_dir / "index.html").stat().st_mtime
    os.utime(sibling_source, (built_at + 60, built_at + 60))

    with patch("pilot.internal.command.run_command") as run_command:
        frontend._build_frontend(frontend_dir, dist_dir, "dashboard", lambda message: None)
    run_command.assert_not_called()


def test_build_frontend_ignores_generated_declaration_files(tmp_path: Path) -> None:
    frontend_dir = tmp_path / "frontend" / "in-app-embed"
    dist_dir = tmp_path / "dist"
    frontend_dir.mkdir(parents=True)
    (dist_dir / "assets").mkdir(parents=True)
    (dist_dir / "index.html").write_text("old index")
    generated = frontend_dir / "auto-imports.d.ts"
    generated.write_text("export {}")
    built_at = (dist_dir / "index.html").stat().st_mtime
    os.utime(generated, (built_at + 60, built_at + 60))

    with patch("pilot.internal.command.run_command") as run_command:
        frontend._build_frontend(frontend_dir, dist_dir, "in-app-embed", lambda message: None)
    run_command.assert_not_called()


def test_build_frontend_ignores_changes_in_node_modules(tmp_path: Path) -> None:
    frontend_dir = tmp_path / "frontend" / "dashboard"
    dist_dir = tmp_path / "dist"
    (dist_dir / "assets").mkdir(parents=True)
    (dist_dir / "index.html").write_text("old index")
    package = frontend_dir / "node_modules" / "vue" / "index.js"
    package.parent.mkdir(parents=True)
    package.write_text("export {}")
    built_at = (dist_dir / "index.html").stat().st_mtime
    os.utime(package, (built_at + 60, built_at + 60))

    with patch("pilot.internal.command.run_command") as run_command:
        frontend._build_frontend(frontend_dir, dist_dir, "dashboard", lambda message: None)
    run_command.assert_not_called()


def test_build_frontend_skips_when_in_app_embed_outputs_exist(tmp_path: Path) -> None:
    frontend_dir = tmp_path / "frontend" / "dashboard"
    dist_dir = tmp_path / "dist"
    frontend_dir.mkdir(parents=True)
    (dist_dir / "esm").mkdir(parents=True)
    (dist_dir / "cloud-settings.js").write_text("// iife")
    (dist_dir / "esm" / "cloud-settings.js").write_text("export {}")

    with patch("pilot.internal.command.run_command") as run_command:
        frontend._build_frontend(frontend_dir, dist_dir, "in-app-embed", lambda message: None)
    run_command.assert_not_called()


def test_build_frontend_rebuilds_an_in_app_embed_without_the_sdk_runtime(tmp_path: Path) -> None:
    frontend_dir = tmp_path / "frontend" / "dashboard"
    dist_dir = tmp_path / "dist"
    frontend_dir.mkdir(parents=True)
    dist_dir.mkdir(parents=True)
    (dist_dir / "cloud-settings.js").write_text("// iife from an older Pilot")

    def write_embed(command, **kwargs) -> None:
        if command[:3] != ["npm", "run", "build"]:
            return
        staged = Path(command[-1])
        (staged / "esm").mkdir(parents=True)
        (staged / "cloud-settings.js").write_text("// iife")
        (staged / "esm" / "cloud-settings.js").write_text("export {}")

    with patch("pilot.internal.command.run_command", side_effect=write_embed) as run_command:
        frontend._build_frontend(frontend_dir, dist_dir, "in-app-embed", lambda message: None)
    run_command.assert_called()
    assert (dist_dir / "esm" / "cloud-settings.js").is_file()


def test_build_frontend_builds_when_dist_is_missing(tmp_path: Path) -> None:
    frontend_dir = tmp_path / "frontend" / "dashboard"
    dist_dir = tmp_path / "dist"
    frontend_dir.mkdir(parents=True)

    with patch("pilot.internal.command.run_command", side_effect=write_build_output) as run_command:
        frontend._build_frontend(frontend_dir, dist_dir, "dashboard", lambda message: None)
    command = run_command.call_args.args[0]
    assert command[:5] == ["npm", "run", "build", "--", "--outDir"]
    assert Path(command[-1]) != dist_dir
    assert (dist_dir / "index.html").read_text() == "new index"


def test_build_frontend_forces_rebuild_even_when_dist_exists(tmp_path: Path) -> None:
    frontend_dir = tmp_path / "frontend" / "dashboard"
    dist_dir = tmp_path / "dist"
    frontend_dir.mkdir(parents=True)
    (dist_dir / "assets").mkdir(parents=True)
    (dist_dir / "index.html").write_text("old index")
    (dist_dir / "assets" / "old.js").write_text("old asset")

    with patch("pilot.internal.command.run_command", side_effect=write_build_output):
        frontend._build_frontend(frontend_dir, dist_dir, "dashboard", lambda message: None, force=True)
    assert (dist_dir / "index.html").read_text() == "new index"
    assert (dist_dir / "assets" / "old.js").read_text() == "old asset"
    assert (dist_dir / "assets" / "new.js").read_text() == "new asset"


def test_incomplete_build_keeps_the_served_frontend(tmp_path: Path) -> None:
    dist_dir = tmp_path / "dist"
    (dist_dir / "assets").mkdir(parents=True)
    (dist_dir / "index.html").write_text("old index")
    (dist_dir / "assets" / "old.js").write_text("old asset")
    with patch("pilot.internal.command.run_command"), pytest.raises(BenchError, match="complete frontend"):
        frontend._build_frontend(tmp_path, dist_dir, "dashboard", lambda message: None, force=True)
    assert (dist_dir / "index.html").read_text() == "old index"
    assert (dist_dir / "assets" / "old.js").read_text() == "old asset"


def test_released_install_without_dist_raises(tmp_path: Path) -> None:
    _layout(tmp_path, source=True, dist=False)
    with (
        patch.object(pilot, "is_dev_build", False),
        patch("pilot.core.server.Server.root", tmp_path),
        pytest.raises(BenchError, match="missing from this release"),
    ):
        frontend.ensure_admin_frontend()


def test_build_admin_frontend_builds_while_holding_the_shared_build_lock(tmp_path: Path) -> None:
    events = []
    with (
        patch("pilot.core.server.Server.root", tmp_path),
        patch.object(frontend, "exclusive_file_lock") as lock,
        patch.object(frontend, "_check_node_version"),
        patch.object(frontend, "_find_frontend"),
        patch.object(frontend, "_find_editor"),
        patch.object(frontend, "_find_in_app_embed"),
        patch.object(frontend, "_build_frontend", side_effect=lambda *args, **kwargs: events.append(args[2])),
    ):
        lock.return_value.__enter__.side_effect = lambda: events.append("locked")
        lock.return_value.__exit__.side_effect = lambda *args: events.append("unlocked")
        frontend.build_admin_frontend()

    # A second bench's init waits here instead of sharing node_modules mid-install.
    lock.assert_called_once_with(tmp_path / "admin" / "backend" / "static" / "build")
    assert events == ["locked", "dashboard", "editor", "in-app-embed", "unlocked"]
