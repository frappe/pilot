from __future__ import annotations

import hashlib
import json
import posixpath
import shutil
import tempfile
import urllib.error
import urllib.request
from collections.abc import Callable
from pathlib import Path
from typing import TYPE_CHECKING

from pilot.exceptions import BenchError

if TYPE_CHECKING:
    from pilot.core.app import App

# Older Frappe builds every app's page islands here; its archive holds only its own.
# Kept for backwards compatibility with such benches. Remove, with _carry_over_page_islands,
# once version-16 releases carry frappe/frappe#49270.
PAGE_ISLAND_DIR = Path("frappe/public/dist/page-island")
PAGE_ISLAND_URL = "/assets/frappe/dist/page-island/"
# Newer Frappe (frappe/frappe#49270) has each app build its own here, so the app's archive carries them.
APP_PAGE_ISLAND_DIR = Path("public/dist/island/pages")


def digest(file: Path) -> str:
    with file.open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


def _asset_tables(app: App) -> list[dict]:
    """The asset tables from the app's bench config."""
    from pilot.core.app.validator.base import bench_table

    assets = bench_table(app).get("assets", [])
    return [spa for spa in ([assets] if isinstance(assets, dict) else assets) if isinstance(spa, dict)]


def _build_dir(spa: dict) -> str:
    """The normalized build directory of an asset table."""
    return posixpath.normpath(str(spa.get("build_dir", "")) or ".")


def asset_build_dirs(app: App) -> list[str]:
    """Frontend directories inside the app that `[tool.bench.assets]` builds, relative to the app root."""
    build_dirs = [_build_dir(spa) for spa in _asset_tables(app)]
    return [build_dir for build_dir in build_dirs if build_dir != "." and not build_dir.startswith("..")]


def build_output_paths(app: App, *, include_html: bool = True) -> list[str]:
    """Paths from `[tool.bench.assets]` that the asset build rewrites, relative to the app root."""
    keys = ("out_dir", "index_html_path") if include_html else ("out_dir",)
    paths = []
    for spa in _asset_tables(app):
        build_dir = _build_dir(spa)
        for key in keys:
            if path := str(spa.get(key, "")):
                # Vite-style "../" paths are relative to build_dir, others to the app root.
                base = build_dir if path.startswith("../") else "."
                paths.append(posixpath.normpath(posixpath.join(base, path)))
    return paths


class PrebuiltAssets:
    """Assets the app's CI built for one commit (scripts/build-app-assets.sh), published on
    its GitHub release `assets-<branch>` as `<app>-<commit>.tar.gz` with a `.sha256`."""

    download_timeout_seconds = 60

    def __init__(self, app: App) -> None:
        self.app = app
        # The archive's assets.json entries; None for archives without them.
        self.asset_maps: dict[str, dict[str, str]] | None = None
        self.has_page_islands = False
        self.has_studio_apps = False
        self.node: dict | None = None
        self.ensure_dependencies: Callable[[], None] = lambda: None

    def install(self) -> bool:
        """Swap in the assets built for HEAD. False when none are published or the download
        fails, so the caller builds. A wrong checksum or manifest is an error, not a build."""
        base_url = self.release_url
        commit = self.app.installed_hash
        if not base_url or not commit:
            return False
        name = f"{self.app.module_name}-{commit}.tar.gz"
        try:
            with urllib.request.urlopen(f"{base_url}/{name}.sha256", timeout=self.download_timeout_seconds) as response:
                expected = response.read().decode().split()[0]
        except (urllib.error.URLError, OSError, IndexError) as error:
            print(f"  No prebuilt assets for {self.app.module_name} at {commit[:10]} ({error}).")
            return False

        print(f"  Downloading prebuilt assets for {self.app.module_name} at {commit[:10]}...")
        with tempfile.TemporaryDirectory(dir=self.app.path.parent, prefix=f".{name}-") as work:
            archive = Path(work) / name
            try:
                digest = self._download(f"{base_url}/{name}", archive)
            except (urllib.error.URLError, OSError) as error:
                print(f"  Could not download prebuilt assets ({error}); building instead.")
                return False
            if digest != expected:
                raise BenchError(f"Prebuilt assets for {name} do not match their checksum.")
            from pilot.core.app.translation_assets import IncompatibleTranslations

            try:
                self._swap_in(archive, Path(work) / "files", commit)
            except IncompatibleTranslations as error:
                print(f"  Building from source: {error}")
                return False
        return True

    def install_node_dependencies(self) -> bool:
        """Only fetch the separate archive when the target needs this exact install."""
        from pilot.core.app import prebuilt_node

        path = self.app.path
        if not self.node or self.app.module_name != "frappe" or (path / "node_modules").is_symlink():
            return False
        key = prebuilt_node.fingerprint(path)
        if not key or key != self.node.get("key"):
            return False
        if (
            self.node.get("delta")
            and (path / "node_modules/.yarn-integrity").is_file()
            and self._fetch_dependencies(self.node, delta=True)
        ):
            return True
        return self._fetch_dependencies(self.node, delta=False)

    def _fetch_dependencies(self, metadata: dict, *, delta: bool) -> bool:
        from pilot.core.app import prebuilt_node

        path = self.app.path
        kind = "delta" if delta else "node"
        name = f"frappe-{kind}-{self.app.installed_hash}.tar.gz"
        with tempfile.TemporaryDirectory(dir=path.parent, prefix=".pilot-deps-") as work:
            archive = Path(work) / name
            try:
                digest = self._download(f"{self.release_url}/{name}", archive)
            except (urllib.error.URLError, OSError) as error:
                print(f"  Could not download {name} ({error}).")
                return False
            if digest != metadata["delta" if delta else "sha256"]:
                raise BenchError(f"Prebuilt dependencies for {name} do not match their checksum.")
            return prebuilt_node.install(path, archive, metadata, delta=delta)

    @property
    def release_url(self) -> str | None:
        """The release download URL for the prebuilt assets, if any."""
        from pilot.integrations.git.base import GitProviderError
        from pilot.integrations.git.github import parse_github_owner_repo
        from pilot.internal.git import GitRepo

        branch = GitRepo(self.app.path).branch
        try:
            owner, repository = parse_github_owner_repo(self.app.config.repo)
        except GitProviderError:
            return None
        if not branch:
            return None
        tag = f"assets-{branch.replace('/', '-')}"
        return f"https://github.com/{owner}/{repository}/releases/download/{tag}"

    def _swap_in(self, archive: Path, extracted: Path, commit: str) -> None:
        """Replace each published path whole, so files a newer build dropped do not linger."""
        from pilot.internal.archive import TarArchive

        TarArchive(archive).extract_to_staging(extracted)
        manifest = self._read_manifest(extracted / "manifest.json")
        if manifest.get("app") != self.app.module_name or manifest.get("commit") != commit:
            raise BenchError(f"Prebuilt assets for {self.app.module_name} were built for another commit.")
        published = manifest.get("paths", [])
        if not isinstance(published, list) or not all(isinstance(relative, str) for relative in published):
            raise BenchError("The prebuilt asset manifest must list its published paths.")
        paths = [Path(relative) for relative in published]
        for path in paths:
            if not path.parts or path.is_absolute() or ".." in path.parts or "\0" in str(path):
                raise BenchError(f"Prebuilt assets name a path outside the app: {str(path)!r}")
            if not (extracted / path).exists():
                raise BenchError(f"Prebuilt assets list {str(path)!r} but do not contain it.")
        self.asset_maps = self._asset_maps(manifest)
        self._validate_asset_files(extracted, paths)
        self.node = manifest.get("node")
        self.ensure_dependencies()
        translations = extracted / "translations"
        if translations.is_dir():
            from pilot.core.app import translation_assets

            translation_assets.install(self.app.bench.path, translations, self.app.module_name)
        self.has_studio_apps = Path(self.app.module_name, "public", "app_builds") in paths
        has_own = (extracted / self.app.module_name / APP_PAGE_ISLAND_DIR).is_dir()
        # Other apps' pages still live in the shared build: keep it, so Frappe's page build moves them.
        is_leaving_shared_build = (
            has_own and (self.app.path / PAGE_ISLAND_DIR).is_dir() and self.has_other_page_islands
        )
        self.has_page_islands = (has_own and not is_leaving_shared_build) or self._carry_over_page_islands(
            extracted, paths
        )
        for path in paths:
            self._replace(extracted / path, self.app.path / path)

    @staticmethod
    def _read_manifest(path: Path) -> dict:
        try:
            manifest = json.loads(path.read_text(encoding="utf-8"))
        except (FileNotFoundError, ValueError) as error:
            raise BenchError("Cannot read the prebuilt asset manifest.") from error
        if not isinstance(manifest, dict):
            raise BenchError("The prebuilt asset manifest must be a JSON object.")
        return manifest

    def _validate_asset_files(self, extracted: Path, paths: list[Path]) -> None:
        """Check each URL against the files the archive is about to publish."""
        app = self.app.module_name
        prefix = f"/assets/{app}/"
        for entries in (self.asset_maps or {}).values():
            for url in entries.values():
                relative = Path(url.removeprefix(prefix))
                if not relative.parts or relative.is_absolute() or ".." in relative.parts or "\0" in url:
                    raise BenchError(f"Prebuilt asset manifest references an invalid URL: {url}")
                target = Path(app, "public", relative)
                if not (extracted / target).is_file() or not any(
                    target.is_relative_to(path) for path in paths
                ):
                    raise BenchError(f"Prebuilt asset manifest references a missing file: {url}")

    def _carry_over_page_islands(self, extracted: Path, paths: list[Path]) -> bool:
        """Frappe's shared page islands: whether the archive's serve the bench. When they do not,
        the bench's stay for its rebuild."""
        if self.app.module_name != "frappe" or PAGE_ISLAND_DIR.parent not in paths:
            return False
        if (extracted / PAGE_ISLAND_DIR).is_dir() and not self.has_other_page_islands:
            return True
        shutil.rmtree(extracted / PAGE_ISLAND_DIR, ignore_errors=True)
        current = self.app.path / PAGE_ISLAND_DIR
        if current.is_dir():
            shutil.copytree(current, extracted / PAGE_ISLAND_DIR, symlinks=True)
        if self.asset_maps:
            self.asset_maps = {
                name: {key: url for key, url in entries.items() if not url.startswith(PAGE_ISLAND_URL)}
                for name, entries in self.asset_maps.items()
            }
        return False

    @property
    def has_other_page_islands(self) -> bool:
        """Whether another app uses page islands."""
        return any(app.has_page_islands for app in self.app.bench.apps() if app.module_name != "frappe")

    def _asset_maps(self, manifest: dict) -> dict[str, dict[str, str]] | None:
        """The asset maps from the manifest, or None when it has none."""
        names = [name for name in ("assets.json", "assets-rtl.json") if name in manifest]
        if not names:
            return None
        prefix = f"/assets/{self.app.module_name}/"
        maps = {}
        for name in names:
            entries = manifest[name]
            if not isinstance(entries, dict) or not all(
                isinstance(key, str) and isinstance(url, str) and url.startswith(prefix)
                for key, url in entries.items()
            ):
                raise BenchError(f"Prebuilt assets for {self.app.module_name} have an invalid {name}.")
            maps[name] = entries
        return maps

    @staticmethod
    def _replace(source: Path, target: Path) -> None:
        """Replace the target with the source, keeping the old copy until it succeeds."""
        previous = target.with_name(f".{target.name}.previous")
        shutil.rmtree(previous, ignore_errors=True)
        target.parent.mkdir(parents=True, exist_ok=True)
        if target.exists():
            target.rename(previous)
        try:
            source.rename(target)
        except OSError:
            if previous.exists():
                previous.rename(target)
            raise
        if previous.is_dir():
            shutil.rmtree(previous)
        else:
            previous.unlink(missing_ok=True)

    @staticmethod
    def _download(url: str, destination: Path) -> str:
        """Download the URL to the file and return its SHA-256."""
        digest = hashlib.sha256()
        with urllib.request.urlopen(url, timeout=PrebuiltAssets.download_timeout_seconds) as response, destination.open("wb") as file:
            while chunk := response.read(1024 * 1024):
                digest.update(chunk)
                file.write(chunk)
        return digest.hexdigest()
