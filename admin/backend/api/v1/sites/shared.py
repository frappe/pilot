from __future__ import annotations

import logging
from pathlib import Path

from admin.backend.api.requests import ApiRequest
from admin.backend.api.responses import error_response
from pilot.exceptions import InsufficientDiskSpaceError, TaskConflictError


def site_name(kwargs: dict) -> str:
    """The site name from the view arguments."""
    return kwargs["name"]


def site_not_found():
    """A 404 response for a missing site."""
    return error_response("site_not_found", "Site not found.", 404)


def malformed_body():
    """A 400 response for a body that is not a JSON object."""
    return error_response("malformed_body", "Request body must be a JSON object.", 400)


def invalid_fields():
    """A 422 response for invalid fields."""
    return error_response("invalid_fields", "One or more request fields are invalid.", 422)


def text_fields(data: dict, *names: str) -> dict[str, str] | None:
    """The named text fields, or None when one is not a string."""
    fields = {}
    for name in names:
        value = data.get(name, "")
        if not isinstance(value, str):
            return None
        fields[name] = value.strip()
    return fields


def database_unreachable():
    """A 503 response for a site database that does not answer."""
    return error_response("database_unreachable", "Cannot connect to the site database.", 503)


def internal_error(message: str):
    """A 500 response with the message."""
    return error_response("internal_error", message, 500)


def task_failure(error: Exception):
    """The error response for a task that could not be queued."""
    if isinstance(error, TaskConflictError):
        return error_response("task_conflict", "A conflicting task is already active.", 409)
    if isinstance(error, ValueError):
        return error_response("invalid_task", str(error), 422)
    if isinstance(error, InsufficientDiskSpaceError):
        return error_response("insufficient_disk_space", str(error), 507)

    # The caller only ever sees a generic 500, so record the cause.
    logging.exception("Could not queue task: %s", error)
    return internal_error("Could not start the requested task.")


def server_access_locked_response():
    """Refuse a site token that would reach past its site while Central locks the server, as for
    an open free trial. A bench session and a server without Central are never locked. A
    Central server that cannot read its credential waits, like one that cannot reach Central."""

    from admin.backend.middleware import is_bench_scoped
    from pilot.integrations.central.client import CentralClient, CentralClientError

    if is_bench_scoped() or not ApiRequest.get_bench().config.central.enabled:
        return None

    try:
        is_locked = CentralClient().is_server_access_locked()
    # Without Central's answer the server may be a trial, so the request waits.
    except CentralClientError:
        logging.exception("Could not read the server access lock from Central")
        return error_response("central_unavailable", "Could not check your plan. Try again in a minute.", 503)

    if is_locked:
        return error_response("upgrade_required", "Not in the free trial. Upgrade to use it.", 403)
    return None


def site_name_failure(message: str):
    """The error response for an invalid or taken site name."""
    if "already" in message or "clashes" in message:
        return error_response("site_name_conflict", "The site name is already in use.", 409)
    return error_response("invalid_site_name", message, 422)


def new_site_name_error(bench_root: Path, name: str, is_provider_required: bool = True) -> str | None:
    """Validate a new-site name before its task starts. Pass `is_provider_required=False` when the
    task asks the domain provider again, so a provider that gives no answer is not an error."""
    from pilot.config import BenchConfig
    from pilot.core.bench.directory import BenchDirectory
    from pilot.internal.hostnames import normalize_host

    sites_path = bench_root / "sites"
    if sites_path.is_symlink():
        return "Sites directory must not be a symbolic link."
    site_path = sites_path / name
    if site_path.is_symlink() or (site_path / "site_config.json").exists():
        return f"Site '{name}' already exists."

    owner = BenchDirectory.siblings_of(bench_root).get_host_owner(name)
    if owner:
        return f"'{name}' is already used by bench '{owner}' (as a site or its admin domain). All benches share one nginx, so hostnames must be unique."

    if error := _claimed_in_bench(bench_root, name):
        return error

    try:
        admin_domain = BenchConfig.read(bench_root).admin.domain
    except Exception:
        admin_domain = ""
    if admin_domain and normalize_host(name) == normalize_host(admin_domain):
        return f"Site '{name}' clashes with this bench's admin domain. An admin domain must not match a site domain."
    return _provider_site_name_error(bench_root, name, is_provider_required)


def _provider_site_name_error(bench_root: Path, name: str, is_provider_required: bool) -> str | None:
    """Check a new-site name against the domain provider's wildcards and records."""
    from pilot.core.adapters.domain_provider import DomainRouteProvider
    from pilot.core.bench import Bench
    from pilot.exceptions import DomainConflictError, DomainProviderError, DomainProviderUnavailableError
    from pilot.internal.hostnames import matches_wildcard

    patterns = DomainRouteProvider.wildcard_domains()
    if patterns and not matches_wildcard(name, patterns):
        return f"Site name must match one of this bench's wildcard domains: {', '.join(patterns)}."
    try:
        DomainRouteProvider(Bench(bench_root)).check_new_site_name(name)
    except DomainProviderUnavailableError as error:
        return str(error) if is_provider_required else None
    except (DomainConflictError, DomainProviderError) as error:
        return str(error)
    return None


def _claimed_in_bench(bench_root: Path, name: str) -> str | None:
    """Find a conflicting site claim within this bench."""
    from pilot.core.bench import Bench

    claimed_by = Bench(bench_root).site_claiming(name)
    if not claimed_by:
        return None
    return (
        f"'{name}' is already claimed by this bench's site '{claimed_by}'. "
        f"All benches share one nginx, so hostnames must be unique."
    )
