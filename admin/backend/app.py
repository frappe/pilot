from __future__ import annotations

import os
from pathlib import Path

from flask import Flask, make_response, render_template, send_from_directory
from werkzeug.exceptions import NotFound

from admin.backend.api.errors import install_api_error_handlers
from admin.backend.api.responses import error_response
from admin.backend.api.routes import API_V1_PREFIX
from admin.backend.middleware import allow_unauthenticated, install_auth_guard, is_site_mount

STATIC_DIR = Path(__file__).parent / "static"


def _immutable(response):
    """Mark a content-hashed asset as cacheable forever."""
    response.headers["Cache-Control"] = "public, max-age=31536000, immutable"
    return response


def _revalidate(response):
    """Cache a fixed-name asset but force revalidation, so a rebuild is picked up.

    `send_file`/`send_from_directory` already attach ETag and Last-Modified, so
    revalidation costs a 304 until the file changes. Never `_immutable` for a
    fixed filename: the browser would pin the old bytes for a year."""
    response.headers["Cache-Control"] = "no-cache"
    return response


def _serve_index(index: Path, assets: str):
    """A frontend's index.html with its relative asset links under the request's mount, so a site's
    nginx can serve it below `/_pilot`."""
    mount = "/_pilot" if is_site_mount() else ""
    return _revalidate(make_response(index.read_text().replace('="./', f'="{mount}{assets}')))


def create_app(bench_root: Path) -> Flask:
    """The Admin Flask app for the bench."""
    app = Flask(__name__, static_folder=str(STATIC_DIR), static_url_path="/static")
    app.config["BENCH_ROOT"] = bench_root
    app.config["TEMPLATES_AUTO_RELOAD"] = False
<<<<<<< HEAD
    app.config["TRUSTED_PROXY_PEERS"] = trusted_proxy_peers(bench_root)
    app.config["SESSION_COOKIE_SECURE"] = is_secure_cookie(bench_root)

    app.extensions["used_logins"] = UsedTokens()
=======
    app.config["MAX_CONTENT_LENGTH"] = None
    app.config["BODY_TIMEOUT"] = None
    app.config["RESPONSE_TIMEOUT"] = None
    app.config["SEND_FILE_MAX_AGE_DEFAULT"] = None
>>>>>>> db82297 (fix: Input and config consistency (#1144))

    from admin.backend.middleware import request_audit_context
    from pilot.core.bench.audit_log import set_audit_context_provider

    set_audit_context_provider(request_audit_context)

    install_edge_settings(app, bench_root)
    install_response_headers(app)
    install_auth_guard(app, bench_root)
    register_blueprints(app)
    register_editor_frontend(app)
    register_in_app_embed_frontend(app)
    register_frontend(app)
    install_api_error_handlers(app)

    return app


def register_blueprints(app: Flask) -> None:
    """Register the API blueprints."""
    from admin.backend.api.v1.apps import apps_bp, marketplace_bp
    from admin.backend.api.v1.auth import auth_bp
    from admin.backend.api.v1.benches import bench_readiness_bp, benches_bp
    from admin.backend.api.v1.console import console_bp
    from admin.backend.api.v1.core import core_bp
    from admin.backend.api.v1.databases import database_bp
    from admin.backend.api.v1.editor import editor_bp
    from admin.backend.api.v1.git import git_bp
    from admin.backend.api.v1.logs import logs_bp
    from admin.backend.api.v1.migrations import migrations_bp
    from admin.backend.api.v1.notifications import notifications_bp
    from admin.backend.api.v1.settings import audit_bp, network_bp, settings_bp
    from admin.backend.api.v1.setup import setup_bp
    from admin.backend.api.v1.sites import sites_bp
    from admin.backend.api.v1.ssh_keys import ssh_keys_bp
    from admin.backend.api.v1.stats import stats_bp
    from admin.backend.api.v1.tasks import task_worker_bp, tasks_bp
    from admin.backend.api.v1.updates import updates_bp
    from admin.backend.api.v1.vpn import vpn_bp

    app.register_blueprint(core_bp, url_prefix=API_V1_PREFIX)
    app.register_blueprint(setup_bp, url_prefix=f"{API_V1_PREFIX}/setup")
    app.register_blueprint(apps_bp, url_prefix=f"{API_V1_PREFIX}/apps")
    app.register_blueprint(marketplace_bp, url_prefix=f"{API_V1_PREFIX}/marketplace")
    app.register_blueprint(benches_bp, url_prefix=f"{API_V1_PREFIX}/benches")
    app.register_blueprint(bench_readiness_bp, url_prefix=API_V1_PREFIX)
    app.register_blueprint(sites_bp, url_prefix=f"{API_V1_PREFIX}/sites")
    app.register_blueprint(console_bp, url_prefix=f"{API_V1_PREFIX}/console")
    app.register_blueprint(logs_bp, url_prefix=f"{API_V1_PREFIX}/logs")
    app.register_blueprint(database_bp, url_prefix=f"{API_V1_PREFIX}/database")
    app.register_blueprint(tasks_bp, url_prefix=f"{API_V1_PREFIX}/tasks")
    app.register_blueprint(task_worker_bp, url_prefix=API_V1_PREFIX)
    app.register_blueprint(settings_bp, url_prefix=f"{API_V1_PREFIX}/settings")
    app.register_blueprint(auth_bp, url_prefix=f"{API_V1_PREFIX}/auth")
    app.register_blueprint(audit_bp, url_prefix=API_V1_PREFIX)
    app.register_blueprint(network_bp, url_prefix=API_V1_PREFIX)
    app.register_blueprint(updates_bp, url_prefix=API_V1_PREFIX)
    app.register_blueprint(migrations_bp, url_prefix=API_V1_PREFIX)
    app.register_blueprint(git_bp, url_prefix=f"{API_V1_PREFIX}/git")
    app.register_blueprint(editor_bp, url_prefix=f"{API_V1_PREFIX}/editor")
    app.register_blueprint(editor_bp, url_prefix=f"{API_V1_PREFIX}/sites/<name>/editor", name="site_editor")
    app.register_blueprint(ssh_keys_bp, url_prefix=f"{API_V1_PREFIX}/ssh-keys")
    app.register_blueprint(vpn_bp, url_prefix=f"{API_V1_PREFIX}/vpn")
    app.register_blueprint(stats_bp, url_prefix=API_V1_PREFIX)
    app.register_blueprint(notifications_bp, url_prefix=API_V1_PREFIX)


def register_editor_frontend(app: Flask) -> None:
    """Serve the isolated full-page code editor, scoped by /editor/<app_name> or /editor/site/<site_name>."""
    editor_dist = STATIC_DIR / "editor"

    @app.route("/editor/<name>")
    @app.route("/editor/site/<name>")
    @allow_unauthenticated
    def serve_editor(name):
        """Serve the code editor when it is on."""
        from admin.backend.api.v1.editor import is_code_editor_enabled

        if not is_code_editor_enabled(Path(app.config["BENCH_ROOT"])):
            return "Code editor is turned off. Turn it on in Settings.", 404
        index = editor_dist / "index.html"
        if not index.exists():
            return "Editor not built. Run: cd admin/frontend/editor && npm install && npm run build", 503
        return _serve_index(index, "/editor-assets/")

    @app.route("/editor-assets/<path:path>")
    @allow_unauthenticated
    def serve_editor_assets(path):
        """Serve a code editor asset."""
        try:
            return _immutable(send_from_directory(editor_dist, path))
        except NotFound:
            return error_response("not_found", "Asset not found.", 404)


def register_in_app_embed_frontend(app: Flask) -> None:
    """Serve the Cloud Settings UI: Desk's IIFE and the SDK's ES runtime under `esm/`.

    Development and legacy sites load these across origins, so they need CORS.
    Production nginx also serves them under the site's `/_pilot/` prefix. Register
    before the dashboard SPA catch-all, which would otherwise answer with index.html.
    """
    in_app_embed_dist = STATIC_DIR / "in-app-embed" / "cloud-settings"

    @app.route("/embed/cloud-settings/<path:path>")
    @allow_unauthenticated
    def serve_cloud_settings_in_app_embed(path):
        """Serve the Cloud Settings in-app embed."""
        if not in_app_embed_dist.exists():
            return (
                "Cloud Settings in-app embed not built. "
                "Run: cd admin/frontend/in-app-embed && npm install && npm run build",
                503,
            )
        try:
            response = send_from_directory(in_app_embed_dist, path)
        except NotFound:
            return error_response("not_found", "In-app embed asset not found.", 404)
        # A browser module import from another origin needs CORS; the files are public.
        response.headers["Access-Control-Allow-Origin"] = "*"
        # Chunk names carry a content hash. Entry files keep a fixed name, so a rebuild
        # must be revalidated, never pinned with `immutable`.
        return _immutable(response) if path.startswith("esm/chunks/") else _revalidate(response)


def register_frontend(app: Flask) -> None:
    """Serve the built single-page app for every path the API doesn't own."""

    @app.route("/", defaults={"path": ""})
    @app.route("/<path:path>")
    @allow_unauthenticated
    def serve_frontend(path):
        """Serve the dashboard frontend."""
        if path == "api" or path.startswith("api/"):
            return error_response("not_found", "API route not found.", 404)
        dashboard_dir = STATIC_DIR / "dashboard"
        if path:
            try:
                # send_from_directory, never `dir / path`: it is what keeps a traversing
                # path inside the build instead of reaching bench.toml.
                response = send_from_directory(dashboard_dir, path)
            except NotFound:
                # A rebuild deletes old hashed chunks; index.html in their place fails as a script.
                if path.startswith("assets/"):
                    return "Asset not found.", 404
            else:
                return _immutable(response) if path.startswith("assets/") else response
        try:
            return _serve_index(dashboard_dir / "index.html", "/")
        except FileNotFoundError:
            return render_template("startup.html")


def configure_idle_watchdog(
    app: Flask,
    bench_root: Path | None = None,
):
    """Stop the Admin after it is idle for the configured time."""
    raw = os.environ.get("BENCH_ADMIN_IDLE_TIMEOUT")
    if not raw:
        return None
    timeout = int(raw)
    if timeout <= 0:
        return None
    from admin.backend.watchdog import (
        AdminProcessOwner,
        install_idle_watchdog,
    )

    root = bench_root or app.config.get("BENCH_ROOT")
    if root is None:
        raise ValueError("Bench root is required for the Admin idle watchdog")
    return install_idle_watchdog(
        app,
        Path(root),
        timeout,
        AdminProcessOwner.parent(),
    )


def install_edge_settings(app: Quart, bench_root: Path) -> None:
    """Read how clients reach the Admin now, and again after a config change such as production setup."""
    from pilot.config import BenchConfig
    from pilot.config.common import CommonConfig

    paths = (BenchConfig.toml_path(bench_root), CommonConfig.path(bench_root.parent))

    def get_generation() -> list[int]:
        """The change times of the config files."""
        return [path.stat().st_mtime_ns if path.exists() else 0 for path in paths]

    def refresh() -> None:
        """Set the values again when a config file has changed."""
        generation = get_generation()
        if app.extensions.get("edge_generation") == generation:
            return
        app.config["TRUSTED_PROXY_PEERS"] = trusted_proxy_peers(bench_root)
        app.config["SESSION_COOKIE_SECURE"] = is_secure_cookie(bench_root)
        app.extensions["edge_generation"] = generation

    refresh()
    app.before_request(refresh)


def install_response_headers(app: Quart) -> None:
    """Keep other origins from framing the Admin. A site frames the code editor on its own origin."""

    @app.after_request
    def set_headers(response):
        """Add the headers to every response."""
        response.headers.setdefault("X-Frame-Options", "SAMEORIGIN")
        response.headers.setdefault("Content-Security-Policy", "frame-ancestors 'self'")
        response.headers.setdefault("X-Content-Type-Options", "nosniff")
        return response


def trusted_proxy_peers(bench_root: Path) -> tuple[str, ...]:
    """Immediate peers allowed to supply nginx's forwarded client headers."""
    from pilot.config import BenchConfig

    try:
        production_enabled = BenchConfig.read(bench_root).production.enabled
    except Exception:
        production_enabled = False
    if not production_enabled:
        return ()
    # Production nginx reaches the admin over loopback or a Unix socket. An
    # empty REMOTE_ADDR is how the latter is represented by the WSGI server.
    return ("127.0.0.1", "::1", "")


def is_secure_cookie(bench_root: Path) -> bool:
    """Whether the browser reaches Admin over explicitly configured HTTPS."""
    from pilot.config import BenchConfig

    try:
        config = BenchConfig.read(bench_root)
    except Exception:
        return False
    if not config.production.enabled:
        return False
    if route := getattr(config.admin, "route", None):
        return route.public_tls
    if config.admin.tls:
        return True

    from pilot.core.adapters.domain_provider import DomainRouteProvider

    try:
        return bool(DomainRouteProvider.proxy_servers())
    except Exception:
        return False
