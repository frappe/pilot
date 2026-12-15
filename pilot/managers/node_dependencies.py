from __future__ import annotations

import hashlib
import json
import os
import platform
import shutil
from pathlib import Path

from pilot.core.app.node_packages import YARN
from pilot.core.bench.artifacts import BenchArtifacts


class NodeDependencies:
    """Copy reusable dependencies, reconciling changed inputs with Yarn."""

    @staticmethod
    def get_key(path: Path, *, include_dependencies: bool = True) -> str:
        """A key for the node inputs and the system."""
        system = (platform.system(), platform.machine(), *platform.libc_ver())
        digest = hashlib.sha256(json.dumps(system).encode())
        NodeDependencies.update_file_key(digest, path, include_dependencies=include_dependencies)
        for binary in (shutil.which("node"), shutil.which(YARN.bin)):
            if binary:
                file = Path(binary).resolve()
                digest.update(f"{file}:{file.stat().st_mtime_ns}:{file.stat().st_size}".encode())
        environment = {
            key: value
            for key, value in os.environ.items()
            if key == "NODE_ENV" or key.upper().startswith(("YARN_", "NPM_CONFIG_"))
        }
        digest.update(json.dumps(environment, sort_keys=True).encode())
        return digest.hexdigest()

    @staticmethod
    def update_file_key(digest, path: Path, *, include_dependencies: bool) -> None:
        """Add the input files to the digest."""
        NodeDependencies.update_project_key(digest, path, include_dependencies=include_dependencies)
        for directory in (*path.resolve().parents, Path.home()):
            for name in (".yarnrc", ".npmrc"):
                file = directory / name
                digest.update(file.read_bytes() if file.is_file() else b"missing")

    @staticmethod
    def update_project_key(digest, path: Path, *, include_dependencies: bool) -> None:
        """Hash only the files shipped with the app, independent of checkout depth."""
        files = (
            ("package.json", "yarn.lock", ".yarnrc", ".npmrc")
            if include_dependencies
            else (".yarnrc", ".npmrc")
        )
        for name in files:
            file = path / name
            digest.update(name.encode() + b"\0")
            digest.update(file.read_bytes() if file.is_file() else b"missing")

    @classmethod
    def has_matching_install(cls, path: Path, key: str) -> bool:
        """Whether node_modules was installed from these inputs."""
        stamp = path / "node_modules" / ".pilot-install-key"
        try:
            return stamp.read_text() == key and bool(cls.get_resolved_key(path))
        except (OSError, UnicodeError):
            return False

    @staticmethod
    def get_resolved_key(path: Path) -> str:
        """A key for the installed yarn packages."""
        integrity = path / "node_modules/.yarn-integrity"
        try:
            installed = json.loads(integrity.read_text())
        except (OSError, UnicodeError, json.JSONDecodeError):
            return ""
        if not isinstance(installed, dict):
            return ""
        fields = ("systemParams", "flags", "topLevelPatterns", "lockfileEntries")
        return json.dumps({key: installed.get(key) for key in fields}, sort_keys=True)

    @staticmethod
    def is_portable(path: Path) -> bool:
        """Whether the packages can be copied: no workspaces or install scripts."""
        package = json.loads((path / "package.json").read_text())
        if package.get("workspaces") or set(package.get("scripts", {})) & {
            "preinstall",
            "install",
            "postinstall",
            "prepare",
        }:
            return False
        return not any(
            str(value).startswith(("file:", "link:", "workspace:", "./", "../", "/", "~/"))
            for field in ("dependencies", "devDependencies", "optionalDependencies", "resolutions")
            for value in package.get(field, {}).values()
        )

    @classmethod
    def has_portable_inputs(cls, source: Path, destination: Path) -> bool:
        """Whether both directories have the same portable inputs."""
        if not all(
            (path / file).is_file()
            for path in (source, destination)
            for file in ("package.json", "yarn.lock")
        ):
            return False
        if not all(cls.is_portable(path) for path in (source, destination)):
            return False
        return True

    @classmethod
    def copy(cls, source: Path, destination: Path) -> bool:
        """Copy the node packages; return whether that worked."""
        from pilot.managers.node_cache import NodeDependencyCache

        if not cls.has_portable_inputs(source, destination):
            return False
        modules = source / "node_modules"
        if modules.is_symlink() or not NodeDependencyCache.has_internal_links(modules, modules):
            return False
        source_key, target_key = cls.get_key(source), cls.get_key(destination)
        if not cls.has_matching_install(source, source_key):
            return False
        if cls.get_key(source, include_dependencies=False) != cls.get_key(
            destination, include_dependencies=False
        ):
            return False
        BenchArtifacts.copy_directory(source / "node_modules", destination / "node_modules")
        if source_key != target_key:
            (destination / "node_modules/.pilot-install-key").write_text("")
        return True
