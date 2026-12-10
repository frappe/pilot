from __future__ import annotations

import os
from pathlib import Path

from flask import Flask


def get_application() -> Flask:
    """The Admin for the gunicorn unit that a Pilot before the daemon wrote. An update that stops before
    its patches leaves that unit in place, and it must still start the Admin and the task worker."""
    from admin.backend.app import create_app
    from admin.backend.central_bootstrap import install_central_bootstrap_watcher
    from pilot.managers.task import TaskWorkerControl

    bench_root = Path(os.environ["BENCH_ADMIN_ROOT"])
    application = create_app(bench_root)
    install_central_bootstrap_watcher(application, bench_root)
    TaskWorkerControl(bench_root).start_background_worker()
    return application


application = get_application()
