from __future__ import annotations

import json
import os
import secrets
import urllib.request
from typing import TYPE_CHECKING, Any

from pilot.integrations.central.client import CentralClientError

if TYPE_CHECKING:
    from collections.abc import Callable

    from pilot.config.bench import BenchConfig
    from pilot.core.bench import Bench
    from pilot.core.bench.config_patch import ConfigPatch

METADATA_BASE = "http://169.254.169.254/latest"
TOKEN_TTL_SECONDS = 21600
# Past Frappe's one-minute site config cache, with room for a request that reconnects.
RETIRE_DATABASE_USERS_AFTER = 120
REQUIRED_KEYS = ("central_endpoint", "central_auth_token", "jwks_url", "jwks_audience_id")
# The cloud caps each metadata value at 1 KiB, so each config file has its own attribute.
CONFIG_ATTRIBUTES = {
    "common_config": "pilot-common-config",
    "bench_config": "pilot-config",
    "common_site_config": "pilot-common-site-config",
}


def attribute_name() -> str:
    """The metadata attribute that holds the Central settings."""
    return os.environ.get("PILOT_METADATA_KEY", "pilot-central")


def _parse_object(raw: str, source: str) -> dict[str, Any]:
    """The JSON object; raise when it is not one."""
    try:
        payload = json.loads(raw)
    except ValueError as exc:
        raise CentralClientError(f"{source} is not JSON: {exc}") from exc
    if not isinstance(payload, dict):
        raise CentralClientError(f"{source} is not a JSON object.")
    return payload


def _parse_credentials(raw: str, name: str) -> dict[str, Any]:
    """Anything rejected here is a provisioning bug, not a host still waiting."""
    from pilot.internal.validators import validate_external_url

    source = f"Instance metadata '{name}'"
    payload = _parse_object(raw, source)

    if missing := [key for key in REQUIRED_KEYS if not payload.get(key)]:
        raise CentralClientError(f"{source} is missing: {', '.join(missing)}")

    credentials: dict[str, Any] = {key: str(payload[key]) for key in REQUIRED_KEYS}
    if error := validate_external_url(credentials["central_endpoint"], "central_endpoint"):
        raise CentralClientError(f"{source}: {error}")

    initial_jwks_cache = payload.get("initial_jwks_cache")
    if initial_jwks_cache is not None:
        if not isinstance(initial_jwks_cache, dict):
            raise CentralClientError(f"{source}: initial_jwks_cache is not a JSON object.")
        credentials["initial_jwks_cache"] = initial_jwks_cache

    return credentials


class InstanceMetadata:
    """The cloud metadata service, which owns this host's Central credential."""

    def __init__(self, base_url: str = METADATA_BASE, timeout: float = 2.0) -> None:
        self.base_url = base_url.rstrip("/")
        self.timeout = timeout

    def get_credentials(self) -> dict[str, Any] | None:
        """The staged credential, or None until the cloud writes it. Malformed raises."""
        name = attribute_name()
        raw = self.get_attribute(name)
        if not raw:
            return None

        return _parse_credentials(raw, name)

    def get_config_patch(self) -> ConfigPatch:
        """The config patches staged for bootstrap. A malformed attribute raises."""
        from pilot.core.bench.config_patch import ConfigPatch

        patches = {}
        for target, name in CONFIG_ATTRIBUTES.items():
            if raw := self.get_attribute(name):
                patches[target] = _parse_object(raw, f"Instance metadata '{name}'")
        return ConfigPatch(**patches)

    def get_attribute(self, name: str) -> str | None:
        """A metadata attribute, or None when it cannot be read."""
        token = self._token()
        if not token:
            return None

        return self._read(
            f"{self.base_url}/meta-data/attributes/{name}",
            {"X-metadata-token": token},
        )

    def _token(self) -> str | None:
        """A metadata session token, or None."""
        return self._read(
            f"{self.base_url}/api/token",
            {"X-metadata-token-ttl-seconds": str(TOKEN_TTL_SECONDS)},
            method="PUT",
        )

    def _read(self, url: str, headers: dict[str, str], method: str = "GET") -> str | None:
        """The response body, or None when the request fails."""
        request = urllib.request.Request(url, headers=headers, method=method)
        try:
            with urllib.request.urlopen(request, timeout=self.timeout) as response:
                return response.read().decode().strip() or None
        except (OSError, ValueError):
            return None


def apply_central_config(
    bench: "Bench",
    metadata: InstanceMetadata | None = None,
    on_credentials: Callable[[dict[str, Any]], None] | None = None,
) -> bool:
    """Mark this host bootstrapped and save its JWKS issuer. False means retry later.

    ``on_credentials`` runs before the host reads as bootstrapped, so work the first
    remote token needs, such as storing the issuer's keys, is already done.
    """
    if not bench.config.central.is_awaiting_bootstrap:
        return False

    metadata = metadata or InstanceMetadata()
    credentials = metadata.get_credentials()
    if credentials is None:
        return False

    config_patch = metadata.get_config_patch()
    if "central" in config_patch.common_config:
        raise CentralClientError("Instance metadata 'pilot-common-config' must not change central settings.")

    from pilot.config.common import CommonConfig
    from pilot.core.bench import Bench
    from pilot.internal.atomic_file import exclusive_file_lock

    # The boot unit and every Admin watcher race to here. Only the first may change
    # credentials: a later one would sign out users of a host already in service.
    with exclusive_file_lock(bench.path.parent / "central-bootstrap"):
        if not CommonConfig.read(bench.path.parent).central.is_awaiting_bootstrap:
            return False  # another process got there first

        if on_credentials is not None:
            on_credentials(credentials)

        config_patch.apply(bench)
        # Read again: the patch can change the admin settings the site token config uses.
        configured = Bench(bench.path)
        issue_missing_admin_tokens(configured)
        rotate_image_passwords(configured)
        for site in configured.sites():
            # Frappe signs links with `secret`, falling back to the encryption key.
            site.config_file.set_values({"secret": secrets.token_urlsafe(32)})

        # Every field written here is host-shared, so the whole write goes through
        # the shared file's own lock. Going via BenchConfig would read that file
        # before locking it and write the snapshot back, losing a concurrent edit.
        with CommonConfig.open(bench.path.parent) as common:
            if not common.central.is_awaiting_bootstrap:
                return False  # changed by a writer outside this lock
            common.central.bootstrapped = True
            common.jwks_url = credentials["jwks_url"]
            common.jwks_audience = credentials["jwks_audience_id"]

    _mark_bootstrapped(bench.config, credentials)
    return True


def issue_missing_admin_tokens(bench: "Bench") -> None:
    """Give the bench a JWT secret and each site a Pilot token when the image left none."""
    from admin.backend.internal.session import Session
    from pilot.core.site.provisioning import SiteProvisioner

    Session(bench).ensure_jwt_secret()
    for site in bench.sites():
        config = json.loads((site.path / "site_config.json").read_text())
        if "pilot_auth_token" not in config:
            SiteProvisioner(bench, site.config.name, [], None).write_pilot_communication_config(site)


def rotate_image_passwords(bench: "Bench") -> None:
    """Give the host its own database root, site database, Pilot admin and site Administrator
    passwords, in place of the ones every machine from the same image starts with."""
    from pilot.config.bench import BenchConfig
    from pilot.core.site.commands import SiteCommands
    from pilot.internal.password_hash import hash_password
    from pilot.internal.patch_state import mark_applied
    from pilot.managers.database.mariadb import MariaDBManager
    from pilot.patches.rotate_image_secrets import PATCH_NAME

    owns_mariadb = bench.config.db_type == "mariadb" and not bench.config.mariadb.existing
    if owns_mariadb:
        MariaDBManager(bench.config.mariadb).rotate_root_password(bench.path.parent)
    # Raw, so the shared config read with it is not written back over the root password.
    with BenchConfig.open(bench.path, mode="raw") as data:
        data.setdefault("admin", {})["password"] = hash_password(secrets.token_urlsafe(24))
    for site in bench.sites():
        if owns_mariadb:
            site.rotate_database_user()
        SiteCommands(site).set_admin_password(secrets.token_urlsafe(24))
    if owns_mariadb:
        retire_image_database_users_later(bench)
    # Bootstrap rotates them too, so a later update must not rotate them again.
    mark_applied(bench.path, PATCH_NAME)


def retire_image_database_users_later(bench: "Bench") -> None:
    """Drop the site database users rotate_image_passwords replaced, from a transient systemd
    timer, once Frappe web workers have dropped the site config they cache for a minute."""
    from pilot.core.server import Server
    from pilot.internal.command import run_command
    from pilot.managers.environment import AdminEnvManager
    from pilot.managers.systemd_user import systemctl_env

    root = Server().root
    run_command(
        [
            "systemd-run",
            "--user",
            "--quiet",
            "--collect",
            f"--on-active={RETIRE_DATABASE_USERS_AFTER}",
            f"--working-directory={root}",
            f"--setenv=PYTHONPATH={root}",
            str(AdminEnvManager(root).python),
            "-m",
            "pilot.integrations.central.retire_database_users",
            str(bench.path),
        ],
        env=systemctl_env(),
    )


def _mark_bootstrapped(config: "BenchConfig", credentials: dict[str, Any]) -> None:
    """Bring the config already in memory up to date with what was just saved."""
    config.central.bootstrapped = True
    config.admin.jwks_url = credentials["jwks_url"]
    config.admin.jwks_audience = credentials["jwks_audience_id"]
