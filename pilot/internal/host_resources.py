from __future__ import annotations

import os
import socket
from pathlib import Path


class DiskUsage:
    """Disk space a directory tree takes, never following symlinks. Folders this user cannot read count as empty."""

    timeout = 10

    def __init__(self, path: Path | str, without: tuple[str, ...] = ()) -> None:
        self.path = Path(path)
        self.without = without  # names to leave out at any depth; only GNU du can

    @property
    def bytes(self) -> int:
        """Allocated bytes; 0 for a missing path, which is legitimately empty."""
        if not os.path.lexists(self.path):
            return 0
        # `du -sk` is POSIX; the GNU-only `-b` fails on BSD and macOS.
        excludes = [f"--exclude={name}" for name in self.without]
        return int(self.get_output(["du", "-sk", *excludes, str(self.path)]).split()[0]) * 1024

    def get_output(self, argv: list[str]) -> str:
        """The command's output. du exits 1 after an unreadable folder but still prints the total."""
        from pilot.internal.command import Command

        command = Command(argv, timeout=self.timeout)
        process = command.start()
        stdout, stderr = command.wait(process)
        if process.returncode != 0 and not stdout.strip():
            raise command.get_failure(process.returncode, stdout, stderr)
        return stdout.decode()


class LocalPort:
    """A TCP port on 127.0.0.1."""

    def __init__(self, number: int) -> None:
        self.number = number

    @property
    def is_listening(self) -> bool:
        """Whether something accepts connections on it now."""
        try:
            with socket.create_connection(("127.0.0.1", self.number), timeout=0.2):
                return True
        except OSError:
            return False

    def get_first_free(self) -> int:
        """This port or the first free one after it. macOS keeps the port as it is."""
        from pilot.managers.platform import HostPlatform

        if HostPlatform().is_macos:
            return self.number
        number = self.number
        while LocalPort(number).is_listening:
            number += 1
        return number


class InstalledPackages:
    """Packages installed in a Python environment, read from their metadata files."""

    def __init__(self, env_path: Path) -> None:
        self.env_path = env_path

    def get_version(self, name: str) -> str:
        """The installed version of a package, or "" when it is not installed. No subprocess."""
        lib_dir = self.env_path / "lib"
        if not lib_dir.is_dir():
            return ""
        normalized = name.replace("-", "_")
        for python_dir in lib_dir.iterdir():
            site_packages = python_dir / "site-packages"
            if not site_packages.is_dir():
                continue
            for dist_info in site_packages.glob(f"{normalized}-*.dist-info"):
                metadata = dist_info / "METADATA"
                if not metadata.exists():
                    continue
                for line in metadata.read_text(errors="replace").splitlines():
                    if line.startswith("Version:"):
                        return line.split(":", 1)[1].strip()
        return ""
