from __future__ import annotations

import argparse
import contextlib
import logging
import socket
import subprocess
import threading
from pathlib import Path
from typing import TYPE_CHECKING

import uvicorn
from uvicorn.supervisors import ChangeReload

if TYPE_CHECKING:
    from quart import Quart

ROOT = Path(__file__).resolve().parents[2]
APPLICATION_FACTORY = "admin.backend.run_server:create_application"
RELOAD_DIRECTORIES = [str(ROOT / "admin" / "backend"), str(ROOT / "pilot")]
# A stop cancels the requests still open after this, so a reload or the wizard's exit never waits on a browser.
GRACEFUL_SHUTDOWN_SECONDS = 5


def get_arguments() -> argparse.Namespace:
    """The command line. A reload child inherits it from its parent."""
    parser = argparse.ArgumentParser(
        description="Run the admin app with its own uvicorn server (dev reload or wizard "
        "bootstrap) instead of under the Pilot daemon."
    )
    parser.add_argument("--bench-root", required=True)
    parser.add_argument("--port", type=int, default=8002)
    parser.add_argument("--timeout", type=int, default=900, help="Inactivity timeout in seconds")
    parser.add_argument(
        "--no-timeout",
        action="store_true",
        help="Disable inactivity watchdog (used when managed by procfile)",
    )
    parser.add_argument(
        "--dev", action="store_true", help="Enable auto-reload on code changes (development only)"
    )
    parser.add_argument("--wizard", action="store_true", help="Running as the standalone setup-wizard server")
    return parser.parse_args()


def get_server_config(port: int, reload_directories: list[str] | None = None) -> uvicorn.Config:
    """The uvicorn settings, reloading on a change in the directories when given. The Admin trusts its
    own proxy list, and a query string can hold a one-time sign-in token, so uvicorn neither reads
    forwarded headers nor logs requests."""
    return uvicorn.Config(
        APPLICATION_FACTORY,
        factory=True,
        host="::",
        port=port,
        reload=reload_directories is not None,
        reload_dirs=reload_directories,
        proxy_headers=False,
        access_log=False,
        timeout_graceful_shutdown=GRACEFUL_SHUTDOWN_SECONDS,
    )


def create_application() -> Quart:
    """The Admin for the command line, built in the process that serves it."""
    from admin.backend.app import create_app
    from admin.backend.central_bootstrap import install_central_bootstrap_watcher
    from admin.backend.watchdog import AdminProcessOwner, install_idle_watchdog

    arguments = get_arguments()
    bench_root = Path(arguments.bench_root)
    app = create_app(bench_root)
    app.config["WIZARD_SERVER"] = arguments.wizard
    install_central_bootstrap_watcher(app, bench_root)
    if is_idle_watchdog_enabled(arguments):
        install_idle_watchdog(app, bench_root, arguments.timeout, AdminProcessOwner.current())
    return app


def is_idle_watchdog_enabled(arguments: argparse.Namespace) -> bool:
    """Whether the Admin stops itself when idle: never in dev, under a procfile, or as the bench's Admin."""
    if arguments.no_timeout or arguments.dev:
        return False

    from pilot.config import BenchConfig

    try:
        return not BenchConfig.read(Path(arguments.bench_root)).admin.enabled
    except Exception as exc:
        logging.debug("Could not read bench.toml to decide the watchdog: %s", exc)
        return True


class AdminServer(uvicorn.Server):
    async def shutdown(self, sockets: list[socket.socket] | None = None) -> None:
        """End the live event streams, then stop as uvicorn does."""
        from admin.backend.draining import start_draining

        start_draining()
        await super().shutdown(sockets=sockets)


def serve(sockets: list[socket.socket] | None) -> None:
    """Serve the Admin until it stops. The task worker takes the stop signals before uvicorn does, so
    uvicorn passes a signal on to it, and the worker drains once the requests are done."""
    from pilot.core.bench.pilot_tokens import PilotTokenRenewal
    from pilot.managers.task import TaskWorkerControl

    arguments = get_arguments()
    TaskWorkerControl(Path(arguments.bench_root)).start_background_worker()
    PilotTokenRenewal(Path(arguments.bench_root)).start(threading.Event())
    # uvicorn raises Ctrl+C again once it has stopped, as its own command line expects.
    with contextlib.suppress(KeyboardInterrupt):
        AdminServer(get_server_config(arguments.port)).run(sockets=sockets)


def main() -> None:
    """Serve the Admin. In dev, a child process serves it and is replaced on a code change."""
    arguments = get_arguments()
    config = get_server_config(arguments.port, RELOAD_DIRECTORIES if arguments.dev else None)
    # asyncio binds "::" to IPv6 only. In dev no nginx is in front, so the Admin must answer IPv4 too.
    listener = socket.create_server((config.host, config.port), family=socket.AF_INET6, dualstack_ipv6=True)
    if not config.reload:
        serve([listener])
        return
    _start_vite_watch()
    ChangeReload(config, target=serve, sockets=[listener]).run()


def _start_vite_watch() -> None:
    """Run the Vite build watcher in the background."""
    frontend_dir = Path(__file__).parent.parent / "frontend"
    if not frontend_dir.exists():
        return

    def _run() -> None:
        """Run the Vite build watcher."""
        subprocess.run(
            ["node_modules/.bin/vite", "build", "--watch", "--mode", "development"],
            cwd=str(frontend_dir),
        )

    threading.Thread(target=_run, daemon=True).start()


if __name__ == "__main__":
    main()
