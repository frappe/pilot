from __future__ import annotations

import json
import platform
import re
import subprocess
import time
import urllib.request
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import TYPE_CHECKING, ClassVar

from pilot.config import RedisConfig
from pilot.exceptions import BenchError, ConfigError
from pilot.internal.host_resources import LocalPort
from pilot.managers.packages import get_package_manager
from pilot.managers.platform import HostPlatform

if TYPE_CHECKING:
    from pilot.core.bench import Bench



def redis_server_binary() -> str | None:
    """Return redis-server or valkey-server when installed."""
    return HostPlatform().get_executable_path("redis-server") or HostPlatform().get_executable_path("valkey-server")


class RedisManager:
    block_start = "# BEGIN PILOT MANAGED BLOCK. Pilot rewrites this block; add your settings outside it."
    block_end = "# END PILOT MANAGED BLOCK"
    pilot_directive = re.compile(r"^(port|bind|save)\b")
    custom_redisearch = re.compile(r"^\s*loadmodule\s+\S*redisearch", re.MULTILINE | re.IGNORECASE)

    def __init__(self, config: RedisConfig, bench: "Bench") -> None:
        self.config = config
        self.bench = bench

    def is_installed(self) -> bool:
        """Whether redis-server is installed."""
        return redis_server_binary() is not None

    @staticmethod
    def installed_version() -> str:
        """Return the installed redis-server version (e.g. '7.0.11'), or '' if unavailable."""
        binary = redis_server_binary()
        if binary is None:
            return ""
        try:
            result = subprocess.run(
                [binary, "--version"],
                capture_output=True,
                text=True,
                timeout=5,
            )
        except (OSError, subprocess.SubprocessError):
            return ""
        # Output: "Redis server v=7.0.11 sha=... malloc=... bits=64 build=..."
        match = re.search(r"v=(\S+)", result.stdout)
        return match.group(1) if match else ""

    def install(self) -> None:
        """Install Redis if it is missing."""
        if self.is_installed():
            return
        package_manager = get_package_manager()
        package = self._brew_package() if HostPlatform().is_macos else "redis-server"
        package_manager.install(package)

    def _brew_package(self) -> str:
        """The Homebrew formula to use."""
        if self.config.version:
            return f"redis@{self.config.version}"
        return "redis"

    @property
    def servers(self) -> dict[str, int]:
        """Config filename -> port, one per Redis server the bench runs."""
        return {"redis_cache.conf": self.config.cache_port, "redis_queue.conf": self.config.queue_port}

    def generate_configs(self) -> None:
        """Write the Redis configs."""
        for filename, port in self.servers.items():
            modules = self.get_cache_modules() if filename == "redis_cache.conf" else []
            self._write_config(filename, port, modules)

    def get_cache_modules(self) -> list[Path]:
        """The modules the cache Redis loads, downloaded when missing."""
        module = RediSearchModule(self.bench)
        if not (self.config.redisearch and module.is_supported) or self.has_custom_redisearch:
            return []
        module.install()
        return [module.path]

    @property
    def has_custom_redisearch(self) -> bool:
        """Whether the cache config loads RediSearch outside Pilot's block, as older docs told users to."""
        before, after = self._split_custom_config(self.bench.config_path / "redis_cache.conf")
        return self.custom_redisearch.search(before + after) is not None

    @contextmanager
    def running(self) -> Iterator[None]:
        """Serve the bench's Redis for the duration, for commands such as migrate
        that need it while the bench is stopped. Servers already up are left alone."""
        binary = redis_server_binary()
        processes: list[subprocess.Popen] = []
        try:
            for name, port in self.servers.items():
                if LocalPort(port).is_listening:
                    continue
                if binary is None:
                    raise BenchError("redis-server is not installed. Install Redis or Valkey, then try again.")
                processes.append(
                    subprocess.Popen(
                        [binary, str(self.bench.config_path / name)],
                        stdout=subprocess.DEVNULL,
                        stderr=subprocess.DEVNULL,
                    )
                )
                wait_until_serving(port)
            yield
        finally:
            for process in processes:
                process.terminate()
            for process in processes:
                process.wait(timeout=10)

    def _write_config(self, filename: str, port: int, modules: list[Path]) -> None:
        """Write one Redis config."""
        self.bench.config_path.mkdir(parents=True, exist_ok=True)
        path = self.bench.config_path / filename
        before, after = self._split_custom_config(path)
        loads = "".join(f"loadmodule {module}\n" for module in modules)
        block = f'{self.block_start}\nport {port}\nbind 127.0.0.1\nsave ""\n{loads}{self.block_end}\n'
        path.write_text(before + block + after)

    @staticmethod
    def _split_custom_config(path: Path) -> tuple[str, str]:
        """The lines before and after Pilot's block. A file without the block keeps all but Pilot's directives."""
        if not path.exists():
            return "", ""
        text = path.read_text()
        before, start, rest = text.partition(RedisManager.block_start)
        if not start:
            return "", "".join(line for line in text.splitlines(keepends=True) if not RedisManager.pilot_directive.match(line))
        _, end, after = rest.partition(RedisManager.block_end)
        if not end:
            raise ConfigError(f"{path} has no '{RedisManager.block_end}' line. Restore it or delete the file.")
        return before, after.removeprefix("\n")


class RediSearchModule:
    """The RediSearch module the cache Redis loads, for the search of apps such as Helpdesk."""

    # Published by .github/workflows/redisearch.yml, one file per machine.
    registry = "https://ghcr.io"
    package = "frappe/pilot/redisearch"
    machines: ClassVar[tuple[str, ...]] = ("x86_64", "aarch64")
    # The workflow builds RediSearch v2.6, which loads on Redis 6.0 and later, and on Valkey.
    minimum_redis_major = 6

    def __init__(self, bench: "Bench") -> None:
        self.bench = bench

    @property
    def path(self) -> Path:
        """Where the bench keeps the module: a folder that workloads cannot write."""
        return self.bench.config_path / "redis-modules" / "redisearch.so"

    @property
    def is_supported(self) -> bool:
        """Whether a build exists for this host and its Redis can load it."""
        if not HostPlatform().is_linux or platform.machine() not in self.machines:
            return False
        major = RedisManager.installed_version().partition(".")[0]
        return major.isdigit() and int(major) >= self.minimum_redis_major

    def install(self) -> None:
        """Download the latest module unless the bench has it."""
        if self.path.exists():
            return
        try:
            content = self.get_latest_build()
        except (OSError, ValueError) as error:
            raise BenchError(
                f"Could not download RediSearch from {self.registry}/{self.package}: {error}. "
                "To run Redis without it, set redisearch = false under [redis] in bench.toml."
            ) from error
        self.path.parent.mkdir(parents=True, exist_ok=True)
        partial = self.path.with_name(f"{self.path.name}.partial")
        partial.write_bytes(content)
        # Redis refuses a module without the execute bit.
        partial.chmod(0o755)
        partial.replace(self.path)

    def get_latest_build(self) -> bytes:
        """The module for this machine from the package's latest tag."""
        scope = f"repository:{self.package}:pull"
        token = json.loads(self._fetch(f"{self.registry}/token?scope={scope}"))["token"]
        manifest = json.loads(
            self._fetch(
                f"{self.registry}/v2/{self.package}/manifests/latest",
                token,
                accept="application/vnd.oci.image.manifest.v1+json",
            )
        )
        suffix = f"-linux-{platform.machine()}.so"
        for layer in manifest["layers"]:
            if layer.get("annotations", {}).get("org.opencontainers.image.title", "").endswith(suffix):
                return self._fetch(f"{self.registry}/v2/{self.package}/blobs/{layer['digest']}", token)
        raise ValueError(f"the latest tag has no file for {platform.machine()}")

    @staticmethod
    def _fetch(url: str, token: str = "", accept: str = "") -> bytes:
        """The body of a registry response."""
        headers = {"Authorization": f"Bearer {token}"} if token else {}
        if accept:
            headers["Accept"] = accept
        with urllib.request.urlopen(urllib.request.Request(url, headers=headers), timeout=60) as response:
            return response.read()


def wait_until_serving(port: int, timeout: float = 10.0) -> None:
    """Wait until the port listens; raise on timeout."""
    deadline = time.monotonic() + timeout
    while not LocalPort(port).is_listening:
        if time.monotonic() > deadline:
            raise BenchError(f"Redis did not start on port {port} within {timeout:.0f}s.")
        time.sleep(0.1)
