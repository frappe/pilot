from __future__ import annotations

import contextlib
import errno
import json
import logging
import os
import re
import shutil
import sys
import tempfile
from collections.abc import Iterator
from pathlib import Path
from typing import TYPE_CHECKING

from pilot.core.app.node_packages import NodePackages, get_app_packages
from pilot.core.app.prebuilt_assets import build_output_paths
from pilot.exceptions import BenchError, CommandError
from pilot.internal.atomic_file import atomic_write_private_text, exchange_paths, exclusive_file_lock
from pilot.internal.command import run_command
from pilot.managers.systemd_user import can_cap_memory, memory_capped, systemctl_env

if TYPE_CHECKING:
    from pilot.core.app import App
    from pilot.core.bench import Bench
    from pilot.managers.environment import PythonEnvManager


PAGE_ISLAND_PATH = Path("dist/page-island")
ISLAND_PATHS = (PAGE_ISLAND_PATH, Path("dist/island"))
ASSET_MANIFEST_NAMES = ("assets.json", "assets-rtl.json")


def previous_bundles_root(bench: Bench) -> Path:
    return bench.sites_path.parent / ".previous-bundles"


@contextlib.contextmanager
def asset_build_lock(bench: Bench) -> Iterator[None]:
    # A per-app compiler can also mutate Frappe's assets through its build hook.
    root = previous_bundles_root(bench)
    root.mkdir(parents=True, exist_ok=True)
    with exclusive_file_lock(root / "build"):
        yield


def discard_previous_bundles(bench: Bench, name: str) -> None:
    """Discard a removed app's fallback files while holding the bench asset lock."""
    root = previous_bundles_root(bench)
    for base in (root, root / "building"):
        snapshot = base / "assets" / name
        if snapshot.exists():
            shutil.rmtree(snapshot)


def read_json_object(path: Path) -> dict:
    try:
        value = json.loads(path.read_text(encoding="utf-8"))
    except (FileNotFoundError, ValueError):
        return {}
    return value if isinstance(value, dict) else {}


class PythonAssetBuilder:
    spa_chunk_re = re.compile(r"[-.][a-zA-Z0-9_-]{8}\.(?:js|css)$")
    bundle_re = re.compile(r"^(.+)\.bundle\.[A-Z0-9]{8}\.(js|css)$")

    def __init__(self, manager: "PythonEnvManager") -> None:
        self.manager = manager
        self.bench = manager.bench

    def run_compiler(self, argv: list[str], **kwargs) -> None:
        """Run a compiler capped at a share of host memory, so a runaway build
        fails instead of exhausting the machine. Uncapped where the host cannot cap."""
        from pilot.core.build_memory import build_swap

        with build_swap():
            self._run_capped(argv, **kwargs)

    def _run_capped(self, argv: list[str], **kwargs) -> None:
        """Run a build command within the memory limit."""
        from pilot.core.build_memory import build_memory_limit_mb, build_swap_limit_mb, can_read_memory

        limit_mb = build_memory_limit_mb(self.bench.config.build.memory_limit_mb) if can_read_memory() else 0
        capped = bool(limit_mb) and can_cap_memory()
        command = argv[0]
        swap_mb = 0
        if capped:
            swap_mb = build_swap_limit_mb()
            argv = memory_capped(argv, limit_mb, swap_mb)
        else:
            logging.warning("Memory control unavailable here, so this build runs uncapped.")

        # The scope lets the build swap past its RAM cap, so the heap may grow there too: on a
        # small host a large frontend then finishes slowly instead of failing at the RAM cap.
        kwargs["env"] = self.get_build_env(kwargs.get("env") or {}, limit_mb + swap_mb)
        try:
            run_command(argv, **kwargs)
        except CommandError as error:
            # The kernel kills the scope, so the runner only sees a signal.
            if capped and error.returncode < 0:
                raise BenchError(
                    f"Build ran out of memory: it may use {limit_mb}MB of RAM and {swap_mb}MB of swap "
                    "on this machine. Add swap, free memory, or set memory_limit_mb under [build] "
                    "in bench.toml, then retry."
                ) from error
            raise CommandError(
                error.message.replace(repr("systemd-run"), repr(command), 1),
                returncode=error.returncode,
            ) from error

    @staticmethod
    def get_build_env(env: dict, limit_mb: int) -> dict:
        """The build environment with the Node.js memory limit."""
        env = {**systemctl_env(), **env}
        node_options = env.get("NODE_OPTIONS", "")
        # V8 stops near 2GB whatever the cap; leave a quarter of the cap for native memory.
        if limit_mb and "--max-old-space-size" not in node_options:
            env["NODE_OPTIONS"] = f"{node_options} --max-old-space-size={limit_mb * 3 // 4}".strip()
        return env

    def build_assets(self) -> None:
        """Build the assets of every app."""
        with asset_build_lock(self.bench):
            self.prepare_asset_fallback()
            self.build_all_locked(self.bench.apps())
            self.publish_asset_locations()

    def build_all_locked(self, apps: list["App"]) -> None:
        with contextlib.ExitStack() as stack:
            for app in apps:
                stack.enter_context(self.keeping_previous_bundles(app))
            self.repair_local_asset_maps()
            for app in apps:
                for packages in get_app_packages(app.path, self.frontend_dirs(app)):
                    packages.ensure_installed()
            self.run_compiler(
                [*self.bench.frappe_call, "frappe", "build", "--force"],
                cwd=self.bench.sites_path,
                env=self.manager._build_env(),
                stream_output=True,
            )

    @contextlib.contextmanager
    def asset_build_batch(self, apps: list["App"]) -> Iterator[bool]:
        """Keep the pre-update assets available for the entire set of builds."""
        with asset_build_lock(self.bench), contextlib.ExitStack() as stack:
            self.prepare_asset_fallback()
            if self.needs_full_manifest_rebuild(apps):
                # The full rebuild already produced assets for every app.
                self.build_all_locked(self.bench.apps())
                yield False
            else:
                frappe_in_batch = any(app.module_name == "frappe" for app in apps)
                if apps and not frappe_in_batch and self.page_island_script.is_file() is True:
                    stack.enter_context(
                        self.keeping_previous_bundles(
                            self.bench.app("frappe"), islands_only=True
                        )
                    )
                for app in apps:
                    stack.enter_context(self.keeping_previous_bundles(app))
                self.repair_local_asset_maps()
                yield True
            self.publish_asset_locations()

    def build_assets_for_app(self, app: "App", force: bool = False, skip_frontend: bool = False) -> None:
        """Build one app's assets, from cache, release or source."""
        with self.asset_build_batch([app]) as needs_build:
            if needs_build:
                self.build_app_assets(app, force=force, skip_frontend=skip_frontend)

    def build_app_assets(self, app: "App", force: bool = False, skip_frontend: bool = False) -> None:
        """Build an app within an active asset batch."""
        if app.module_name == "frappe" and not skip_frontend:
            NodePackages(app.path).ensure_installed()
        if self._has_usable_prebuilt(app, force) and self.install_prebuilt_assets(
            app, skip_frontend=skip_frontend
        ):
            return
        with app.record_lockfiles_on_failure():
            self.build_app_from_source(app)

    def needs_full_manifest_rebuild(self, apps: list["App"]) -> bool:
        selected_modules = {app.module_name for app in apps}
        assets = self.bench.sites_path / "assets"
        for name in ASSET_MANIFEST_NAMES:
            path = assets / name
            if name == "assets-rtl.json" and not path.exists():
                continue  # The RTL map is optional.
            try:
                entries = json.loads(path.read_text(encoding="utf-8"))
            except (FileNotFoundError, ValueError):
                entries = None
            if (
                not isinstance(entries, dict)
                or (name == "assets.json" and not entries)
                or any(not isinstance(url, str) for url in entries.values())
            ):
                return any(
                    app.module_name not in selected_modules
                    and (app.path / app.module_name / "public" / "dist").is_dir()
                    for app in self.bench.apps()
                )
        return False

    def prepare_asset_fallback(self) -> None:
        """Load nginx's fallback locations before making the first destructive build."""
        from pilot.managers.nginx import NginxManager

        if self.bench.config.production.enabled is True:
            NginxManager(self.bench).prepare_asset_fallback()

    def publish_asset_locations(self) -> None:
        """Give nginx a location for each new app or public link, which a sandboxed bench serves only by its location."""
        from pilot.managers.nginx import NginxManager

        if self.bench.config.production.enabled is not True:
            return
        try:
            NginxManager(self.bench).reload_for_asset_change()
        except CommandError as error:
            logging.warning(
                "Assets of bench '%s' are built, but nginx did not reload: %s", self.bench.config.name, error
            )

    def repair_local_asset_maps(self) -> None:
        """Ensure Frappe's compiler can read the manifests it merges into."""
        for name in ASSET_MANIFEST_NAMES:
            path = self.bench.sites_path / "assets" / name
            try:
                existing = json.loads(path.read_text(encoding="utf-8"))
            except FileNotFoundError:
                continue
            except ValueError:
                existing = None
            entries = (
                {key: url for key, url in existing.items() if isinstance(url, str)}
                if isinstance(existing, dict)
                else {}
            )
            if existing != entries:
                logging.warning("Rebuilding invalid entries in %s.", path)
                atomic_write_private_text(path, json.dumps(entries, indent="\t") + "\n")

    @property
    def page_island_script(self) -> Path:
        return self.bench.apps_path / "frappe" / "ui" / "vite" / "island" / "build-pages.js"

    @contextlib.contextmanager
    def keeping_previous_bundles(
        self, app: "App", *, islands_only: bool = False
    ) -> Iterator[None]:
        """Keep one outgoing generation available to nginx, including while live files are replaced."""
        if self.bench.config.production.enabled is not True:
            yield
            return

        name = app.module_name
        public = (app.path / name / "public").resolve()
        root = previous_bundles_root(self.bench)
        app_snapshot = root / "assets" / name
        scope = PAGE_ISLAND_PATH if islands_only else Path()
        snapshot = app_snapshot / scope
        building = root / "building" / "assets" / name / scope
        outgoing = self.get_outgoing_bundles(name, public, islands_only=islands_only)
        if not islands_only:
            for output in build_output_paths(app, include_html=False):
                directory = app.path.resolve() / output
                if not directory.is_relative_to(public) or directory.resolve() != directory:
                    continue
                outgoing.update(
                    path.relative_to(public)
                    for path in directory.rglob("*")
                    if self.spa_chunk_re.search(path.name) and path.is_file()
                )
        # A failed build can leave a live file truncated at the same hashed URL.
        # Keep the protected bytes until a successful retry publishes its output.
        outgoing.update(scope / path.relative_to(building) for path in building.rglob("*") if path.is_file())
        if not outgoing and not snapshot.exists():
            yield
            return
        snapshot.parent.mkdir(parents=True, exist_ok=True)
        with tempfile.TemporaryDirectory(dir=root) as temporary:
            staged = Path(temporary) / "snapshot"
            staged.mkdir()
            self.stage_bundles(outgoing, public, app_snapshot, building, staged, scope)

            # Both trees reference the same immutable inodes. The building tree gives
            # these URLs priority until live output is complete, including during retries.
            priority = Path(temporary) / "priority"
            shutil.copytree(staged, priority, copy_function=os.link)
            building.parent.mkdir(parents=True, exist_ok=True)
            self.publish_bundle_tree(staged, snapshot)
            self.publish_bundle_tree(priority, building)
            yield
            building.rename(Path(temporary) / "finished")

    @staticmethod
    def publish_bundle_tree(staged: Path, destination: Path) -> None:
        if not destination.exists():
            staged.rename(destination)
            return
        try:
            exchange_paths(staged, destination)
        except OSError as error:
            if error.errno not in (errno.ENOTSUP, errno.EINVAL, errno.ENOSYS):
                raise
            previous = staged.with_name(f"{staged.name}.old")
            destination.rename(previous)
            try:
                staged.rename(destination)
            except OSError:
                previous.rename(destination)
                raise

    @staticmethod
    def stage_bundles(
        outgoing: set[Path], public: Path, snapshot: Path, building: Path, staged: Path, scope: Path
    ) -> None:
        """Copy complete bundle bytes from live output or the saved generation."""
        for relative in outgoing:
            source = public / relative
            if source.resolve() != source:
                continue
            protected = building / relative.relative_to(scope)
            if protected.is_file():
                source = protected
            elif not source.is_file():
                source = snapshot / relative  # Recover a manifest entry after an interrupted build.
            if source.is_file():
                target = staged / relative.relative_to(scope)
                target.parent.mkdir(parents=True, exist_ok=True)
                shutil.copy2(source, target)

    def get_outgoing_bundles(self, name: str, public: Path, *, islands_only: bool) -> set[Path]:
        prefix = f"/assets/{name}/"
        files = set()
        for manifest_name in ASSET_MANIFEST_NAMES:
            entries = read_json_object(self.bench.sites_path / "assets" / manifest_name)
            for url in entries.values():
                if not isinstance(url, str) or not url.startswith(f"{prefix}dist/") or "\0" in url:
                    continue
                relative = Path(url.removeprefix(prefix))
                if ".." not in relative.parts and (
                    not islands_only or relative.is_relative_to(PAGE_ISLAND_PATH)
                ):
                    files.add(relative)
        if not islands_only and not read_json_object(self.bench.sites_path / "assets" / "assets.json"):
            files.update(
                path.relative_to(public)
                for path in (public / "dist").rglob("*.bundle.*")
                if self.bundle_re.fullmatch(path.name) and path.is_file()
            )
        # Island entry points import chunks and media absent from the manifest.
        for directory in (PAGE_ISLAND_PATH,) if islands_only else ISLAND_PATHS:
            files.update(
                path.relative_to(public) for path in (public / directory).rglob("*") if path.is_file()
            )
        return files

    @staticmethod
    def _has_usable_prebuilt(app: "App", force: bool) -> bool:
        """Whether a published archive could replace a source build."""
        return not force and not app.is_linked and not app.has_source_changes

    def install_prebuilt_assets(self, app: "App", skip_frontend: bool = False) -> bool:
        """Install the app's published assets and build what the archive lacks. False when none are published."""
        from pilot.core.app.prebuilt_assets import PrebuiltAssets

        prebuilt = PrebuiltAssets(app)
        if not prebuilt.install():
            return False
        name = app.module_name
        app_public_dir = app.path / name / "public"
        self.setup_prebuilt_assets(
            name, app_public_dir, app_public_dir / "dist", prebuilt.asset_maps, prebuilt.has_page_islands
        )
        if not skip_frontend:
            if app.has_page_islands and not prebuilt.has_page_islands:
                self.build_page_islands(app)
            if app.has_studio_apps and not prebuilt.has_studio_apps:
                self.build_studio_apps(app)
        else:
            if app.has_page_islands and not prebuilt.has_page_islands:
                print(f"  Skipping page-island build for {app.config.name} (frontend skipped).")
            if app.has_studio_apps and not prebuilt.has_studio_apps:
                print(f"  Skipping Studio app build for {app.config.name} (frontend skipped).")
        return True

    def build_app_from_source(self, app: "App") -> None:
        """Build the app's assets from source."""
        # Frappe's build runs the app's build script, which can build `frontend`/`roster`, so
        # their node_modules must be installed before it.
        for packages in get_app_packages(app.path, self.frontend_dirs(app)):
            packages.ensure_installed()
        # Frappe's `after_app_build` hook builds the app's Studio apps with this editor.
        if app.has_studio_apps:
            self.studio_editor.ensure_installed()

        print(f"  Building assets for {app.config.name}...")
        sys.stdout.flush()
        self.run_compiler(
            [*self.bench.frappe_call, "frappe", "build", "--force", "--app", app.config.name],
            cwd=self.bench.sites_path,
            env=self.manager._build_env(),
            stream_output=True,
        )

        # Frappe's build already ran the app's own build script, which builds its frontends.
        if NodePackages(app.path).has_script("build"):
            return
        for frontend_dir in self.frontend_dirs(app):
            print(f"  Building {frontend_dir.name} for {app.config.name}...")
            sys.stdout.flush()
            self.run_compiler(
                NodePackages(frontend_dir, app.path).get_script_command("build"),
                cwd=frontend_dir,
                env=self.manager._build_env(),
                stream_output=True,
            )

    @staticmethod
    def frontend_dirs(app: "App") -> list[Path]:
        """`frontend`, `roster` and each build dir that `[tool.bench.assets]` declares, such as
        Helpdesk's `desk`, that has a package.json."""
        from pilot.core.app.prebuilt_assets import asset_build_dirs

        names = dict.fromkeys(["frontend", "roster", *asset_build_dirs(app)])
        return [app.path / name for name in names if NodePackages(app.path / name).has_package_json]

    def setup_prebuilt_assets(
        self,
        app_name: str,
        app_public_dir: Path,
        dist_dir: Path,
        asset_maps: dict[str, dict[str, str]] | None = None,
        has_page_islands: bool = False,
    ) -> None:
        """Link the prebuilt assets of an app."""
        assets_dir = self.bench.sites_path / "assets"
        assets_dir.mkdir(exist_ok=True)

        app_link = assets_dir / app_name
        if app_link.is_symlink():
            app_link.unlink()
        elif app_link.is_dir():
            shutil.rmtree(str(app_link))
        app_link.symlink_to(app_public_dir.resolve())

        # As `bench build` links it: <app>/node_modules is served at /assets/<app>/node_modules.
        node_modules = app_public_dir.parent.parent / "node_modules"
        node_modules_link = app_public_dir / "node_modules"
        if node_modules.is_dir() and not node_modules_link.exists() and not node_modules_link.is_symlink():
            node_modules_link.symlink_to(node_modules.resolve())

        if asset_maps is None:
            self.write_assets_json(app_name, dist_dir, assets_dir)
        else:
            from pilot.core.app.prebuilt_assets import PAGE_ISLAND_URL

            # Islands from the archive replace the bench's; otherwise the bench's stay for its rebuild.
            keeping = "" if has_page_islands else PAGE_ISLAND_URL
            for name, entries in asset_maps.items():
                self.merge_json(assets_dir / name, entries, replacing=f"/assets/{app_name}/", keeping=keeping)
        print(f"  Linked {app_link} -> {app_public_dir.resolve()}")

    def build_page_islands(self, app: "App") -> None:
        """Build the app's page islands, as Frappe's app build does. Frappe without page islands has no script."""
        frappe_path = self.bench.apps_path / "frappe"
        script = self.page_island_script
        if not script.exists():
            return
        NodePackages(script.parent / "toolchain").ensure_installed()
        print("  Building Frappe UI page islands...")
        sys.stdout.flush()
        # Frappe's script runs yarn, which a task's PATH lacks when yarn lives in ~/.local/bin.
        self.run_compiler(
            ["node", str(script), "--production", "--apps", app.module_name],
            cwd=frappe_path,
            env=self.manager._build_env(),
            stream_output=True,
        )

    def build_studio_apps(self, app: "App") -> None:
        """Build the app's exported Studio apps into `public/app_builds`, as Frappe's
        `after_app_build` hook does. Frappe without a Studio editor (version-16) cannot."""
        if not self.studio_editor.has_package_json:
            return
        self.studio_editor.ensure_installed()
        print(f"  Building Studio apps for {app.config.name}...")
        sys.stdout.flush()
        build = f"from frappe.studio.build import build_standard_apps; build_standard_apps([{app.config.name!r}])"
        self.run_compiler(
            [*self.bench.python_argv, "-c", build],
            cwd=self.bench.sites_path,
            env=self.manager._build_env(),
            stream_output=True,
        )

    @property
    def studio_editor(self) -> NodePackages:
        """The Studio editor packages."""
        return NodePackages(self.bench.apps_path / "frappe" / "studio" / "frontend")

    def write_assets_json(self, app_name: str, dist_dir: Path, assets_dir: Path) -> None:
        """Write the assets.json for an app."""
        assets = {
            **self._bundle_manifest(app_name, dist_dir, "js", "js"),
            **self._bundle_manifest(app_name, dist_dir, "css", "css"),
        }
        rtl_assets = self._bundle_manifest(
            app_name,
            dist_dir,
            "css-rtl",
            "css",
            key_prefix="rtl_",
        )

        self.merge_json(assets_dir / "assets.json", assets)
        if rtl_assets:
            self.merge_json(assets_dir / "assets-rtl.json", rtl_assets)

    def apps_with_removed_assets(self) -> list[str]:
        """The apps whose manifest entries point at files that no longer exist.

        A build rewrites hashed outputs and then updates the manifest. One that dies
        in between leaves the old names in place while esbuild's cleanup has already
        deleted their files, so pages link to assets that 404.
        """
        assets_dir = self.bench.sites_path / "assets"
        known_apps = {app.config.name for app in self.bench.apps()}
        missing: set[str] = set()

        for manifest in ("assets.json", "assets-rtl.json"):
            entries = self._read_manifest(assets_dir / manifest)
            for url in entries.values():
                app = self._app_with_missing_file(url, known_apps)
                if app:
                    missing.add(app)

        return sorted(missing)

    @staticmethod
    def _read_manifest(path: Path) -> dict:
        """The manifest entries, or none when it is absent or unreadable."""
        try:
            entries = json.loads(path.read_text())
        except (OSError, ValueError):
            return {}
        return entries if isinstance(entries, dict) else {}

    def _app_with_missing_file(self, url: object, known_apps: set[str]) -> str:
        """The app a manifest URL belongs to when its file is gone, else an empty string."""
        if not isinstance(url, str):
            return ""
        parts = url.split("/")
        if len(parts) < 4 or parts[0] or parts[1] != "assets":
            return ""
        if parts[2] not in known_apps:
            return ""
        if (self.bench.sites_path / url.lstrip("/")).exists():
            return ""
        return parts[2]

    @staticmethod
    def _bundle_manifest(
        app_name: str,
        dist_dir: Path,
        directory: str,
        extension: str,
        *,
        key_prefix: str = "",
    ) -> dict[str, str]:
        """The bundle names mapped to their built files."""
        bundle_dir = dist_dir / directory
        if not bundle_dir.is_dir():
            return {}

        entries = {}
        for path in sorted(bundle_dir.iterdir()):
            match = PythonAssetBuilder.bundle_re.match(path.name)
            if match and match.group(2) == extension:
                key = f"{key_prefix}{match.group(1)}.bundle.{extension}"
                entries[key] = f"/assets/{app_name}/dist/{directory}/{path.name}"
        return entries

    @staticmethod
    def merge_json(path: Path, new_entries: dict, replacing: str = "", keeping: str = "") -> None:
        """Merge under the lock: several apps' builds write this file at once. Entries under
        `replacing` are dropped first, except those under `keeping`."""
        from pilot.internal.atomic_file import replace_private_text_locked

        with exclusive_file_lock(path):
            existing = read_json_object(path)
            if replacing:
                existing = {
                    key: url
                    for key, url in existing.items()
                    if not str(url).startswith(replacing) or (keeping and str(url).startswith(keeping))
                }
            existing.update(new_entries)
            replace_private_text_locked(path, json.dumps(existing, indent="\t", sort_keys=True) + "\n")
