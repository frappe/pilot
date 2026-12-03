from __future__ import annotations

import json
import os
import urllib.error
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
REQUIRED_KEYS = ("central_endpoint", "central_auth_token", "jwks_url", "jwks_audience_id")
# The cloud caps each metadata value at 1 KiB, so each config file has its own attribute.
CONFIG_ATTRIBUTES = {
    "common_config": "pilot-common-config",
    "bench_config": "pilot-config",
    "common_site_config": "pilot-common-site-config",
}


class MetadataUnavailableError(CentralClientError):
    """The metadata service did not answer, so an attribute's value is unknown."""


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

    def get_object_attribute(self, name: str) -> dict[str, Any] | None:
        """A JSON object attribute, or None when the service answers that it is unset. Raises
        MetadataUnavailableError when the service does not answer, and CentralClientError when it is malformed."""
        raw = self.read_attribute(name)
        return _parse_object(raw, f"Instance metadata '{name}'") if raw else None

    def get_attribute(self, name: str) -> str | None:
        """A metadata attribute, or None when it is unset or cannot be read."""
        try:
            return self.read_attribute(name) or None
        except MetadataUnavailableError:
            return None

    def read_attribute(self, name: str) -> str:
        """A metadata attribute, empty when it is unset. Raises MetadataUnavailableError when the service does not
        answer."""
        token = self._request(
            f"{self.base_url}/api/token",
            {"X-metadata-token-ttl-seconds": str(TOKEN_TTL_SECONDS)},
            method="PUT",
        )
        if not token:
            raise MetadataUnavailableError("The metadata service returned no session token.")

        return self._request(f"{self.base_url}/meta-data/attributes/{name}", {"X-metadata-token": token})

    def _request(self, url: str, headers: dict[str, str], method: str = "GET") -> str:
        """The response body, empty for HTTP 404. Raises MetadataUnavailableError for any other failure."""
        request = urllib.request.Request(url, headers=headers, method=method)
        try:
            with urllib.request.urlopen(request, timeout=self.timeout) as response:
                return response.read().decode().strip()
        except urllib.error.HTTPError as error:
            if error.code == 404:
                return ""
            raise MetadataUnavailableError(f"The metadata service returned HTTP {error.code}.") from error
        except (OSError, ValueError) as error:
            raise MetadataUnavailableError(f"The metadata service did not answer: {error}") from error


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

    from pilot.integrations.central.database import CentralDatabaseAssignment

    # The boot unit moves the host to its database host first. The Admin's watcher must not get ahead of it.
    try:
        if CentralDatabaseAssignment(bench, metadata).is_pending:
            return False
    except MetadataUnavailableError:
        return False

    config_patch = metadata.get_config_patch()
    if "central" in config_patch.common_config:
        raise CentralClientError("Instance metadata 'pilot-common-config' must not change central settings.")

    if on_credentials is not None:
        on_credentials(credentials)

    config_patch.apply(bench)

    from pilot.config.common import CommonConfig

    # Every field written here is host-shared, so the whole write goes through
    # the shared file's own lock. Going via BenchConfig would read that file
    # before locking it and write the snapshot back, losing a concurrent edit.
    with CommonConfig.open(bench.path.parent) as common:
        if not common.central.is_awaiting_bootstrap:
            return False  # another process got there first
        common.central.bootstrapped = True
        common.jwks_url = credentials["jwks_url"]
        common.jwks_audience = credentials["jwks_audience_id"]

    _mark_bootstrapped(bench.config, credentials)
    return True


def _mark_bootstrapped(config: "BenchConfig", credentials: dict[str, Any]) -> None:
    """Bring the config already in memory up to date with what was just saved."""
    config.central.bootstrapped = True
    config.admin.jwks_url = credentials["jwks_url"]
    config.admin.jwks_audience = credentials["jwks_audience_id"]
