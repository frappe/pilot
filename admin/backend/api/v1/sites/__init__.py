from quart import Blueprint

sites_bp = Blueprint("sites", __name__)


from admin.backend.api.v1.sites import (  # noqa: E402
    apps,
    backups,
    central,
    configuration,
    console,
    core,
    domains,
    frappe_cloud,
    monitoring,
    restore,
    storage,
    uploads,
    uptime,
    vpn_access,
)

__all__ = [
    "apps",
    "backups",
    "central",
    "configuration",
    "console",
    "core",
    "domains",
    "frappe_cloud",
    "monitoring",
    "restore",
    "sites_bp",
    "storage",
    "uploads",
    "uptime",
    "vpn_access",
]
