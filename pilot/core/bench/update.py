from __future__ import annotations

from collections.abc import Callable
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from pilot.core.app import App, RevisionPin
    from pilot.core.bench import Bench


OnApp = Callable[[str, str], None]


def _no_app(name: str, status: str) -> None:
    """Ignore per-app progress."""


class BenchUpdater:
    def __init__(self, bench: "Bench") -> None:
        self.bench = bench

    def update_apps(
        self,
        apps_filter: set | None,
        on_progress: Callable[[str], None],
        pins: dict[str, RevisionPin] | None = None,
        on_app: OnApp = _no_app,
    ) -> None:
        """Update each app to its pin, or resolve marketplace/branch targets live when `pins` is None (direct CLI update)."""
        import sys

        from pilot.exceptions import CommandError, MigrateError

        live_lookup = pins is None
        pins = pins or {}

        updated = []
        for app in self.bench.apps():
            if apps_filter is not None and app.config.name not in apps_filter:
                continue
            if app.is_linked:
                on_progress(f"{app.config.name} is a linked checkout, skipping.")
                on_app(app.config.name, "skipped")
                continue
            pin = pins.get(app.config.name) or (marketplace_pin(app) if live_lookup else None)
            if pin is None and not self._follows_its_branch(app, live_lookup):
                on_progress(f"{app.config.name} is at the newest advertised release, skipping.")
                on_app(app.config.name, "skipped")
                continue
            on_progress(f"Updating {app.config.name}...")
            on_app(app.config.name, "running")
            try:
                app.update(pin=pin)
            except CommandError as error:
                print(f"  Error updating {app.config.name}: {error}", file=sys.stderr)
                on_app(app.config.name, "failed")
                raise MigrateError(f"Failed to update {app.config.name}") from error
            updated.append(app)

        # Every app is on its target revision now, so the checks see the tree
        # migrate will actually run against. Failing here means nothing has been
        # installed or built yet, and reverting is a checkout.
        for app in updated:
            on_progress(f"Validating {app.config.name}...")
            try:
                app.validate()
            except Exception:
                on_app(app.config.name, "failed")
                raise
            on_app(app.config.name, "success")

    @staticmethod
    def _follows_its_branch(app: "App", live_lookup: bool) -> bool:
        """Whether the app follows its branch head instead of a fixed revision."""
        return live_lookup and not app.is_marketplace

    def reinstall_apps(
        self, apps_filter: set | None, on_progress: Callable[[str], None], on_app: OnApp = _no_app
    ) -> None:
        """Reinstall the apps into the environment."""
        from pilot.exceptions import CommandError, MigrateError
        from pilot.managers.environment import PythonEnvManager

        python_env = PythonEnvManager(self.bench)
        for app in self.bench.apps():
            if apps_filter is not None and app.config.name not in apps_filter:
                continue
            on_progress(f"Reinstalling {app.config.name}...")
            on_app(app.config.name, "running")
            try:
                python_env.install_app(app)
            except CommandError as error:
                on_app(app.config.name, "failed")
                raise MigrateError(f"Failed to install app {app.config.name}: {error}") from error

    def rebuild_assets(
        self,
        apps_filter: set | None,
        on_progress: Callable[[str], None],
        on_app: OnApp = _no_app,
        is_going_back: bool = False,
    ) -> None:
        """Rebuild the assets of the apps. `is_going_back` when it undoes an earlier build."""
        from pilot.managers.environment import PythonEnvManager
        from pilot.managers.python_assets import PythonAssetBuilder

        builder = PythonAssetBuilder(PythonEnvManager(self.bench))
        builder.is_going_back = is_going_back
        apps = [app for app in self.bench.apps() if apps_filter is None or app.config.name in apps_filter]
        if not apps:
            return
        with builder.asset_build_batch(apps) as needs_build:
            for app in apps:
                if needs_build:
                    on_progress(f"Updating assets for {app.config.name}...")
                    try:
                        builder.build_app_assets(app)
                    except Exception:
                        on_app(app.config.name, "failed")
                        raise
                on_app(app.config.name, "success")


def marketplace_pin(app: "App") -> "RevisionPin | None":
    """The newer advertised release for a marketplace app, or None when there is none."""
    return app.update_target() if app.is_marketplace else None
