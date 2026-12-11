from __future__ import annotations

import os
import subprocess
from pathlib import Path

PATCH_NAME = Path(__file__).stem
# What the daemon imports to stay up.
DAEMON_IMPORTS = "import a2wsgi, uvicorn, pilot.core.server.daemon"


def run(benches_root: Path) -> None:
    """Move each bench's Admin from gunicorn to its Pilot daemon, and remove the host's pilot-monitor service.

    A bench's daemon runs the host monitor, so the monitor unit goes once a bench moves, and on a host without
    benches. When no bench moves, the monitor unit stays. Every bench is tried; one that fails stays unapplied,
    and the patch then fails naming it. An update task that runs this as a child of an old Admin outlives the
    Admin restart, as the Admin unit has KillMode=process."""
    from pilot.core.server import Server
    from pilot.exceptions import BenchError
    from pilot.internal.patch_state import is_applied, mark_applied
    from pilot.managers.systemd_user import remove_user_units

    bench_dirs = [
        bench_dir
        for bench_dir in sorted(benches_root.glob("*"))
        if (bench_dir / "bench.toml").is_file() and not is_applied(bench_dir, PATCH_NAME)
    ]
    if bench_dirs:
        # Before anything changes, so a failure leaves the old Admins serving.
        prepare_admin_environment()
    failures = []
    for bench_dir in bench_dirs:
        try:
            if move_admin(bench_dir):
                print(f"Bench '{bench_dir.name}' now runs its Admin on the Pilot daemon.")
        except Exception as error:
            # One bench that cannot move must not keep the others on gunicorn.
            failures.append(f"{bench_dir.name}: {error}")
            continue
        mark_applied(bench_dir, PATCH_NAME)
    if len(failures) < len(bench_dirs) or not bench_dirs:
        remove_user_units([Server().root / "system" / "monitor" / "pilot-monitor.service"])
    if failures:
        raise BenchError("Could not move the Admin to the Pilot daemon for:\n" + "\n".join(failures))


def prepare_admin_environment() -> None:
    """Install the Admin dependencies, and fail unless the Admin Python imports what the daemon needs.
    A `Type=simple` unit that dies on an import still reads as active right after its start."""
    from pilot.core.server import Server
    from pilot.exceptions import BenchError
    from pilot.managers.environment import AdminEnvManager

    root = Server().root
    environment = AdminEnvManager(root)
    environment.ensure()
    result = subprocess.run(
        [str(environment.python), "-c", DAEMON_IMPORTS],
        cwd=root,
        env={**os.environ, "PYTHONPATH": str(root)},
        capture_output=True,
        text=True,
        check=False,
    )
    if result.returncode != 0:
        raise BenchError(f"The admin environment cannot run the Pilot daemon:\n{result.stderr.strip()}")


def move_admin(bench_dir: Path) -> bool:
    """Rewrite a managed bench's Admin to run the daemon. False for a bench without a managed Admin."""
    from pilot.config import BenchConfig

    config = BenchConfig.read(bench_dir, validate=False)
    if config.production.process_manager == "systemd":
        is_moved = move_systemd_admin(bench_dir)
    elif config.production.process_manager == "supervisor":
        is_moved = update_supervisor_admin(bench_dir)
    else:
        is_moved = False
    if is_moved:
        (bench_dir / "config" / "admin-gunicorn.conf.py").unlink(missing_ok=True)
    return is_moved


def move_systemd_admin(bench_dir: Path) -> bool:
    """Rewrite a bench's Admin service, restart it onto the daemon, and fail unless it runs. An Admin that
    `pilot stop` stopped stays stopped, and runs the daemon when it starts."""
    from pilot.core.bench import Bench
    from pilot.exceptions import BenchError
    from pilot.managers.processes.systemd import SystemdProcessManager

    manager = SystemdProcessManager(Bench(bench_dir))
    if not manager.is_configured():
        return False
    is_admin_running = manager.is_admin_running()
    manager.write_config()
    if not is_admin_running:
        manager.link_units()
        subprocess.run(manager._systemctl("daemon-reload"), env=manager._systemctl_env(), check=True)
        return True
    # install_config restarts the Admin only for a changed unit, and an unchanged one may still run gunicorn.
    is_restart_due = not (manager.admin_service_changed or manager.admin_socket_changed)
    manager.install_config()
    if is_restart_due:
        manager.restart_admin()

    service = manager._unit_name("admin")
    state = subprocess.run(
        manager._systemctl("is-active", service),
        env=manager._systemctl_env(),
        capture_output=True,
        check=False,
    )
    if state.returncode != 0:
        raise BenchError(
            f"{service} did not start on the Pilot daemon. See {bench_dir / 'logs' / 'admin.log.error.log'}."
        )
    return True


def update_supervisor_admin(bench_dir: Path) -> bool:
    """Write a supervisor bench's config again, so supervisord starts the `admin` program with the daemon.
    A bench still in its setup wizard has that config too, as its Admin runs under supervisord."""
    from pilot.core.bench import Bench
    from pilot.managers.processes.supervisor import SupervisorProcessManager

    manager = SupervisorProcessManager(Bench(bench_dir))
    if not manager.is_configured():
        return False
    manager.write_config()
    manager.reload_manager_config()
    return True


if __name__ == "__main__":
    import sys

    sys.path.insert(0, str(Path(__file__).parent.parent.parent))
    from pilot.core.server import Server

    run(Server().benches_dir)
