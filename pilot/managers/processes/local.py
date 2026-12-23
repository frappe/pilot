from __future__ import annotations

import contextlib
import os
import shlex
import signal
import subprocess
import sys
import threading
import time
from collections.abc import Iterator
from pathlib import Path
from typing import TYPE_CHECKING

from pilot.exceptions import BenchError
from pilot.managers.environment import AdminEnvManager
from pilot.managers.gunicorn import GunicornManager
from pilot.managers.processes.definitions import ProcessDefinition, ProcessDefinitionBuilder, ProcessState
from pilot.managers.processes.spawned import (
    RUNNER_VARIABLE,
    WIZARD_VARIABLE,
    PidFile,
    find_pids,
    has_variable,
    locked_directory,
    stop_groups,
)

if TYPE_CHECKING:
    from pilot.core.bench import Bench


def _tcp_port_open(port: int, host: str = "127.0.0.1") -> bool:
    """Whether something listens on the port."""
    import socket

    try:
        with socket.create_connection((host, port), timeout=0.5):
            return True
    except OSError:
        return False


class ProcessManager:
    # Redis holds the job queue, and the admin plane is what issues the reload.
    # Both must survive it, so only app-code processes are restarted.
    non_reloadable = frozenset({"admin", "admin-ui", "redis_cache", "redis_queue", "watch"})
    # Stopped last, so their clients are already gone and cannot log a lost connection.
    datastores = frozenset({"redis_cache", "redis_queue"})
    stop_grace_seconds = 5
    # Longer than a runner that is stopping needs for its two groups.
    claim_timeout_seconds = 25
    colors = (
        "\033[36m",
        "\033[32m",
        "\033[33m",
        "\033[35m",
        "\033[34m",
        "\033[96m",
        "\033[92m",
        "\033[93m",
    )
    reset = "\033[0m"

    def __init__(self, bench: "Bench", watch_admin_js: bool | None = None) -> None:
        self.bench = bench
        self.watch_admin_js = bench.config.watch_admin_js if watch_admin_js is None else watch_admin_js
        self._procs: dict[str, subprocess.Popen] = {}
        self._colors: dict[str, str] = {}
        self._stopping = False

    @classmethod
    def for_bench(cls, bench: "Bench") -> "ProcessManager":
        """The process manager for the bench's production setting."""
        prod = bench.config.production
        if not prod.enabled:
            return ProcessManager(bench)
        if prod.process_manager == "systemd":
            from pilot.managers.processes.systemd import SystemdProcessManager

            return SystemdProcessManager(bench)
        from pilot.managers.processes.supervisor import SupervisorProcessManager

        return SupervisorProcessManager(bench)

    @classmethod
    def detect_running(cls, bench: "Bench") -> "ProcessManager":
        """The process manager that runs the bench now."""
        # Probe runtime state, not config presence, so a lingering config from a
        # switched manager can't mislead. Falls back to for_bench when none runs.
        from pilot.managers.processes.supervisor import SupervisorProcessManager
        from pilot.managers.processes.systemd import SystemdProcessManager

        for manager in (SystemdProcessManager(bench), SupervisorProcessManager(bench)):
            if manager.is_running():
                return manager
        return cls.for_bench(bench)

    @classmethod
    def detect_admin_manager(cls, bench: "Bench") -> "ProcessManager":
        """The process manager that runs the bench's Admin now, else the one that runs the bench. A bench
        in the setup wizard of a production host runs only its Admin under a managed one."""
        from pilot.managers.processes.supervisor import SupervisorProcessManager
        from pilot.managers.processes.systemd import SystemdProcessManager

        for manager in (SystemdProcessManager(bench), SupervisorProcessManager(bench)):
            if manager.is_admin_running():
                return manager
        return cls.detect_running(bench)

    @property
    def procfile_path(self) -> Path:
        """The Procfile."""
        return self.bench.config_path / "Procfile"

    @property
    def pid_file(self) -> Path:
        """The PID file of pilot start."""
        return self.bench.pids_path / "bench.pid"

    @property
    def launched_file(self) -> Path:
        """Exists once pilot start has launched its processes, so what answers on the
        bench's ports is no longer a leftover of an earlier run."""
        return self.bench.pids_path / "bench.launched"

    @property
    def reload_request_file(self) -> Path:
        """The file that asks pilot start to reload workers."""
        return self.bench.pids_path / "reload.request"

    @property
    def python(self) -> Path:
        """The bench Python."""
        return self.bench.env_path / "bin" / "python"

    @property
    def _definitions(self) -> ProcessDefinitionBuilder:
        """The process definition builder."""
        return ProcessDefinitionBuilder(self.bench, self.python, self.watch_admin_js)

    def write_config(self) -> None:
        """Write the Procfile and the configs the processes need."""
        from pilot.core.server import Server

        definitions = self._process_definitions()
        if any(pd.name == "admin" for pd in definitions):
            AdminEnvManager(Server().root).ensure()
        self._ensure_redis_config()
        self._ensure_gunicorn_config()
        lines = [f"{pd.name}: {shlex.join(pd.argv_with_hooks)}\n" for pd in definitions]
        self.procfile_path.write_text("".join(lines))

    def _ensure_gunicorn_config(self) -> None:
        """Write the gunicorn config."""
        GunicornManager(self.bench).generate_config()

    def _ensure_redis_config(self) -> None:
        """Write the Redis configs."""
        from pilot.managers.redis import RedisManager

        RedisManager(self.bench.config.redis, self.bench).generate_configs()

    def is_configured(self) -> bool:
        """Whether the Procfile exists."""
        return self.procfile_path.exists()

    def start(self) -> None:
        """Run the processes in the foreground."""
        with self.claim(self.claim_timeout_seconds):
            PidFile(self.pid_file).write(os.getpid())
            try:
                self.write_config()
                self.bench.write_common_site_config()
                self.clear_leftovers()
                self._run_processes(self._process_definitions())
            finally:
                self.launched_file.unlink(missing_ok=True)
                self._cleanup_proc_pid_files()
                self.pid_file.unlink(missing_ok=True)

    @contextlib.contextmanager
    def claim(self, timeout: float) -> Iterator[None]:
        """Be the only process that runs, changes or deletes the bench's processes. Raise when
        another one still does after the timeout."""
        self.ensure_no_legacy_runner()
        with contextlib.ExitStack() as stack:
            try:
                stack.enter_context(locked_directory(self.bench.path, timeout))
            except TimeoutError as error:
                raise BenchError(f"Bench '{self.bench.config.name}' is already running.") from error
            except FileNotFoundError as error:
                raise BenchError(f"Bench '{self.bench.config.name}' was deleted.") from error
            if not self.bench.path.exists():
                raise BenchError(f"Bench '{self.bench.config.name}' was deleted.")
            self.bench.pids_path.mkdir(exist_ok=True)
            self.launched_file.unlink(missing_ok=True)
            self.pid_file.unlink(missing_ok=True)
            yield

    def start_workload(self) -> None:
        """Run the processes in the foreground."""
        self.start()

    def stop(self) -> None:
        """Stop pilot start and its processes, or what a killed one left behind."""
        self.ensure_no_legacy_runner()
        pid = self.running_pid
        if pid is not None:
            with contextlib.suppress(ProcessLookupError):
                os.kill(pid, signal.SIGTERM)
            return
        wizard_pids = self._find_wizard()
        for pid in wizard_pids:
            with contextlib.suppress(ProcessLookupError):
                os.kill(pid, signal.SIGTERM)
        if not self.stop_orphans() and not wizard_pids:
            raise BenchError("Bench is not running.")

    def _find_wizard(self) -> list[int]:
        """The setup wizard, which has no pid file. Another program can hold the same text in its
        command line, so the environment has to name the bench too."""
        candidates = find_pids(f"-m admin.backend.run_server --bench-root {self.bench.path} ", "--wizard")
        return [pid for pid in candidates if has_variable(pid, f"{WIZARD_VARIABLE}={self.bench.path}")]

    def is_running(self) -> bool:
        """Whether pilot start runs."""
        return self.running_pid is not None or PidFile(self.pid_file).legacy_pid is not None

    @property
    def running_pid(self) -> int | None:
        """The pid of pilot start while it runs."""
        return PidFile(self.pid_file).pid

    def is_runner(self, record: tuple[int, str] | None) -> bool:
        """Whether the runner that this record names, and not a later one, still runs."""
        pid_file = PidFile(self.pid_file)
        return record is not None and pid_file.pid is not None and pid_file.record == record

    def ensure_no_legacy_runner(self) -> None:
        """Raise while a runner that an older Pilot started may still be there."""
        pid = PidFile(self.pid_file).legacy_pid
        if pid is not None:
            raise BenchError(
                f"Process {pid} looks like a 'pilot start' of an older Pilot. "
                f"Check it, stop it with Ctrl-C or 'kill {pid}', then retry. "
                f"If it is something else, delete {self.pid_file} instead."
            )

    @property
    def is_launched(self) -> bool:
        """Whether the runner launched its processes and no critical one died since, which the
        runner may not have noticed yet."""
        return self.launched_file.exists() and not any(
            PidFile(self.bench.pids_path / f"{definition.name}.pid").is_dead
            for definition in self._process_definitions()
            if definition.critical
        )

    def stop_orphans(self) -> bool:
        """Stop processes a killed pilot start left behind, which still hold the bench's
        ports. True when there were any; raise when one is still there. Does nothing while a
        runner owns the processes."""
        if not any(self.bench.pids_path.glob("*.pid")):
            return False
        with contextlib.ExitStack() as stack:
            try:
                stack.enter_context(self.claim(timeout=1))
            except BenchError:
                return False
            return self.clear_leftovers()

    def _stop_orphans(self) -> bool:
        """Stop the leftover processes; the caller holds the runner lock."""
        orphans = {}
        remaining: list[int] = []
        for path in self._child_pid_files:
            pid_file = PidFile(path)
            group = pid_file.group
            if group is None:
                path.unlink(missing_ok=True)
            elif pid_file.is_group_of(self.bench.path):
                orphans[path] = group
        for is_datastore in (False, True):
            groups = [
                group for path, group in orphans.items() if (path.stem in self.datastores) is is_datastore
            ]
            remaining += stop_groups(groups, self.stop_grace_seconds)
        for path, group in orphans.items():
            if group not in remaining:
                print(f"[{path.stem}] stopped a leftover process of an earlier run", file=sys.stderr)
                path.unlink(missing_ok=True)
        return bool(orphans)

    @property
    def _child_pid_files(self) -> list[Path]:
        """The pid files of the processes that a runner started."""
        return [path for path in self.bench.pids_path.glob("*.pid") if path != self.pid_file]

    @property
    def _leftover_messages(self) -> list[str]:
        """What to do about each process that may be left over and was not stopped."""
        return [
            f"[{path.stem}] process group {group} may be left over from an earlier run, and Pilot could "
            f"not stop it safely. Check it, then stop it with: kill -9 -- -{group}\n"
            f"If it is something else, delete {path} instead."
            for path in self._child_pid_files
            if (group := PidFile(path).group)
        ]

    def clear_leftovers(self) -> bool:
        """Stop the leftover processes, and raise when one is still there. A new process would
        take over its pid file, and a deleted bench would lose it. True when there were any. The
        caller holds the claim."""
        is_any_stopped = self._stop_orphans()
        if messages := self._leftover_messages:
            raise BenchError("\n".join(messages))
        return is_any_stopped

    def stop_admin(self) -> None:
        """Do nothing; pilot start runs the Admin with the workload."""
        pass

    def restart(self) -> None:
        """Do nothing; development has no restart."""
        pass

    def restart_admin(self) -> None:
        """Do nothing; development has no Admin restart."""
        pass

    def wake_admin(self) -> None:
        """Do nothing; pilot start and supervisord already run the Admin with the bench."""

    def is_admin_running(self) -> bool:
        """Whether the Admin port is open."""
        return _tcp_port_open(self.bench.config.admin.port)

    def get_process_states(self, definitions: list[ProcessDefinition]) -> dict[str, ProcessState]:
        """Read from the pid files the dev runner writes for each process."""
        states = {}
        for definition in definitions:
            pid = PidFile(self.bench.pids_path / f"{definition.name}.pid").pid
            states[definition.name] = ProcessState("running", pid) if pid else ProcessState("stopped")
        return states

    def restart_processes(self, definitions: list[ProcessDefinition]) -> None:
        """Raise; only production can restart one process."""
        raise BenchError("Restarting one process needs a production bench; restart `pilot start` instead.")

    def reload_workers(self, web_only: bool = False) -> None:
        """Ask the running dev supervisor to restart its workload processes.

        Callers are separate processes (tasks, CLI), so this leaves a request
        the supervisor picks up rather than signalling processes it does not own."""
        self._clear_frappe_cache()
        if not self.is_running():
            return
        self.bench.pids_path.mkdir(parents=True, exist_ok=True)
        self.reload_request_file.write_text("web" if web_only else "workload")

    def _clear_frappe_cache(self) -> None:
        """Drop the cached app/module map and asset manifest, so restarted
        processes read apps.txt instead of importing a removed app."""
        with contextlib.suppress(BenchError, OSError):
            self.bench.clear_cache()

    def _apply_reload_request(self, defs_by_name: dict[str, ProcessDefinition]) -> None:
        """Restart the processes a queued reload asked for, leaving admin alone."""
        try:
            scope = self.reload_request_file.read_text().strip()
        except OSError:
            return
        self.reload_request_file.unlink(missing_ok=True)
        names = ["web"] if scope == "web" else [n for n in self._procs if n not in self.non_reloadable]
        for name in names:
            definition = defs_by_name.get(name)
            if definition is None or name not in self._procs:
                continue
            print(f"[{name}] reloading", file=sys.stderr)
            if self._terminate(self._procs[name]):
                self._spawn(definition)
            else:
                # A new process would take over the pid file, and the old one would be lost.
                print(f"[{name}] could not be stopped, so it was not reloaded", file=sys.stderr)

    def _terminate(self, proc: subprocess.Popen) -> bool:
        """Stop a process group, and kill it when it does not stop. False when a member is left."""
        return not stop_groups([proc.pid], self.stop_grace_seconds, reap=proc.poll)

    def _spawn(self, pd: ProcessDefinition) -> None:
        """Start a process and stream its output."""
        try:
            proc = subprocess.Popen(
                pd.argv_with_hooks,
                stdin=subprocess.DEVNULL,
                stdout=subprocess.PIPE,
                stderr=subprocess.STDOUT,
                preexec_fn=os.setsid,
                cwd=str(pd.working_dir) if pd.working_dir else None,
                env={**os.environ, **pd.env, RUNNER_VARIABLE: str(self.bench.path)},
            )
        except OSError as exc:
            if pd.critical:
                raise
            print(f"[{pd.name}] failed to start: {exc}; continuing without it", file=sys.stderr)
            return
        self._procs[pd.name] = proc
        PidFile(self.bench.pids_path / f"{pd.name}.pid").write(proc.pid)
        threading.Thread(target=self._stream, args=(pd.name, proc, self._color(pd.name)), daemon=True).start()

    def _color(self, name: str) -> str:
        """The color of a process name."""
        return self._colors.setdefault(name, self.colors[len(self._colors) % len(self.colors)])

    def _run_processes(self, defs: list[ProcessDefinition]) -> None:
        """Run the processes until a signal arrives. Raise when a critical process exits."""
        original_sigterm = signal.getsignal(signal.SIGTERM)
        original_sigint = signal.getsignal(signal.SIGINT)

        def _stop(_signum, _frame):
            """Leave the loop, which stops every process."""
            self._stopping = True

        signal.signal(signal.SIGTERM, _stop)
        signal.signal(signal.SIGINT, _stop)

        self.reload_request_file.unlink(missing_ok=True)
        defs_by_name = {pd.name: pd for pd in defs}
        is_critical = {pd.name: pd.critical for pd in defs}
        crashed: str | None = None
        # finally also stops what already started when a critical process cannot launch.
        try:
            for pd in defs:
                if self._stopping:
                    break
                self._spawn(pd)
            if not self._stopping:
                self.launched_file.touch()

            while not self._stopping:
                crashed = self._reap_exited(is_critical)
                if crashed:
                    self._stopping = True
                else:
                    self._apply_reload_request(defs_by_name)
                    time.sleep(0.5)
        finally:
            self._stop_all()
            signal.signal(signal.SIGTERM, original_sigterm)
            signal.signal(signal.SIGINT, original_sigint)
        if crashed:
            raise BenchError(f"Stopped the bench because a critical process failed: {crashed}.")

    def _reap_exited(self, is_critical: dict[str, bool]) -> str | None:
        """Drop exited noncritical processes. Return why when a critical one exited."""
        for name, proc in list(self._procs.items()):
            if proc.poll() is None:
                continue
            if is_critical[name]:
                print(f"[{name}] exited with code {proc.returncode}", file=sys.stderr)
                return f"{name} exited with code {proc.returncode}"
            print(f"[{name}] exited with code {proc.returncode}; continuing without it", file=sys.stderr)
            del self._procs[name]
            stop_groups([proc.pid], self.stop_grace_seconds)
            self._forget_ended(name)
        return None

    def _stream(self, name: str, proc: subprocess.Popen, color: str) -> None:
        """Print the process output with a colored prefix."""
        assert proc.stdout is not None
        prefix = f"{color}[{name}]{self.reset} "
        for raw in proc.stdout:
            sys.stdout.write(prefix + raw.decode(errors="replace") + self.reset)
            sys.stdout.flush()

    def _stop_all(self) -> None:
        """Drain the workload before redis. Killing them together leaves the workers
        and the realtime bridge retrying a socket that is already closed."""
        names = list(self._procs)
        self._stop_group([name for name in names if name not in self.datastores])
        self._stop_group([name for name in names if name in self.datastores])
        self.reload_request_file.unlink(missing_ok=True)

    def _stop_group(self, names: list[str]) -> None:
        """Stop the processes together, so they share the grace period."""
        procs = [self._procs[name] for name in names if name in self._procs]

        def reap() -> None:
            """Collect the processes that exited."""
            for proc in procs:
                proc.poll()

        stop_groups([proc.pid for proc in procs], self.stop_grace_seconds, reap)

    def _cleanup_proc_pid_files(self) -> None:
        """Remove the process PID files."""
        for name in self._procs:
            self._forget_ended(name)

    def _forget_ended(self, name: str) -> None:
        """Remove the PID file, unless a process that not even SIGKILL ended is still there."""
        path = self.bench.pids_path / f"{name}.pid"
        if PidFile(path).group is None:
            path.unlink(missing_ok=True)

    @property
    def process_definitions(self) -> list[ProcessDefinition]:
        """The processes this manager runs."""
        return self._process_definitions()

    def _prod_process_definitions(self) -> list[ProcessDefinition]:
        """The production process definitions."""
        return self._definitions.prod_process_definitions()

    def _process_definitions(self) -> list[ProcessDefinition]:
        """The development process definitions."""
        return self._definitions.process_definitions()
