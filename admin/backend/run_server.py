from __future__ import annotations

import argparse
import logging
import os
import subprocess
import threading
from pathlib import Path


def main() -> None:
    """Run the Admin with the Werkzeug server."""
    parser = argparse.ArgumentParser(
        description="Run the admin app with its own Werkzeug server (dev reload or wizard "
        "bootstrap) instead of behind gunicorn."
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
    args = parser.parse_args()

    from admin.backend.app import create_app
    from pilot.config import BenchConfig

    bench_root = Path(args.bench_root)
    app = create_app(bench_root)
    app.config["WIZARD_SERVER"] = args.wizard

    from admin.backend.central_bootstrap import install_central_bootstrap_watcher

    install_central_bootstrap_watcher(app, bench_root)

    skip_watchdog = args.no_timeout or args.dev
    if not skip_watchdog:
        try:
            config = BenchConfig.read(bench_root)
            skip_watchdog = config.admin.enabled
        except Exception as exc:
            logging.debug("Could not read bench.toml to decide the watchdog: %s", exc)

    if not skip_watchdog:
        from admin.backend.watchdog import AdminProcessOwner, install_idle_watchdog

<<<<<<< HEAD
        install_idle_watchdog(
            app,
            bench_root,
            args.timeout,
            AdminProcessOwner.current(),
        )

    # Start vite only in the outer watcher process, not in the child that
    # werkzeug's reloader spawns (WERKZEUG_RUN_MAIN is set in that child).
    if args.dev and not os.environ.get("WERKZEUG_RUN_MAIN"):
        _start_vite_watch()
=======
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
>>>>>>> 647af9d (feat(auth): Renew site Pilot tokens and keep them out of backups (#1134))

    if not args.dev or os.environ.get("WERKZEUG_RUN_MAIN"):
        from pilot.managers.task import TaskWorkerControl

        TaskWorkerControl(bench_root).start_background_worker()

    # "::" makes Werkzeug bind a dual-stack socket, so the admin is reachable
    # over both IPv4 and IPv6 in dev (where there is no nginx in front).
    app.run(host="::", port=args.port, threaded=True, use_reloader=args.dev)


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
