from __future__ import annotations

import inspect
from pathlib import Path

from pilot.config import BenchConfig

# Async views run on the event loop, where one blocking call stalls every request. These only await
# Quart's own file and template helpers; every other view is sync and runs on a thread.
ASYNC_VIEWS = {
    "serve_editor",
    "serve_editor_assets",
    "serve_cloud_settings_in_app_embed",
    "serve_frontend",
    "sites.download_backup_file",
    "static",
}


def test_only_listed_views_are_async(tmp_path: Path) -> None:
    from admin.backend.app import create_app

    (tmp_path / "bench.toml").write_text(BenchConfig.from_flat("main", {"admin_enabled": True}).dumps())
    app = create_app(tmp_path)

    async_views = {
        endpoint for endpoint, view in app.view_functions.items() if inspect.iscoroutinefunction(view)
    }
    assert async_views == ASYNC_VIEWS
