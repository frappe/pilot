from __future__ import annotations

import json
import platform
import subprocess
import time
from dataclasses import asdict
from pathlib import Path
from typing import TYPE_CHECKING, ClassVar

from pilot.exceptions import BenchError
from pilot.internal.atomic_file import atomic_write_private_text
from pilot.internal.command import run_command
from pilot.internal.template import Template
from pilot.managers.platform import HostPlatform
from pilot.managers.systemd_user import SystemdUserMixin

if TYPE_CHECKING:
    from pilot.config.vpn import WireGuardTunnel


class WireGuardClient(SystemdUserMixin):
    """The program that joins a WireGuard VPN and hands its web traffic to nginx. Its source is in vpn-client/."""

    unit_name = "pilot-vpn.service"
    unit_template = Template.from_path(Path(__file__).parent / "templates" / "pilot-vpn.service.template")
    machines: ClassVar[dict[str, str]] = {"x86_64": "amd64", "aarch64": "arm64"}
    # The client writes its status every 2 seconds.
    status_age_limit = 30
    # WireGuard makes a new handshake every 2 minutes on a connection that works.
    handshake_age_limit = 180

    def __init__(self, root: Path) -> None:
        self.root = root

    @property
    def program_path(self) -> Path:
        """The program for the processor of this host. A release has it; a checkout builds it."""
        machine = self.machines.get(platform.machine(), platform.machine())
        return self.root / "vpn-client" / "dist" / f"pilot-vpn-linux-{machine}"

    @property
    def state_dir(self) -> Path:
        """The private folder with the keys and the status."""
        return self.root / "system" / "vpn"

    @property
    def is_supported(self) -> bool:
        """Whether this host can run the client."""
        return HostPlatform.native_process_manager == "systemd" and self.program_path.is_file()

    @property
    def last_handshake(self) -> int:
        """When the VPN server last answered, in Unix seconds; 0 when it never did."""
        return self._read_status().get("last_handshake", 0)

    @property
    def is_connected(self) -> bool:
        """Whether the client runs and the VPN server answers."""
        status, now = self._read_status(), time.time()
        return (
            now - status.get("updated", 0) < self.status_age_limit
            and now - status.get("last_handshake", 0) < self.handshake_age_limit
        )

    def check_support(self) -> None:
        """Raise when this host cannot run the client."""
        if HostPlatform.native_process_manager != "systemd":
            raise BenchError("The WireGuard client needs a Linux server with systemd.")
        if not self.program_path.is_file():
            raise BenchError(
                "This Pilot has no WireGuard client. In a development checkout, run scripts/build-vpn-client.sh."
            )

    def start(self, tunnel: WireGuardTunnel) -> None:
        """Run the client for this tunnel, now and at boot. It restarts only when something changed."""
        self.state_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
        settings = asdict(tunnel)
        settings.pop("name")
        settings["forwards"] = self._forwards(settings.pop("ports"))
        is_changed = self._write(self._config_path, json.dumps(settings, indent=1))
        is_changed |= self._write(
            self._unit_path,
            self.unit_template.render(
                program=self.program_path, config=self._config_path, status=self._status_path
            ),
        )
        if is_changed:
            self._status_path.unlink(missing_ok=True)
            self._run("daemon-reload")
            self._run("enable", self.unit_name)
            self._run("restart", self.unit_name)
        else:
            self._run("start", self.unit_name)

    def stop(self) -> None:
        """Stop the client and delete its keys."""
        if self._unit_path.exists():
            self._run("disable", "--now", self.unit_name)
            self._unit_path.unlink()
            self._run("daemon-reload")
        self._config_path.unlink(missing_ok=True)
        self._status_path.unlink(missing_ok=True)

    def restart_with_new_program(self) -> None:
        """Move a running client to the program of the installed release."""
        if self._unit_path.exists():
            self._run("try-restart", self.unit_name)

    @property
    def _config_path(self) -> Path:
        """The file with the keys that the client reads."""
        return self.state_dir / "client.json"

    @property
    def _status_path(self) -> Path:
        """The file that the client writes."""
        return self.state_dir / "status.json"

    @property
    def _unit_path(self) -> Path:
        """The systemd unit of the client."""
        return self.user_unit_dir / self.unit_name

    def _read_status(self) -> dict:
        """The status that the client wrote last."""
        try:
            return json.loads(self._status_path.read_text())
        except (OSError, json.JSONDecodeError):
            return {}

    def _run(self, *args: str) -> subprocess.CompletedProcess:
        """Run systemctl for the units of this user."""
        return run_command(self._systemctl(*args), env=self._systemctl_env(), timeout=30)

    @staticmethod
    def _forwards(ports: list[int]) -> dict[str, dict]:
        """Where each port of the VPN address leads. Only nginx learns the address of the device, because
        other programs do not read the PROXY protocol."""
        from pilot.managers.nginx import TUNNEL_LISTEN

        nginx = {80: TUNNEL_LISTEN.http, 443: TUNNEL_LISTEN.https}
        return {
            str(port): {"target": nginx.get(port, f"127.0.0.1:{port}"), "sends_device_address": port in nginx}
            for port in ports
        }

    @staticmethod
    def _write(path: Path, content: str) -> bool:
        """Write a private file when its content differs. Returns whether it did."""
        if path.is_file() and path.read_text() == content:
            return False
        path.parent.mkdir(parents=True, exist_ok=True)
        atomic_write_private_text(path, content)
        return True
