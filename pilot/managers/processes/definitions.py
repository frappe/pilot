from __future__ import annotations

import re
import shlex
from dataclasses import dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING

from pilot.core.app.node_packages import NodePackages
from pilot.exceptions import BenchError
from pilot.managers.environment import AdminEnvManager

if TYPE_CHECKING:
    from pilot.core.app import App
    from pilot.core.bench import Bench


@dataclass(frozen=True)
class ProcessState:
    state: str  # the manager's own word, such as RUNNING or active (running)
    pid: int | None = None


@dataclass
class ProcessDefinition:
    name: str
    argv: list[str]  # executable + args - no shell, no `cd`, no inline env prefix
    log_file: Path
    env: dict = field(default_factory=dict)
    working_dir: Path | None = None  # was `cd {dir} &&`
    stop_timeout: int | None = None  # graceful-stop seconds (redis=300)
    critical: bool = True  # dev runner stops the whole bench when this process exits
    app: str | None = None  # the app that declares it; None for the bench's own processes
    socket_file: Path | None = None  # removed before each start; a stale one blocks listen()
    listen_address: str | None = None  # systemd holds it, so a restart queues requests instead of refusing them
    starts_on_connect: bool = False  # only its socket starts with the bench; the first connection starts it
    restart_on_failure: bool = True
    stop_main_process_only: bool = False  # it stops its own children; a signal to them too kills their jobs
    pre_run: list[str] = field(default_factory=list)
    post_run: list[str] = field(default_factory=list)
    read_paths: list[str] = field(default_factory=list)  # sandbox: extra paths this unit may read
    write_paths: list[str] = field(default_factory=list)  # sandbox: extra paths this unit may write

    @property
    def argv_with_hooks(self) -> list[str]:
        """argv that runs pre_run and post_run around the process, for managers without native hooks."""
        if not self.pre_run and not self.post_run:
            return self.argv

        if not self.post_run:
            return ["sh", "-c", f"{shlex.join(self.pre_run)} || exit; exec {shlex.join(self.argv)}"]

        # One line: supervisord's command= cannot hold a newline.
        # A TERM during pre_run skips the process; one during it ends the first wait early,
        # so wait again before post_run.
        pre_run = f"{shlex.join(self.pre_run)} || status=$?; " if self.pre_run else ""
        run = (
            f"{shlex.join(self.argv)} & child=$!; "
            'wait "$child"; status=$?; '
            'kill -0 "$child" 2>/dev/null && { wait "$child"; status=$?; }'
        )
        script = (
            "status=0; stopped=0; child=; "
            "trap 'stopped=1; [ -n \"$child\" ] && kill -TERM \"$child\" 2>/dev/null' TERM; "
            f'{pre_run}if [ "$status" -eq 0 ] && [ "$stopped" -eq 0 ]; then {run}; fi; '
            f'{shlex.join(self.post_run)}; exit "$status"'
        )
        return ["sh", "-c", script]


def queue_slug(queues: str) -> str:
    """Commas in queue names break supervisor's programs= list; slug them."""
    return re.sub(r"[^A-Za-z0-9]+", "_", queues).strip("_") or "default"


def check_unique_names(definitions: list[ProcessDefinition]) -> None:
    """Supervisor writes `_` as `-`, so two names that differ only there would share a program."""
    seen: dict[str, ProcessDefinition] = {}
    for definition in definitions:
        other = seen.setdefault(definition.name.replace("_", "-"), definition)
        if other is not definition:
            owner = f"app '{definition.app}'" if definition.app else "the bench"
            raise BenchError(f"Process '{definition.name}' of {owner} has the same name as '{other.name}'.")


class ProcessDefinitionBuilder:
    def __init__(self, bench: "Bench", python: Path, watch_admin_js: bool) -> None:
        self.bench = bench
        self.python = python
        self.watch_admin_js = watch_admin_js

    def prod_process_definitions(self) -> list[ProcessDefinition]:
        """The production processes: workload, Redis and Admin."""
        defs = [
            *self.workload_definitions(),
            self.redis_definition("redis_cache", "redis_cache.conf"),
            self.redis_definition("redis_queue", "redis_queue.conf"),
        ]
        defs.extend(self.bench.processes.get_app_definitions())
        check_unique_names(defs)
        return defs

    def workload_definitions(self) -> list[ProcessDefinition]:
        """The web, realtime and worker processes."""
        if self.bench.is_lite_mode:
            # web, realtime and jobs all live in the one lite process.
            return [self.web_definition(), self.admin_definition()]
        if self.bench.config.production.process_manager == "systemd":
            return [
                self.web_definition(),
                self.socketio_definition(),
                self.admin_definition(),
                *self.worker_pool_definitions(),
            ]
        worker_defs = [
            pd
            for group in self.bench.config.workers.groups
            for pd in self.worker_definitions(",".join(group.queues), group.count)
        ]
        return [
            self.web_definition(),
            self.socketio_definition(),
            self.admin_definition(),
            *worker_defs,
            self.schedule_definition(),
        ]

    def process_definitions(self) -> list[ProcessDefinition]:
        """The dev runner's processes. With the Admin disabled, neither the Admin nor its
        UI dev server runs. Each linked app with a `dev` script runs that script."""
        has_admin = self.bench.config.admin.enabled
        defs = [self.to_dev(pd) for pd in self.prod_process_definitions() if has_admin or pd.name != "admin"]
        if self.bench.config.watch_apps_js:
            defs.append(self.watch_definition())
        if has_admin and self.watch_admin_js:
            defs.append(self.admin_frontend_dev_definition())
        defs.extend(self.linked_app_dev_definitions())
        return defs

    def linked_app_dev_definitions(self) -> list[ProcessDefinition]:
        """The dev processes of linked apps with a dev script."""
        return [
            self.app_dev_definition(app)
            for app in self.bench.apps()
            if app.is_linked and NodePackages(app.path).has_script("dev")
        ]

    def app_dev_definition(self, app: "App") -> ProcessDefinition:
        """The dev process of a linked app."""
        # frappe-ui's Vite plugins read these, since a linked app has no bench folder above it.
        name = f"{app.config.name}-dev"
        return ProcessDefinition(
            name=name,
            argv=NodePackages(app.path).get_script_command("dev"),
            log_file=self.bench.logs_path / f"{name}.log",
            env={
                "FRAPPE_BENCH_PATH": str(self.bench.path),
                "FRAPPE_WEB_SERVER_PORT": str(self.bench.config.http_port),
            },
            working_dir=app.path,
            critical=False,
        )

    def to_dev(self, pd: ProcessDefinition) -> ProcessDefinition:
        """The development form of a process."""
        if pd.name == "admin":
            return (
                self.watch_admin_definition()
                if self.watch_admin_js
                else self.build_admin_definition("--no-timeout")
            )
        if pd.name == "web":
            return self.web_definition(dev=True)
        if pd.name == "socketio":
            return self.socketio_definition(dev=True)
        return pd

    @staticmethod
    def python_env() -> dict:
        """Shared env for Python processes. PYTHONUNBUFFERED keeps stdout unbuffered:
        every runner captures it into a pipe or log file, where Python would otherwise
        block-buffer app-code print() until ~8KB accumulates."""
        return {"PYTHONUNBUFFERED": "1"}

    def web_env(self) -> dict:
        """The web process env, adding a configured glibc arena cap."""
        arena = self.bench.config.gunicorn.malloc_arena_max
        return {**self.python_env(), **({"MALLOC_ARENA_MAX": str(arena)} if arena is not None else {})}

    def web_definition(self, dev: bool = False) -> ProcessDefinition:
        """The web process."""
        sites = self.bench.sites_path
        if self.bench.is_lite_mode:
            return self.lite_definition(dev=dev)
        if dev:
            port = self.bench.config.http_port
            argv = [
                str(self.python),
                "-m",
                "frappe.utils.bench_helper",
                "frappe",
                "serve",
                "--port",
                str(port),
            ]
            if not self.bench.config.reload_python:
                argv.append("--noreload")
            return ProcessDefinition(
                name="web",
                argv=argv,
                log_file=self.bench.logs_path / "web.log",
                env={**self.web_env(), "DEV_SERVER": "1"},
                working_dir=sites,
            )
        gunicorn = self.bench.env_path / "bin" / "gunicorn"
        return ProcessDefinition(
            name="web",
            argv=[str(gunicorn), "-c", "../config/gunicorn.conf.py", "frappe.app:application"],
            log_file=self.bench.logs_path / "web.log",
            env=self.web_env(),
            working_dir=sites,
            # gunicorn takes systemd's socket when given one, and binds this address itself otherwise.
            listen_address=f"127.0.0.1:{self.bench.config.http_port}",
        )

    def lite_definition(self, dev: bool = False) -> ProcessDefinition:
        """Web, realtime and background jobs in one self-recycling process."""
        lite_mode = self.bench.config.lite_mode
        argv = [
            str(self.python),
            "-m",
            "frappe.runner",
            "--host=127.0.0.1",
            f"--port={self.bench.config.http_port}",
            f"--queue={','.join(self.bench.config.workers.queues)}",
            f"--job-threads={self.bench.config.workers.count}",
            f"--restart-after-requests={lite_mode.restart_after_requests}",
            f"--restart-after-jobs={lite_mode.restart_after_jobs}",
            f"--restart-idle-seconds={lite_mode.restart_idle_seconds}",
            f"--request-drain-seconds={lite_mode.request_drain_seconds}",
            f"--job-drain-seconds={lite_mode.job_drain_seconds}",
        ]
        # One threaded process: capping the glibc arenas keeps the heap from
        # fragmenting across them, and preloading only pays off before a fork.
        arena_max = self.bench.config.gunicorn.malloc_arena_max or 2
        env = {**self.python_env(), "MALLOC_ARENA_MAX": str(arena_max), "FRAPPE_PRELOAD_MODULES": "0"}
        if dev:
            argv.append("--verbose")
        if dev and self.bench.has_python_reloader:
            argv.append("--dev")
        elif dev:
            # --dev also serves assets, but refuses to start without watchdog.
            env["FRAPPE_SERVE_ASSETS"] = "1"
        return ProcessDefinition(
            name="web",
            argv=argv,
            log_file=self.bench.logs_path / "web.log",
            env=env,
            working_dir=self.bench.sites_path,
            stop_timeout=lite_mode.stop_timeout,
            listen_address=(
                f"127.0.0.1:{self.bench.config.http_port}"
                if not dev and self.bench.has_runner_socket_support
                else None
            ),
        )

    def socketio_definition(self, dev: bool = False) -> ProcessDefinition:
        """The realtime process."""
        socket = None if dev else self.bench.realtime_socket
        if self.bench.config.socketio_backend == "python":
            argv = [str(self.python), "-m", "frappe.realtime.server"]
            working_dir = self.bench.path
            backend_env = self.python_env()
        else:
            argv = ["node", f"{self.bench.apps_path}/frappe/socketio.js"]
            working_dir = self.bench.sites_path
            backend_env = {"FRAPPE_SOCKETIO_UDS": str(socket)} if socket else {}
        return ProcessDefinition(
            name="socketio",
            argv=argv,
            log_file=self.bench.logs_path / "socketio.log",
            env=backend_env,
            working_dir=working_dir,
            socket_file=socket,
        )

    def watch_definition(self) -> ProcessDefinition:
        """The asset watch process."""
        # Non-critical: frappe watch dies when the initial esbuild build fails
        # (e.g. unbuilt assets on a fresh bench); the bench must outlive it.
        return ProcessDefinition(
            name="watch",
            argv=[str(self.python), "-m", "frappe.utils.bench_helper", "frappe", "watch"],
            log_file=self.bench.logs_path / "watch.log",
            env=self.python_env(),
            working_dir=self.bench.sites_path,
            critical=False,
        )

    def worker_pool_definitions(self) -> list[ProcessDefinition]:
        """Combine identical queue groups; keep `worker_pool` for a single pool."""
        counts: dict[str, int] = {}
        for group in self.bench.config.workers.groups:
            queues = ",".join(group.queues)
            counts[queues] = counts.get(queues, 0) + group.count
        return [
            self.worker_pool_definition(
                "worker_pool" if len(counts) == 1 else f"worker_pool_{queue_slug(queues)}", queues, count
            )
            for queues, count in counts.items()
        ]

    def worker_pool_definition(self, name: str, queues: str, num_workers: int) -> ProcessDefinition:
        """A worker pool process for the queues."""
        return ProcessDefinition(
            name=name,
            argv=[
                str(self.python),
                "-m",
                "frappe.utils.bench_helper",
                "frappe",
                "worker-pool",
                "--num-workers",
                str(num_workers),
                "--queue",
                queues,
            ],
            log_file=self.bench.logs_path / f"{name}.log",
            env=self.python_env(),
            working_dir=self.bench.sites_path,
            stop_main_process_only=True,
        )

    def worker_definitions(self, queue: str, count: int) -> list[ProcessDefinition]:
        """The worker processes of one queue."""
        sites = self.bench.sites_path
        slug = queue_slug(queue)
        return [
            ProcessDefinition(
                name=f"worker_{slug}_{i}",
                argv=[
                    str(self.python),
                    "-m",
                    "frappe.utils.bench_helper",
                    "frappe",
                    "worker",
                    "--queue",
                    queue,
                ],
                log_file=self.bench.logs_path / f"worker_{slug}_{i}.log",
                env=self.python_env(),
                working_dir=sites,
            )
            for i in range(1, count + 1)
        ]

    def schedule_definition(self) -> ProcessDefinition:
        """Plain `frappe worker` has no scheduler; lite and worker-pool run their own."""
        return ProcessDefinition(
            name="schedule",
            argv=[str(self.python), "-m", "frappe.utils.bench_helper", "frappe", "schedule"],
            log_file=self.bench.logs_path / "schedule.log",
            env=self.python_env(),
            working_dir=self.bench.sites_path,
        )

    def redis_definition(self, name: str, config_filename: str) -> ProcessDefinition:
        """A Redis process."""
        from pilot.managers.redis import redis_server_binary

        return ProcessDefinition(
            name=name,
            argv=[
                redis_server_binary() or "redis-server",
                f"{self.bench.config_path}/{config_filename}",
            ],
            log_file=self.bench.logs_path / f"{name}.log",
            stop_timeout=300,
        )

    def admin_definition(self) -> ProcessDefinition:
        """The Admin process."""
        from pilot.core.server import Server

        root = Server().root
        admin = AdminEnvManager(root)
        return ProcessDefinition(
            name="admin",
            argv=[
                str(admin.gunicorn),
                "-c",
                str(self.bench.config_path / "admin-gunicorn.conf.py"),
                "admin.backend.wsgi:application",
            ],
            log_file=self.bench.logs_path / "admin.log",
            env={
                **self.python_env(),
                "BENCH_ADMIN_ROOT": str(self.bench.path),
                "PYTHONPATH": str(root),
                "MALLOC_ARENA_MAX": "2",
            },
            working_dir=root,
        )

    def watch_admin_definition(self) -> ProcessDefinition:
        """The Admin frontend watch process."""
        return self.build_admin_definition("--dev")

    def build_admin_definition(self, mode_flag: str) -> ProcessDefinition:
        """The Admin frontend build process in a mode."""
        from pilot.core.server import Server

        root = Server().root
        python = AdminEnvManager(root).python
        cfg = self.bench.config.admin
        return ProcessDefinition(
            name="admin",
            argv=[
                str(python),
                "-m",
                "admin.backend.run_server",
                "--bench-root",
                str(self.bench.path),
                "--port",
                str(cfg.port),
                "--timeout",
                str(cfg.timeout),
                mode_flag,
            ],
            log_file=self.bench.logs_path / "admin.log",
            env={**self.python_env(), "PYTHONPATH": str(root)},
        )

    def admin_frontend_dev_definition(self) -> ProcessDefinition:
        """The Admin frontend dev server process."""
        from pilot.core.server import Server

        frontend_dir = Server().root / "admin" / "frontend"
        cfg = self.bench.config.admin
        return ProcessDefinition(
            name="admin-ui",
            argv=["npm", "--prefix", str(frontend_dir), "run", "dev"],
            log_file=self.bench.logs_path / "admin-ui.log",
            env={"VITE_ADMIN_PORT": str(cfg.port)},
        )
