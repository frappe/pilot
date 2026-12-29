from __future__ import annotations

import functools
import hashlib
import io
import json
import subprocess
import tarfile
import threading
from http.server import SimpleHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from types import SimpleNamespace

import pytest

from pilot.core.app.prebuilt_assets import PrebuiltAssets
from pilot.exceptions import BenchError


def _app(tmp_path: Path) -> SimpleNamespace:
    path = tmp_path / "apps" / "myapp"
    (path / "myapp" / "public" / "dist" / "js").mkdir(parents=True)
    (path / "myapp" / "public" / "dist" / "js" / "old.bundle.AAAAAAAA.js").write_text("old")
    subprocess.run(["git", "init", "-q", str(path)], check=True)
    subprocess.run(["git", "-C", str(path), "-c", "user.email=t@t", "-c", "user.name=t", "commit", "-q", "--allow-empty", "-m", "c"], check=True)
    commit = subprocess.run(["git", "-C", str(path), "rev-parse", "HEAD"], capture_output=True, text=True).stdout.strip()
    return SimpleNamespace(path=path, installed_hash=commit, module_name="myapp", config=SimpleNamespace(name="myapp"))


def _publish(
    directory: Path, app, manifest: dict | None = None, checksum: str | None = None, extra: dict | None = None
) -> None:
    """What scripts/build-app-assets.sh writes: the archive and its .sha256."""
    name = f"myapp-{app.installed_hash}.tar.gz"
    manifest = manifest or {"app": "myapp", "commit": app.installed_hash, "paths": ["myapp/public/dist", "myapp/www/x.html"]}
    buffer = io.BytesIO()
    with tarfile.open(fileobj=buffer, mode="w:gz") as archive:
        files = {
            "manifest.json": json.dumps(manifest),
            "myapp/public/dist/js/new.bundle.BBBBBBBB.js": "new",
            "myapp/public/dist/island/dashboard.ABCD1234.js": "island",
            "myapp/www/x.html": "<html>",
            "myapp/public/app_builds/portal/index.js": "portal",
            **(extra or {}),
        }
        for member, content in files.items():
            data = content.encode()
            info = tarfile.TarInfo(member)
            info.size = len(data)
            archive.addfile(info, io.BytesIO(data))
    (directory / name).write_bytes(buffer.getvalue())
    (directory / f"{name}.sha256").write_text(f"{checksum or hashlib.sha256(buffer.getvalue()).hexdigest()}  {name}\n")


@pytest.fixture
def release(tmp_path: Path, monkeypatch):
    directory = tmp_path / "release"
    directory.mkdir()
    handler = functools.partial(SimpleHTTPRequestHandler, directory=str(directory))
    handler.log_message = lambda *args: None
    server = ThreadingHTTPServer(("127.0.0.1", 0), handler)
    threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.01}, daemon=True).start()
    monkeypatch.setattr(PrebuiltAssets, "release_url", f"http://127.0.0.1:{server.server_port}")
    yield directory
    server.shutdown()


def test_published_assets_replace_the_old_build(tmp_path: Path, release: Path) -> None:
    app = _app(tmp_path)
    _publish(release, app)

    assert PrebuiltAssets(app).install() is True

    dist = app.path / "myapp" / "public" / "dist" / "js"
    assert [path.name for path in dist.iterdir()] == ["new.bundle.BBBBBBBB.js"]
    assert (app.path / "myapp" / "www" / "x.html").read_text() == "<html>"


@pytest.mark.parametrize("has_studio_apps", [False, True])
def test_the_archive_tells_whether_it_has_the_studio_apps(tmp_path: Path, release: Path, has_studio_apps: bool) -> None:
    app = _app(tmp_path)
    paths = ["myapp/public/dist", *(["myapp/public/app_builds"] if has_studio_apps else [])]
    _publish(release, app, manifest={"app": "myapp", "commit": app.installed_hash, "paths": paths})
    prebuilt = PrebuiltAssets(app)

    assert prebuilt.install() is True

    assert prebuilt.has_studio_apps is has_studio_apps
    assert (app.path / "myapp" / "public" / "app_builds").is_dir() is has_studio_apps


def test_no_assets_for_this_commit_means_build(tmp_path: Path, release: Path) -> None:
    assert PrebuiltAssets(_app(tmp_path)).install() is False


def test_a_checksum_mismatch_is_an_error_not_a_silent_build(tmp_path: Path, release: Path) -> None:
    app = _app(tmp_path)
    _publish(release, app, checksum="0" * 64)

    with pytest.raises(BenchError, match="checksum"):
        PrebuiltAssets(app).install()


@pytest.mark.parametrize(
    ("manifest", "message"),
    [
        ({"app": "myapp", "commit": "0" * 40, "paths": []}, "another commit"),
        ({"app": "myapp", "commit": None, "paths": ["../../escape"]}, "outside the app"),
        ({"app": "myapp", "commit": None, "paths": ["."]}, "outside the app"),
        ({"app": "myapp", "commit": None, "paths": ["myapp/public/dist", "myapp/public/missing"]}, "do not contain"),
    ],
)
def test_a_wrong_manifest_is_refused(tmp_path: Path, release: Path, manifest: dict, message: str) -> None:
    app = _app(tmp_path)
    if manifest["commit"] is None:
        manifest["commit"] = app.installed_hash
    _publish(release, app, manifest=manifest)

    with pytest.raises(BenchError, match=message):
        PrebuiltAssets(app).install()


@pytest.mark.parametrize("path", ["myapp/hooks.py", "myapp/www/x.py", ".git/hooks/post-checkout"])
def test_a_path_that_no_build_writes_is_refused(tmp_path: Path, release: Path, path: str) -> None:
    app = _app(tmp_path)
    manifest = {"app": "myapp", "commit": app.installed_hash, "paths": ["myapp/public/dist", path]}
    _publish(release, app, manifest=manifest, extra={path: "x"})

    with pytest.raises(BenchError, match="not a build output"):
        PrebuiltAssets(app).install()


def test_a_refused_archive_leaves_the_current_build_in_place(tmp_path: Path, release: Path) -> None:
    app = _app(tmp_path)
    paths = ["myapp/public/dist", "myapp/public/missing"]
    _publish(release, app, manifest={"app": "myapp", "commit": app.installed_hash, "paths": paths})

    with pytest.raises(BenchError):
        PrebuiltAssets(app).install()

    assert (app.path / "myapp" / "public" / "dist" / "js" / "old.bundle.AAAAAAAA.js").exists()


def _manifest(app, **extra) -> dict:
    return {"app": "myapp", "commit": app.installed_hash, "paths": ["myapp/public/dist", "myapp/www/x.html"], **extra}


def test_the_build_s_assets_json_entries_travel_with_the_archive(tmp_path: Path, release: Path) -> None:
    # Keys such as Frappe page islands cannot be guessed from file names.
    app = _app(tmp_path)
    entries = {"myapp.dashboard.island.js": "/assets/myapp/dist/island/dashboard.ABCD1234.js"}
    _publish(release, app, _manifest(app, **{"assets.json": entries, "assets-rtl.json": {}}))

    prebuilt = PrebuiltAssets(app)
    assert prebuilt.install() is True

    assert prebuilt.asset_maps == {"assets.json": entries, "assets-rtl.json": {}}


def test_an_archive_without_assets_json_entries_keeps_the_file_name_scan(tmp_path: Path, release: Path) -> None:
    app = _app(tmp_path)
    _publish(release, app)

    prebuilt = PrebuiltAssets(app)
    prebuilt.install()

    assert prebuilt.asset_maps is None


def test_assets_json_entries_of_another_app_are_refused(tmp_path: Path, release: Path) -> None:
    app = _app(tmp_path)
    _publish(release, app, _manifest(app, **{"assets.json": {"desk.bundle.js": "/assets/frappe/dist/js/desk.js"}}))

    with pytest.raises(BenchError, match=r"invalid assets\.json"):
        PrebuiltAssets(app).install()


def test_merging_an_app_s_entries_drops_its_stale_keys(tmp_path: Path) -> None:
    from pilot.managers.python_assets import PythonAssetBuilder

    assets_json = tmp_path / "assets.json"
    assets_json.write_text(json.dumps({"old.bundle.js": "/assets/myapp/dist/js/old.js", "desk.bundle.js": "/assets/frappe/x.js"}))

    PythonAssetBuilder.merge_json(assets_json, {"new.bundle.js": "/assets/myapp/dist/js/new.js"}, replacing="/assets/myapp/")

    assert json.loads(assets_json.read_text()) == {
        "desk.bundle.js": "/assets/frappe/x.js",
        "new.bundle.js": "/assets/myapp/dist/js/new.js",
    }


def _release_archive(release: Path, name: str, files: dict[str, str]) -> None:
    """Publish `name` with these members and its .sha256."""
    buffer = io.BytesIO()
    with tarfile.open(fileobj=buffer, mode="w:gz") as archive:
        for member, content in files.items():
            info = tarfile.TarInfo(member)
            info.size = len(content)
            archive.addfile(info, io.BytesIO(content.encode()))
    (release / name).write_bytes(buffer.getvalue())
    (release / f"{name}.sha256").write_text(f"{hashlib.sha256(buffer.getvalue()).hexdigest()}  {name}\n")


def _frappe_with_islands(tmp_path: Path, release: Path, other_app_has_islands: bool) -> SimpleNamespace:
    """A frappe archive with Frappe's own page island, on a bench whose islands include crm's."""
    app = _app(tmp_path)
    app.config.name = "frappe"
    app.module_name = "frappe"
    other_app = SimpleNamespace(module_name="crm", has_page_islands=other_app_has_islands)
    app.bench = SimpleNamespace(apps=lambda: [app, other_app])
    islands = app.path / "frappe" / "public" / "dist" / "page-island"
    islands.mkdir(parents=True)
    (islands / "crm.page.board.js").write_text("crm island")
    manifest = {
        "app": "frappe",
        "commit": app.installed_hash,
        "paths": ["frappe/public/dist"],
        "assets.json": {
            "desk.bundle.js": "/assets/frappe/dist/js/desk.bundle.CCCCCCCC.js",
            "frappe.page.setup.js": "/assets/frappe/dist/page-island/setup.js",
        },
    }
    _release_archive(
        release,
        f"frappe-{app.installed_hash}.tar.gz",
        {
            "manifest.json": json.dumps(manifest),
            "frappe/public/dist/js/desk.bundle.CCCCCCCC.js": "desk",
            "frappe/public/dist/page-island/setup.js": "frappe island",
        },
    )
    return app


def test_a_frappe_archive_keeps_the_bench_s_page_islands_for_other_apps(tmp_path: Path, release: Path) -> None:
    """Frappe builds every app's page islands into one dist; the bench rebuilds them after."""
    app = _frappe_with_islands(tmp_path, release, other_app_has_islands=True)
    prebuilt = PrebuiltAssets(app)

    assert prebuilt.install() is True

    islands = app.path / "frappe" / "public" / "dist" / "page-island"
    assert sorted(path.name for path in islands.iterdir()) == ["crm.page.board.js"]
    assert (app.path / "frappe" / "public" / "dist" / "js" / "desk.bundle.CCCCCCCC.js").exists()
    assert prebuilt.has_page_islands is False
    assert prebuilt.asset_maps == {"assets.json": {"desk.bundle.js": "/assets/frappe/dist/js/desk.bundle.CCCCCCCC.js"}}


def test_a_frappe_archive_s_page_islands_serve_a_bench_with_only_frappe_pages(tmp_path: Path, release: Path) -> None:
    app = _frappe_with_islands(tmp_path, release, other_app_has_islands=False)
    prebuilt = PrebuiltAssets(app)

    assert prebuilt.install() is True

    islands = app.path / "frappe" / "public" / "dist" / "page-island"
    assert sorted(path.name for path in islands.iterdir()) == ["setup.js"]
    assert prebuilt.has_page_islands is True
    assert "frappe.page.setup.js" in prebuilt.asset_maps["assets.json"]


@pytest.mark.parametrize("has_page_islands", [False, True])
def test_the_archive_tells_whether_it_has_the_app_s_page_islands(
    tmp_path: Path, release: Path, has_page_islands: bool
) -> None:
    app = _app(tmp_path)
    pages = {"myapp/public/dist/island/pages/myapp.page.board.island.A.js": "page"}
    _publish(release, app, extra=pages if has_page_islands else None)

    prebuilt = PrebuiltAssets(app)
    assert prebuilt.install() is True

    assert prebuilt.has_page_islands is has_page_islands


def _frappe_archive_with_own_page_islands(tmp_path: Path, release: Path, other_app_has_islands: bool) -> SimpleNamespace:
    """A newer Frappe archive, with its pages in island/pages, on a bench with the shared build."""
    app = _frappe_with_islands(tmp_path, release, other_app_has_islands=other_app_has_islands)
    manifest = {"app": "frappe", "commit": app.installed_hash, "paths": ["frappe/public/dist"]}
    _release_archive(
        release,
        f"frappe-{app.installed_hash}.tar.gz",
        {
            "manifest.json": json.dumps(manifest),
            "frappe/public/dist/island/pages/frappe.page.setup.island.A.js": "frappe page",
        },
    )
    return app


def test_a_frappe_archive_with_its_own_page_islands_drops_a_shared_build_of_only_frappe_pages(
    tmp_path: Path, release: Path
) -> None:
    app = _frappe_archive_with_own_page_islands(tmp_path, release, other_app_has_islands=False)
    prebuilt = PrebuiltAssets(app)

    assert prebuilt.install() is True

    dist = app.path / "frappe" / "public" / "dist"
    assert prebuilt.has_page_islands is True
    assert not (dist / "page-island").exists()
    assert (dist / "island" / "pages" / "frappe.page.setup.island.A.js").exists()


def test_a_frappe_archive_with_its_own_page_islands_keeps_other_apps_shared_build_for_the_rebuild(
    tmp_path: Path, release: Path
) -> None:
    """Frappe's page build finds the shared build, removes it and builds every app's pages."""
    app = _frappe_archive_with_own_page_islands(tmp_path, release, other_app_has_islands=True)
    prebuilt = PrebuiltAssets(app)

    assert prebuilt.install() is True

    dist = app.path / "frappe" / "public" / "dist"
    assert prebuilt.has_page_islands is False
    assert (dist / "page-island" / "crm.page.board.js").read_text() == "crm island"
    assert (dist / "island" / "pages" / "frappe.page.setup.island.A.js").exists()


def test_replacing_frappe_s_entries_keeps_page_island_entries(tmp_path: Path) -> None:
    from pilot.core.app.prebuilt_assets import PAGE_ISLAND_URL
    from pilot.managers.python_assets import PythonAssetBuilder

    assets_json = tmp_path / "assets.json"
    island = {"crm.page.board.js": f"{PAGE_ISLAND_URL}board.js"}
    assets_json.write_text(json.dumps({"desk.bundle.js": "/assets/frappe/dist/js/old.js", **island}))

    PythonAssetBuilder.merge_json(
        assets_json, {"desk.bundle.js": "/assets/frappe/dist/js/new.js"}, replacing="/assets/frappe/", keeping=PAGE_ISLAND_URL
    )

    assert json.loads(assets_json.read_text()) == {"desk.bundle.js": "/assets/frappe/dist/js/new.js", **island}


@pytest.mark.parametrize(
    ("url", "message"),
    [
        ("/assets/myapp/dist/js/missing.js", "missing file"),
        ("/assets/myapp/app_builds/portal/index.js", "missing file"),
        ("/assets/myapp/../www/x.html", "invalid URL"),
    ],
)
def test_invalid_asset_urls_leave_the_current_build_in_place(
    tmp_path: Path, release: Path, url: str, message: str
) -> None:
    app = _app(tmp_path)
    _publish(release, app, _manifest(app, **{"assets.json": {"desk.bundle.js": url}}))

    with pytest.raises(BenchError, match=message):
        PrebuiltAssets(app).install()

    dist = app.path / "myapp" / "public" / "dist" / "js"
    assert [path.name for path in dist.iterdir()] == ["old.bundle.AAAAAAAA.js"]
    assert not (app.path / "myapp" / "www" / "x.html").exists()


def test_prebuilt_assets_use_the_python_module_name(tmp_path: Path, release: Path) -> None:
    app = _app(tmp_path)
    app.config.name = "my-app-checkout"
    _publish(
        release,
        app,
        _manifest(app, **{"assets.json": {"bundle": "/assets/myapp/dist/js/new.bundle.BBBBBBBB.js"}}),
    )

    assert PrebuiltAssets(app).install()


@pytest.mark.parametrize("changed", [False, True])
def test_translations_follow_the_app_checkout(tmp_path: Path, release: Path, changed: bool) -> None:
    app = _app(tmp_path)
    app.bench = SimpleNamespace(path=tmp_path)
    app.path = app.path.rename(tmp_path / "apps" / "custom-checkout")
    compiler = tmp_path / "apps/frappe/frappe/gettext/translate.py"
    compiler.parent.mkdir(parents=True)
    compiler.write_text("compiler")
    locale = app.path / "myapp/locale"
    locale.mkdir()
    (locale / "de.po").write_text("changed" if changed else "original")
    key = "de/LC_MESSAGES/myapp.mo"
    manifest = {
        "compiler": hashlib.sha256(b"compiler").hexdigest(),
        "sources": {key: hashlib.sha256(b"original").hexdigest()},
        "catalogs": {key: hashlib.sha256(b"compiled").hexdigest()},
    }
    _publish(release, app, extra={
        "translations/manifest.json": json.dumps(manifest),
        f"translations/sites/assets/locale/{key}": "compiled",
    })
    assert PrebuiltAssets(app).install() is not changed
    target = tmp_path / "sites/assets/locale" / key
    if changed:
        assert not target.exists()
        assert (app.path / "myapp/public/dist/js/old.bundle.AAAAAAAA.js").exists()
    else:
        assert target.read_text() == "compiled"
