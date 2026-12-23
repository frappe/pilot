from __future__ import annotations

import contextlib
import json
import secrets
import shutil
import socket
import time
import urllib.error
import urllib.request
from collections.abc import Callable
from dataclasses import replace
from typing import TYPE_CHECKING

from pilot.config.common_site_config import read_common_site_config, update_common_site_config
from pilot.exceptions import BenchError
from pilot.internal.command import run_command
from pilot.internal.host_resources import DiskUsage
from pilot.managers.processes.definitions import ProcessDefinitionBuilder
from pilot.managers.processes.sandbox import PilotSandboxPaths
from pilot.managers.processes.systemd import SystemdProcessManager
from pilot.managers.processes.systemd_render import SystemdRenderer

if TYPE_CHECKING:
    from pilot.core.bench import Bench
    from pilot.managers.processes.definitions import ProcessDefinition

DROP_IN = "online-update.conf"
UNCOPIED = (".git", "node_modules")
# nginx closes a kept-alive upstream connection only when its old workers exit.
DRAIN_SECONDS = 5
# The lite process without its jobs, which get their own process: old workers must stop before the new
# release takes requests, as they cannot run a job that only the new code has. It never restarts itself, as
# nothing would hold its port meanwhile.
LITE_WEB_ONLY = (
    "--job-threads=0",
    "--restart-after-requests=0",
    "--restart-after-jobs=0",
    "--restart-idle-seconds=0",
)


class Standby:
    """A second copy of the bench's web and worker processes. It serves the release the bench runs now,
    from its own `apps/` and `env/`, while an online update changes those of the bench.

    Sites, config, logs, Redis and the database stay shared."""

    def __init__(self, bench: "Bench") -> None:
        self.bench = bench
        self.path = bench.path / "standby"
        self.units_path = self.path / "units"
        self.address_file = self.path / "address"
        # While it exists, the units the standby replaces do not start, not even after a reboot.
        self.hold_file = self.path / "holds-bench"
        self.manager = SystemdProcessManager(bench)

    @property
    def upstream_server(self) -> str:
        """The address nginx proxies to while the standby serves the bench, or empty."""
        with contextlib.suppress(FileNotFoundError):
            return self.address_file.read_text().strip()
        return ""

    @property
    def has_taken_over(self) -> bool:
        """Whether the bench has to serve again before the standby can go. The address file stays, empty,
        while the bench takes over, so a hand-back that was cut short runs again."""
        return self.address_file.exists()

    @property
    def is_in_charge(self) -> bool:
        """Whether the standby has replaced the bench's units, so that the bench's code can change."""
        return self.hold_file.exists()

    @property
    def realtime_port(self) -> int:
        """The port nginx proxies realtime to. In lite mode realtime lives in the web process."""
        return self.port if self.bench.is_lite_mode and self.upstream_server else self.bench.realtime_port

    @property
    def estimated_size(self) -> int:
        """The bytes a new copy takes. The environment is hard-linked, so it takes almost none."""
        usage = DiskUsage(self.bench.apps_path, without=UNCOPIED)
        usage.timeout = 120  # a cold disk reads the many small files slowly
        return usage.bytes

    def create(self) -> None:
        """Copy the running release and write its units. Nothing starts yet."""
        if self.path.exists():
            raise BenchError(f"{self.path} exists: an earlier online update did not finish.")
        self.units_path.mkdir(parents=True)
        self.copy_apps()
        self.copy_env()
        for name in ("sites", "config", "logs"):
            (self.path / name).symlink_to(self.bench.path / name)
        self.pin_bench_id()
        self.write_units()

    def copy_apps(self) -> None:
        """Copy the source of each app. A linked app never changes in an update, so its link is enough."""
        for app in self.bench.apps_path.iterdir():
            target = self.path / "apps" / app.name
            if app.is_symlink():
                target.parent.mkdir(exist_ok=True)
                target.symlink_to(app.resolve())
            elif app.is_dir():
                shutil.copytree(app, target, symlinks=True, ignore=shutil.ignore_patterns(*UNCOPIED))
                if (app / "node_modules").exists():
                    (target / "node_modules").symlink_to(app / "node_modules")

    def copy_env(self) -> None:
        """Hard-link the environment, as an install replaces files instead of writing into them, then
        point its editable installs at the copied apps."""
        env = self.path / "env"
        run_command(["cp", "-al", str(self.bench.env_path), str(env)])
        for site_packages in env.glob("lib/python*/site-packages"):
            for path in (*site_packages.glob("*.pth"), *site_packages.glob("*.py")):
                text = path.read_text()
                moved = text.replace(f"{self.bench.apps_path}/", f"{self.path / 'apps'}/")
                if moved != text:
                    path.unlink()  # writing in place would change the bench's own file
                    path.write_text(moved)

    def pin_bench_id(self) -> None:
        """Frappe names job queues after the bench path. Save the name, so both copies share the queues."""
        if read_common_site_config(self.bench.sites_path).get("bench_id"):
            return
        with update_common_site_config(self.bench.sites_path) as config:
            config["bench_id"] = str(self.bench.path.resolve()).strip("/").replace("/", "-")

    def write_units(self) -> None:
        """Write and link the units. Pilot's cleanup of stale units skips units linked from elsewhere."""
        renderer = SystemdRenderer(
            self.bench.config.name, self.manager.database_service, self.get_sandbox_properties(str(self.path))
        )
        port = self.get_free_port()
        (self.path / "port").write_text(str(port))
        for definition in self.get_definitions(port):
            unit = self.units_path / self.manager._unit_name(definition.name)
            unit.write_text(f"{renderer.render(definition)}\n[Install]\nWantedBy=default.target\n")
            link = self.manager.user_unit_dir / unit.name
            link.unlink(missing_ok=True)
            link.symlink_to(unit)
        self.systemctl("daemon-reload")

    def get_sandbox_properties(self, *read_paths: str) -> list[str]:
        """The sandbox that the bench's apps declare now, which may also read `read_paths`."""
        if not self.manager.is_sandboxed:
            return []
        read, write = self.manager.get_sandbox_paths()
        PilotSandboxPaths.create_entries(self.bench, write)
        return SystemdRenderer.get_sandbox_properties(
            self.bench.path, self.bench.path.parent, (*read, *read_paths), write
        )

    def refresh_sandbox(self) -> None:
        """Rewrite the units the bench takes over with, as the release it now holds may declare other
        sandbox paths. The other units follow when the update finishes."""
        if not (properties := self.get_sandbox_properties()):
            return
        renderer = SystemdRenderer(self.bench.config.name, self.manager.database_service, properties)
        for definition in self.manager.process_definitions:
            unit = self.manager._unit_name(definition.name)
            if unit in (*self.main_web_units, *self.main_worker_units):
                (self.manager.systemd_conf_dir / unit).write_text(renderer.render(definition))
        self.systemctl("daemon-reload")

    def get_definitions(self, port: int) -> list["ProcessDefinition"]:
        """The bench's web and worker processes, run from the standby's code."""
        python = str(self.path / "env" / "bin" / "python")
        release = secrets.token_hex(4)
        definitions = []
        for definition in self.copied_definitions:
            argv = [python, *definition.argv[1:]]
            if definition.name == "web" and self.bench.is_lite_mode:
                argv = [*argv, f"--port={port}", *LITE_WEB_ONLY]  # the last value of an option wins
            elif definition.name == "web":
                argv = [python, "-m", "gunicorn", "-b", f"127.0.0.1:{port}", *definition.argv[1:]]
            definitions.append(
                replace(
                    definition,
                    name=f"standby-{definition.name}",
                    argv=argv,
                    env={**definition.env, "FRAPPE_RELEASE": release},
                    working_dir=self.path / "sites",
                    log_file=self.bench.logs_path / f"standby-{definition.name}.log",
                    listen_address=None,
                )
            )
        return definitions

    @property
    def copied_definitions(self) -> list["ProcessDefinition"]:
        """The processes the standby runs its own copy of. An app's own processes keep the code they loaded."""
        builder = ProcessDefinitionBuilder(self.bench, self.manager.python, watch_admin_js=False)
        return [builder.web_definition(), *builder.worker_pool_definitions()]

    @staticmethod
    def get_free_port() -> int:
        """A loopback port nothing listens on."""
        with socket.socket() as listener:
            listener.bind(("127.0.0.1", 0))
            return listener.getsockname()[1]

    @property
    def port(self) -> int:
        """The port the standby web process listens on."""
        return int((self.path / "port").read_text())

    @property
    def web_unit(self) -> str:
        """The standby web unit."""
        return self.manager._unit_name("standby-web")

    @property
    def units(self) -> list[str]:
        """The installed standby units. A crash can leave only some of them."""
        links = (self.manager.user_unit_dir / unit.name for unit in self.units_path.glob("*.service"))
        return sorted(link.name for link in links if link.is_symlink())

    @property
    def worker_units(self) -> list[str]:
        """The standby worker units."""
        return [unit for unit in self.units if unit != self.web_unit]

    @property
    def main_web_units(self) -> list[str]:
        """The bench's own web socket and unit. Realtime checks sessions there, so they stay up unless
        realtime is in the same process, which would also keep running jobs."""
        return [f"{self.bench.config.name}-web.socket", self.manager._unit_name("web")]

    @property
    def main_worker_units(self) -> list[str]:
        """The bench's own worker units that the standby replaces. Lite mode has none."""
        if self.bench.is_lite_mode:
            return []
        return [
            self.manager._unit_name(definition.name)
            for definition in self.copied_definitions
            if definition.name != "web"
        ]

    @property
    def replaced_units(self) -> list[str]:
        """The bench's own units that stop while the standby serves."""
        return self.main_web_units if self.bench.is_lite_mode else self.main_worker_units

    def systemctl(self, *args: str, timeout: int | None = None) -> None:
        """Run a systemctl command on the user's units."""
        run_command(self.manager._systemctl(*args), env=self.manager._systemctl_env(), timeout=timeout)

    def take_over(self) -> None:
        """Serve requests and run jobs from the standby. Works again after a hand-back, until `remove`."""
        self.systemctl("enable", "--now", self.web_unit, *self.worker_units)
        wait_until_serving(self.bench, self.port)
        self.address_file.write_text(f"127.0.0.1:{self.port}\n")
        self.switch_nginx()
        self.hold_bench()
        self.systemctl("stop", *self.replaced_units)

    def hold_bench(self) -> None:
        """Keep the replaced units from starting. A reboot would run them on half-updated code."""
        for unit in self.replaced_units:
            drop_in = self.manager.user_unit_dir / f"{unit}.d" / DROP_IN
            drop_in.parent.mkdir(exist_ok=True)
            drop_in.write_text(f"[Unit]\nConditionPathExists=!{self.hold_file}\n")
        self.hold_file.touch()
        self.systemctl("daemon-reload")

    def remove_drop_ins(self) -> None:
        """Remove what `hold_bench` wrote. The glob also matches a bench named `<bench>-...`."""
        for drop_in in self.manager.user_unit_dir.glob(f"{self.bench.config.name}-*.d/{DROP_IN}"):
            if str(self.hold_file) in drop_in.read_text():
                drop_in.unlink()
                with contextlib.suppress(OSError):
                    drop_in.parent.rmdir()  # not empty when an operator has drop-ins of their own

    def hand_back(self, before_switch: Callable[[], None] = lambda: None) -> None:
        """Serve requests and run jobs from the bench again. The standby finishes what it started,
        and `remove` stops its web process. Safe to run again. Requests go to the standby until `before_switch`
        returns."""
        self.hold_file.unlink(missing_ok=True)
        # The old web process may still write what it read from old code; clear the cache once it is gone.
        # Its socket stays open, so a session check from realtime waits instead of failing.
        self.systemctl("stop", self.manager._unit_name("web"))
        self.bench.clear_cache()
        self.refresh_sandbox()
        self.systemctl("start", *self.main_web_units, *self.main_worker_units)
        if self.worker_units:
            self.systemctl("stop", *self.worker_units)
        wait_until_serving(self.bench, self.bench.config.http_port)
        before_switch()
        self.address_file.write_text("")
        self.switch_nginx()

    def switch_nginx(self) -> None:
        """Point nginx at `upstream_server`. A reload lets requests in progress finish."""
        from pilot.managers.nginx import NginxManager

        NginxManager(self.bench).reload_for_site_change()
        time.sleep(DRAIN_SECONDS)

    def remove(self) -> None:
        """Stop and delete the standby, also one that a crash left half made or half removed."""
        if not self.path.exists():
            return
        if units := self.units:
            self.systemctl("stop", *units)
            self.systemctl("disable", *units)
        for unit in units:
            (self.manager.user_unit_dir / unit).unlink(missing_ok=True)
        self.remove_drop_ins()
        self.systemctl("daemon-reload")
        shutil.rmtree(self.path)


def wait_until_serving(bench: "Bench", port: int, timeout: float = 90) -> None:
    """Wait until the web process on the port answers for every site."""
    deadline = time.monotonic() + timeout
    for site in bench.sites():
        while not is_serving(port, site.config.name):
            if time.monotonic() > deadline:
                raise BenchError(f"The web process on port {port} does not serve {site.config.name}.")
            time.sleep(0.3)


def is_serving(port: int, site: str) -> bool:
    """Whether the web process answers a request that needs the site's database."""
    request = urllib.request.Request(
        f"http://127.0.0.1:{port}/api/method/ping", headers={"X-Frappe-Site-Name": site}
    )
    try:
        with urllib.request.urlopen(request, timeout=10) as response:
            return json.load(response).get("message") == "pong"
    except (OSError, ValueError, urllib.error.URLError):
        return False
