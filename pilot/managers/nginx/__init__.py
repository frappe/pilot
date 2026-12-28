from __future__ import annotations

import importlib.util
import logging
import os
import pwd
import re
import sys
from collections.abc import Iterator
from contextlib import contextmanager
from fnmatch import fnmatch
from pathlib import Path
from types import SimpleNamespace
from typing import TYPE_CHECKING, Any

from pilot.config.common import CommonConfig
from pilot.config.proxy import CLOUDFLARE_NETWORKS
from pilot.config.waf import parse_nginx_size
from pilot.exceptions import CommandError
from pilot.internal.atomic_file import exclusive_file_lock, replace_private_text_locked
from pilot.internal.command import run_command
from pilot.internal.template import Template
from pilot.managers.gunicorn import GunicornManager
from pilot.managers.nginx.site_access import AdminAccessMap, SiteAccessMap
from pilot.managers.nginx.waf_render import ModSecurityRenderer
from pilot.managers.packages import get_package_manager
from pilot.managers.platform import HostPlatform, Privileges, SystemService
from pilot.managers.python_assets import previous_bundles_root
from pilot.managers.sudoers import has_passwordless_sudo_for, install_sudoers_grant, stage_and_copy
from pilot.managers.waf import WafManager

if TYPE_CHECKING:
    from pilot.config import HostnameAlias, SiteConfig
    from pilot.core.bench import Bench


_TEMPLATES = Path(__file__).parent / "templates"
UPLOAD_MAX_BODY_SIZE = "1024m"
# Seconds nginx waits for an upstream to answer; site requests wait longer when gunicorn does.
PROXY_READ_TIMEOUT = 120
_ERROR_PAGE_TEMPLATE = Template.from_path(_TEMPLATES / "error_page.html.template")


# Cloud hostnames are anchored to the VM's zone, so customer domains do not match.
CLOUD_ADMIN_PREFIX = "vm-"
CLOUD_SITE_PREFIX = "site-"


def _admin_static_dir() -> Path:
    """The Admin static files directory."""
    spec = importlib.util.find_spec("admin.backend")
    if spec is None or spec.submodule_search_locations is None:
        raise ModuleNotFoundError("admin.backend")
    return Path(spec.submodule_search_locations[0]) / "static"


# Custom pages for nginx-generated errors (downed upstream, missing static
# file). App responses pass through unchanged - proxy_intercept_errors is off.
ERROR_PAGES = {
    403: ("Access blocked", "Your network doesn't have access to this server."),
    404: ("Page not found", "The page you're looking for doesn't exist."),
    502: (
        "Temporarily unavailable",
        "The server is starting or not responding. This page retries every few seconds.",
    ),
    503: (
        "Service unavailable",
        "The service is temporarily unavailable. Please try again shortly.",
    ),
}

VPN_PAGE = ("Connect to the VPN to open this page", "Turn on the VPN, then try again.")

# Where the VPN client hands the traffic of the tunnel to nginx, with the PROXY protocol. Only processes on
# this host can connect here.
TUNNEL_LISTEN = SimpleNamespace(http="127.0.0.1:17080", https="127.0.0.1:17443")

LETSENCRYPT_LIVE = Path("/etc/letsencrypt/live")


def _shared_nginx_dir() -> Path:
    """Host-wide nginx artifacts the bench user owns, globbed in by 00-pilot.conf."""
    from pilot.core.server import Server

    return Server().root / "system" / "nginx"


def vm_hostname_pattern(pattern: str) -> str:
    """Convert a VM hostname glob to an nginx regex server name."""
    regex = re.escape(pattern).replace(r"\*", "[a-z0-9-]+")
    return f"~^{regex}$"


def render_error_html(code: int, title: str, message: str) -> str:
    """An nginx error page."""
    return _ERROR_PAGE_TEMPLATE.render(code=code, title=title, message=message)


def live_cert_path(domain: str) -> Path:
    """The live certificate file of a domain."""
    return LETSENCRYPT_LIVE / domain / "fullchain.pem"


def live_key_path(domain: str) -> Path:
    """The live key file of a domain."""
    return LETSENCRYPT_LIVE / domain / "privkey.pem"


def cert_files_exist(domain: str) -> bool:
    """Ensure a missing sudo grant does not take the whole bench to http."""
    # /etc/letsencrypt/live is root-only (0700), so stat with privilege.
    command = ["test", "-f", str(live_cert_path(domain)), "-a", "-f", str(live_key_path(domain))]
    try:
        run_command(Privileges.get_command(command))
    except CommandError:
        return False
    return True


class NginxConfigRenderer:
    """Build nginx template context for a bench."""

    bench_template = Template.from_path(_TEMPLATES / "bench.conf.template")
    server_template = Template.from_path(_TEMPLATES / "server.conf.template")
    recovery_template = Template.from_path(_TEMPLATES / "recovery.conf.template")
    gzip_template = Template.from_path(_TEMPLATES / "gzip.conf.template")
    vpn_required_template = Template.from_path(_TEMPLATES / "vpn_required.conf.template")
    embed_template = Template.from_path(_TEMPLATES / "embed.conf.template")
    asset_locations_template = Template.from_path(_TEMPLATES / "asset_locations.conf.template")
    asset_snapshot_rule_template = Template.from_path(_TEMPLATES / "asset_snapshot_rule.conf.template")
    cors_paths = ("/api/v1/health", "/api/v1/bootstrap", "/api/v1/setup/actions/finish")

    def __init__(self, bench: "Bench") -> None:
        self.bench = bench
        self._proxy_servers_cache: list[str] | None = None

    @property
    def web_read_timeout(self) -> int:
        """Seconds nginx waits for a web worker: no less than the worker's own timeout."""
        return max(self.bench.config.gunicorn.timeout, PROXY_READ_TIMEOUT)

    def generate_bench_config(self, sites: list[tuple["SiteConfig", list[str]]], admin_ssl: bool) -> str:
        """Render the per-bench config from each site's serviceable TLS domains."""
        vhosts = [vhost for site, tls_domains in sites for vhost in self._site_vhosts(site, tls_domains)]
        if self.bench.config.admin.domain:
            vhosts.append(self._admin_vhost(admin_ssl))

        if self.bench.config.vpn.wireguard:
            vhosts += [self._tunnel_vhost(vhost) for vhost in vhosts]
        aliases = self._cloud_aliases(sites, admin_ssl)
        access_maps = self.render_access_maps([site for site, _ in sites])
        return self.bench_template.render(**self._bench_context(vhosts, aliases, access_maps))

    def render_access_maps(self, sites: list["SiteConfig"]) -> str:
        """The nginx maps for the sites with VPN rules, and for the Admin when only the VPN opens it."""
        maps = [SiteAccessMap(site.name, site.access).render() for site in sites if site.access.is_restricted]
        if self.bench.config.admin.is_vpn_only:
            maps.append(AdminAccessMap(self.bench.config.name).render())
        return "\n".join(maps)

    def _site_access(self, site: "SiteConfig") -> str:
        """The nginx value that says who can open a request to the site."""
        return SiteAccessMap(site.name, site.access).variable if site.access.is_restricted else "public"

    @property
    def _admin_access(self) -> str:
        """The nginx value that says who can open a request to the Admin."""
        config = self.bench.config
        return AdminAccessMap(config.name).variable if config.admin.is_vpn_only else "public"

    def _is_vpn_checked(self, access: str) -> bool:
        """Whether a server block looks up if the client is on the VPN."""
        return self.bench.config.vpn.is_enabled or access != "public"

    @staticmethod
    def _tunnel_vhost(vhost: SimpleNamespace) -> SimpleNamespace:
        """The same server block for the devices that arrive through the WireGuard tunnel. The tunnel
        checks each device, and nothing sits between it and nginx."""
        changes = {
            "is_tunnel": True,
            "access": "vpn",
            "is_vpn_checked": False,
            "trusted_proxy": False,
            "forwarded_for": "$pilot_client_addr",
            "public_scheme": "$scheme",
        }
        return SimpleNamespace(**{**vars(vhost), **changes})

    def _cloud_aliases(
        self, sites: list[tuple["SiteConfig", list[str]]], admin_ssl: bool
    ) -> list[SimpleNamespace]:
        """Build permanent, HTTP-only aliases for a Central-managed VM."""
        central = self.bench.config.central
        if not central.enabled:
            return []

        aliases = []
        # nginx tries regex server names in order, so the pattern with the most literal text wins.
        for mapping in sorted(
            central.hostname_aliases, key=lambda alias: len(alias.pattern.replace("*", "")), reverse=True
        ):
            if mapping.type == "admin":
                alias = self._admin_alias(mapping, admin_ssl)
            elif mapping.type == "site":
                alias = self._site_alias(mapping, sites)
            else:
                alias = None
            if alias:
                aliases.append(alias)
        return aliases

    def _admin_alias(self, mapping: "HostnameAlias", admin_ssl: bool) -> SimpleNamespace | None:
        """The server block for an Admin alias, or None."""
        admin = self.bench.config.admin
        if not admin.domain or admin.domain != mapping.target:
            return None

        # Redirect to the scheme nginx is actually serving.
        scheme = "https" if admin_ssl else "http"
        return SimpleNamespace(
            server_name=vm_hostname_pattern(mapping.pattern),
            pending=False,
            redirect=f"{scheme}://{mapping.target}" if mapping.redirect else "",
            access=self._admin_access,
            is_vpn_checked=self._is_vpn_checked(self._admin_access),
            proxy_pass=f"http://127.0.0.1:{admin.internal_port}",
            read_timeout=PROXY_READ_TIMEOUT,
            site="",
        )

    def _site_alias(
        self, mapping: "HostnameAlias", sites: list[tuple["SiteConfig", list[str]]]
    ) -> SimpleNamespace | None:
        """The server block for a site alias."""
        entry = next((entry for entry in sites if entry[0].name == mapping.target), None)
        if entry is None:
            return SimpleNamespace(
                server_name=vm_hostname_pattern(mapping.pattern),
                pending=True,
                access="public",
                is_vpn_checked=False,
            )

        site, tls_domains = entry
        # Redirect to the domain the site calls home, on the scheme clients reach it with.
        target = site.primary
        if site.configured_route_for(target):
            scheme = site.route_for(target).public_scheme
        else:
            scheme = "https" if target in tls_domains else "http"
        return SimpleNamespace(
            server_name=vm_hostname_pattern(mapping.pattern),
            pending=False,
            # Only the main domain checks the VPN rules of a site.
            redirect=f"{scheme}://{target}" if mapping.redirect or site.access.is_restricted else "",
            access="public",
            is_vpn_checked=self._is_vpn_checked("public"),
            proxy_pass=f"http://bench-{self.bench.config.name}",
            read_timeout=self.web_read_timeout,
            site=site.name,
            public_root=f"{self.bench.path}/sites/{site.name}/public",
        )

    def generate_server_config(self, error_dir: Path) -> str:
        """The host-wide catch-all vhost, shared by every bench on the box."""
        nginx = self.bench.config.nginx
        return self.server_template.render(
            http_port=nginx.http_port,
            https_port=nginx.https_port,
            error_dir=error_dir,
            error_codes=list(ERROR_PAGES),
            cloudflare_networks=CLOUDFLARE_NETWORKS if self.bench.config.proxy.cloudflare else (),
            vpn_addresses=self.bench.config.vpn.addresses,
            tunnel=TUNNEL_LISTEN if self.bench.config.vpn.wireguard else None,
        )

    def get_asset_locations(self) -> list[tuple[str, Path, Path]]:
        """The URL prefix, the real folder and the prefix nginx does not check, for each app's public
        folder and for each link directly in it. A link that leaves its app gets no entry, so nginx
        does not serve it."""
        bench_root = Path(os.path.realpath(self.bench.path))
        locations = []
        for app in self.bench.apps():
            app_root = Path(os.path.realpath(app.path))
            public = app_root / app.module_name / "public"
            if not public.is_dir():
                continue
            unchecked = bench_root if app_root.is_relative_to(bench_root) else app_root
            url = f"/assets/{app.module_name}/"
            locations.append((url, public, unchecked))
            for link in sorted(entry for entry in public.iterdir() if entry.is_symlink()):
                target = Path(os.path.realpath(link))
                if target.is_dir() and target.is_relative_to(app_root):
                    locations.append((f"{url}{link.name}/", target, unchecked))
        return locations

    @property
    def is_refusing_symlinks(self) -> bool:
        """Only a sandboxed workload gains from a link in sites/: one without the sandbox already reads
        everything the bench user can. So a bench without it keeps links, such as a storage folder."""
        return self.bench.is_workload_sandboxed

    @property
    def asset_snapshot_rule(self) -> str:
        """Serve a protected URL before nginx opens its live file."""
        return self.asset_snapshot_rule_template.render(building_root=previous_bundles_root(self.bench) / "building")

    def render_asset_locations(self) -> str:
        return self.asset_locations_template.render(
            locations=self.get_asset_locations(),
            snapshot_rule=self.asset_snapshot_rule,
            refuse_symlinks=self.is_refusing_symlinks,
        )

    def get_proxy_servers(self) -> list[str]:
        """Edge-proxy IPs in front of this bench, if any; looked up once."""
        if self._proxy_servers_cache is None:
            from pilot.core.adapters.domain_provider import DomainRouteProvider

            self._proxy_servers_cache = DomainRouteProvider.proxy_servers()
        return self._proxy_servers_cache

    def _is_waf_active(self) -> bool:
        """Whether the enabled WAF module and CRS are installed."""
        return self.bench.config.waf.enabled and WafManager.is_installed()

    def _site_vhosts(self, site: "SiteConfig", tls_domains: list[str]) -> list[SimpleNamespace]:
        """Split a site's vhosts by where TLS terminates."""
        vhosts = []
        groups: dict[tuple[bool, str, str], list[str]] = {}
        for domain in site.all_domains:
            route = site.configured_route_for(domain)
            ssl = domain in tls_domains
            client_ip_source = (
                route.client_ip_source
                if route
                else (
                    "proxy_protocol_v2"
                    if ssl and self.bench.config.proxy.protocol_v2
                    else "x_forwarded_for"
                    if self.get_proxy_servers()
                    else "direct"
                )
            )
            public_scheme = route.public_scheme if route else self._unrouted_scheme(client_ip_source)
            key = (ssl, public_scheme, client_ip_source)
            groups.setdefault(key, []).append(domain)
        for (ssl, public_scheme, client_ip_source), domains in groups.items():
            vhosts.append(self._site_vhost(site, domains, ssl, public_scheme, client_ip_source))
        return vhosts

    @staticmethod
    def _unrouted_scheme(client_ip_source: str) -> str:
        """Trust the edge's scheme only where it terminates TLS, never on PROXY-protocol passthrough.
        $pilot_scheme falls back to $scheme when the edge sends no X-Forwarded-Proto."""
        return "$pilot_scheme" if client_ip_source == "x_forwarded_for" else "$scheme"

    def _site_vhost(
        self,
        site: "SiteConfig",
        domains: list[str],
        ssl: bool,
        public_scheme: str,
        client_ip_source: str,
    ) -> SimpleNamespace:
        """The server block for a site."""
        canonical = site.primary if (len(site.all_domains) > 1 and site.primary_domain) else ""
        return SimpleNamespace(
            kind="site",
            is_tunnel=False,
            access=(access := self._site_access(site)),
            is_vpn_checked=self._is_vpn_checked(access),
            server_name=" ".join(domains),
            ssl=ssl,
            proxy_protocol=client_ip_source == "proxy_protocol_v2",
            trusted_proxy=client_ip_source != "direct",
            forwarded_for=(
                "$pilot_client_addr"
                if client_ip_source == "proxy_protocol_v2"
                else "$http_x_forwarded_for"
                if client_ip_source == "x_forwarded_for"
                else "$proxy_add_x_forwarded_for"
            ),
            public_scheme=public_scheme,
            cert=live_cert_path(self.bench.certificate_name(site)),
            key=live_key_path(self.bench.certificate_name(site)),
            name=site.name,
            public_root=f"{self.bench.path}/sites/{site.name}/public",
            canonical=canonical,
        )

    def _admin_vhost(self, ssl: bool) -> SimpleNamespace:
        """The server block for the Admin."""
        admin = self.bench.config.admin
        route = admin.route_policy
        legacy_source = (
            "proxy_protocol_v2"
            if ssl and self.bench.config.proxy.protocol_v2
            else "x_forwarded_for"
            if self.get_proxy_servers()
            else "direct"
        )
        client_ip_source = route.client_ip_source if admin.route else legacy_source
        return SimpleNamespace(
            kind="admin",
            is_tunnel=False,
            access=self._admin_access,
            is_vpn_checked=self._is_vpn_checked(self._admin_access),
            server_name=admin.domain,
            ssl=ssl,
            proxy_protocol=client_ip_source == "proxy_protocol_v2",
            trusted_proxy=client_ip_source != "direct",
            forwarded_for=(
                "$pilot_client_addr"
                if client_ip_source == "proxy_protocol_v2"
                else "$http_x_forwarded_for"
                if client_ip_source == "x_forwarded_for"
                else "$proxy_add_x_forwarded_for"
            ),
            public_scheme=route.public_scheme if admin.route else self._unrouted_scheme(client_ip_source),
            cert=live_cert_path(admin.domain),
            key=live_key_path(admin.domain),
            port=admin.internal_port,
        )

    def _bench_context(
        self,
        vhosts: list[SimpleNamespace],
        aliases: list[SimpleNamespace] | None = None,
        access_maps: str = "",
    ) -> dict[str, Any]:
        """The template context for the bench config."""
        config = self.bench.config
        nginx = config.nginx
        error_dir = self.bench.config_path / "nginx" / "error_pages"
        return {
            "upstream_name": config.name,
            "upstream_server": GunicornManager(self.bench).upstream_server,
            "web_read_timeout": self.web_read_timeout,
            "http_port": nginx.http_port,
            "https_port": nginx.https_port,
            "client_max_body_size": nginx.client_max_body_size,
            # Backup uploads come in chunks of up to 256 MB, so their locations take at least 1 GB.
            "upload_max_body_size": max(
                nginx.client_max_body_size, UPLOAD_MAX_BODY_SIZE, key=parse_nginx_size
            ),
            "realtime_socket": (socket := self.bench.realtime_socket_path),
            "realtime_port": self.bench.realtime_port,
            "socketio_upstream": (
                f"http://realtime-{config.name}" if socket else f"http://127.0.0.1:{self.bench.realtime_port}"
            ),
            "sites_root": f"{self.bench.path}/sites",
            "bench_root": str(self.bench.path),
            "refuse_symlinks": self.is_refusing_symlinks,
            "asset_locations": self.render_asset_locations(),
            "asset_snapshot_rule": self.asset_snapshot_rule,
            "previous_bundles_root": previous_bundles_root(self.bench),
            "logs_path": str(self.bench.logs_path),
            "acme_root": config.letsencrypt.webroot_path,
            "error_dir": error_dir,
            "startup_recovery": self.recovery_template.render(error_dir=error_dir),
            "vpn_required": self.vpn_required_template.render(error_dir=error_dir),
            "access_maps": access_maps,
            "tunnel": TUNNEL_LISTEN,
            "gzip_settings": self.gzip_template.render(),
            "error_codes": list(ERROR_PAGES),
            "proxy_servers": self.get_proxy_servers(),
            "cloudflare_networks": CLOUDFLARE_NETWORKS if config.proxy.cloudflare else (),
            "proxy_gate_variable": "$bench_" + re.sub(r"[^a-zA-Z0-9_]", "_", config.name) + "_from_proxy",
            # A serving alias trusts the edge scheme only from a known proxy, so it needs the gate too.
            "proxy_gate_enabled": any(vhost.trusted_proxy for vhost in vhosts)
            or bool(aliases and self.get_proxy_servers()),
            "firewall": config.firewall,
            "waf_active": self._is_waf_active(),
            "waf_rules_file": self.bench.config_path / "modsecurity" / "main.conf",
            "cors_paths": self.cors_paths,
            "admin_static": _admin_static_dir(),
            "render_site_embed": self.render_site_embed,
            "vhosts": vhosts,
            "aliases": aliases or [],
        }

    def render_site_embed(self, public_scheme: str) -> str:
        """The locations that serve the admin pages a site embeds, for clients on this scheme."""
        return self.embed_template.render(
            admin_static=_admin_static_dir(),
            admin_port=self.bench.config.admin.internal_port,
            is_vpn_only=self.bench.config.admin.is_vpn_only,
            public_scheme=public_scheme,
        )


class NginxManager:
    """Installs, configures, and reloads nginx for a bench, via NginxConfigRenderer."""

    nginx_conf = Path("/etc/nginx/nginx.conf")
    # Debian loads dynamic modules from modules-enabled, Fedora from /usr/share/nginx/modules.
    module_dirs = (Path("/etc/nginx/modules-enabled"), Path("/usr/share/nginx/modules"))

    pilot_include = Path("/etc/nginx/conf.d/00-pilot.conf")
    user_directive = re.compile(r"^[ \t]*user[ \t]+[^;\n]+;", re.MULTILINE)
    shared_error_dir = Path("/usr/share/nginx/bench-error-pages")
    startup_page_template = Template.from_path(_TEMPLATES / "startup_page.html.template")

    def __init__(self, bench: "Bench") -> None:
        self.bench = bench
        self._renderer = NginxConfigRenderer(bench)
        self._modsec = ModSecurityRenderer(bench)
        # (content before, content written) of each config file, until `nginx -t` accepts the set.
        self._unvalidated: dict[Path, tuple[str | None, str]] = {}
        self._unvalidated_privileged: dict[Path, str | None] = {}

    def is_installed(self) -> bool:
        """Whether nginx is installed."""
        return HostPlatform().get_executable_path("nginx") is not None

    def install(self) -> None:
        """Install nginx if it is missing."""
        if not self.is_installed():
            get_package_manager().install("nginx")

    def setup_sudoers(self):
        """Install the passwordless sudo grant needed for reloads."""
        if self.has_passwordless_sudo:
            return
        bench_user = pwd.getpwuid(self.bench.path.stat().st_uid).pw_name
        systemctl = HostPlatform().get_executable_path("systemctl") or "/bin/systemctl"
        nginx = HostPlatform().get_executable_path("nginx") or "/usr/sbin/nginx"
        install_sudoers_grant(
            self.bench.config_path / "nginx",
            bench_user,
            "nginx",
            [
                f"{nginx} -t",
                f"{systemctl} start nginx",
                f"{systemctl} stop nginx",
                f"{systemctl} reload nginx",
                f"{systemctl} enable nginx",
            ],
        )

    @property
    def has_passwordless_sudo(self) -> bool:
        """Whether the nginx sudoers grant is active."""
        nginx = HostPlatform().get_executable_path("nginx") or "/usr/sbin/nginx"
        return has_passwordless_sudo_for([nginx, "-t"])

    def generate_config(self, ssl_ready: bool = False) -> None:
        """Write the bench nginx config and error pages."""
        nginx_dir = self.bench.config_path / "nginx"
        nginx_dir.mkdir(parents=True, exist_ok=True)
        self._write_error_pages(nginx_dir)
        self._write_waf_files()
        # Sites choose TLS per domain; admin.tls only controls the admin vhost.
        sites = [
            (site.config, self.serviceable_tls_domains(site.config, ssl_ready)) for site in self.bench.sites()
        ]
        admin_ssl = self.bench.config.admin.tls and ssl_ready and self.has_admin_cert
        self._write_config_file(
            nginx_dir / "include.conf", self._renderer.generate_bench_config(sites, admin_ssl)
        )

    @contextmanager
    def config_lock(self) -> Iterator[None]:
        """Serialize nginx config changes across benches, from the first write to the reload.
        Every bench shares one nginx, so `nginx -t` must not see another bench's untested files."""
        from pilot.core.server import Server

        Server().benches_dir.mkdir(parents=True, exist_ok=True)
        with exclusive_file_lock(Server().benches_dir / "nginx"):
            yield

    @contextmanager
    def _render_lock(self) -> Iterator[None]:
        """Hold the config lock while rendering."""
        # The domain provider is a subprocess, so ask it before every bench waits on the lock.
        # Removing a bench's routes renders nothing, so it never depends on the provider.
        self._renderer.get_proxy_servers()
        with self.config_lock():
            # The proxy switch and the VPN are host-wide and may have changed since this bench was read.
            common = CommonConfig.read(self.bench.path.parent)
            self.bench.config.proxy, self.bench.config.vpn = common.proxy, common.vpn
            yield

    def write_config(self, ssl_ready: bool = False) -> None:
        """Write this bench's config without a reload; the next reload tests it."""
        with self._render_lock():
            self.generate_config(ssl_ready=ssl_ready)

    def apply_config(self, ssl_ready: bool = True) -> None:
        """Write this bench's config, test it and reload nginx, or put the old files back."""
        with self._render_lock(), self._restore_on_failure():
            self.generate_config(ssl_ready=ssl_ready)
            self.install_default_server()
            self.reload()

    def publish_config(self, ssl_ready: bool = False) -> None:
        """Write this bench's config and include it in nginx, then test and reload."""
        with self._render_lock(), self._restore_on_failure():
            self.generate_config(ssl_ready=ssl_ready)
            self.install_config()

    def reload_for_site_change(self) -> None:
        """Regenerate and reload nginx after a site change on a production bench."""
        if not self.bench.config.production.enabled or not self.is_installed():
            return
        print("Updating nginx configuration...")
        sys.stdout.flush()
        self.apply_config()

    def prepare_asset_fallback(self) -> None:
        """Load the fallback before touching assets, including on benches with a config written but not reloaded."""
        if not self.bench.config.production.enabled or not self.is_installed():
            return
        current = self.include_path.read_text() if self.include_path.is_file() else ""
        if not self._has_site_blocks(current):
            return
        receipt = self.include_path.with_name(".previous-bundles-priority-loaded")
        if (
            receipt.is_file()
            and "location @previous_bundles" in current
            and self._renderer.render_asset_locations() in current
        ):
            return
        self.apply_config()
        receipt.touch()

    def reload_for_asset_change(self) -> None:
        """Write the config again when an app's assets are not in it, such as after an install or an update,
        or when the sandbox was turned on or off since nginx last got it. Asset locations are only in site
        blocks, so a config without them has nothing to update."""
        current = self.include_path.read_text() if self.include_path.is_file() else ""
        if not self._has_site_blocks(current):
            return
        is_stale = self._renderer.render_asset_locations() not in current
        if is_stale or ("disable_symlinks" in current) != self._renderer.is_refusing_symlinks:
            self.reload_for_site_change()

    @staticmethod
    def _has_site_blocks(config: str) -> bool:
        """Whether the written config serves any site's assets, in the current or the earlier form."""
        return "location @previous_bundles" in config or "location /assets {" in config

    def _write_error_pages(self, nginx_dir: Path) -> None:
        """Write the error pages."""
        error_dir = nginx_dir / "error_pages"
        error_dir.mkdir(parents=True, exist_ok=True)
        (error_dir / "starting.html").write_text(
            self.startup_page_template.render(
                title="Waiting for your site", message="Your site is being prepared."
            )
        )
        (error_dir / "reconnecting.html").write_text(
            self.startup_page_template.render(
                title="Reconnecting", message="The server is starting or recovering."
            )
        )
        for code, (title, message) in ERROR_PAGES.items():
            (error_dir / f"{code}.html").write_text(render_error_html(code, title, message))
        (error_dir / "vpn.html").write_text(render_error_html(403, *VPN_PAGE))

    def install_default_server(self) -> None:
        """Install the shared catch-all vhost and error pages. Idempotent."""
        if self.has_shared_include:
            error_dir = _shared_nginx_dir() / "error_pages"
            error_dir.mkdir(parents=True, exist_ok=True)
            for code, (title, message) in ERROR_PAGES.items():
                (error_dir / f"{code}.html").write_text(render_error_html(code, title, message))
            catchall = _shared_nginx_dir() / "00-bench-default.conf"
            self._write_config_file(catchall, self._renderer.generate_server_config(error_dir))
            return

        catchall_conf = HostPlatform.nginx_config_dir / "00-bench-default.conf"
        content = self._renderer.generate_server_config(self.shared_error_dir)
        previous = catchall_conf.read_text() if catchall_conf.exists() else None
        if content != previous:
            self._install_privileged_default_server(catchall_conf, content, previous)

        # The distro's stock default site also claims default_server on :80;
        # nginx rejects a duplicate, so drop it and let ours win.
        default_site = Path("/etc/nginx/sites-enabled/default")
        if default_site.exists() or default_site.is_symlink():
            run_command(Privileges.get_command(["rm", "-f", str(default_site)]))

    def _install_privileged_default_server(
        self, catchall_conf: Path, content: str, previous: str | None
    ) -> None:
        """Install the default server that answers unknown hosts."""
        staging = self.bench.config_path / "nginx"
        for code, (title, message) in ERROR_PAGES.items():
            staged = staging / f"_catchall_{code}.html"
            staged.write_text(render_error_html(code, title, message))
            run_command(
                Privileges.get_command(
                    [
                        "install",
                        "-D",
                        "-m",
                        "644",
                        str(staged),
                        str(self.shared_error_dir / f"{code}.html"),
                    ]
                )
            )
            staged.unlink()
        self._stage_and_copy(content, catchall_conf)
        self._unvalidated_privileged[catchall_conf] = previous

    def _write_waf_files(self) -> None:
        """Write this bench's ModSecurity rules when WAF is enabled."""
        waf = self.bench.config.waf
        if not waf.enabled:
            return
        modsec_dir = self._modsec.modsec_dir()
        modsec_dir.mkdir(parents=True, exist_ok=True)
        (self.bench.path / "logs").mkdir(exist_ok=True)
        self._write_config_file(modsec_dir / "modsecurity.conf", self._modsec.render_engine(waf))
        self._write_config_file(modsec_dir / "overrides.conf", self._modsec.render_overrides(waf))
        self._write_config_file(modsec_dir / "custom_rules.conf", self._modsec.render_custom_rules(waf))
        self._write_config_file(modsec_dir / "exclusions.conf", self._modsec.render_exclusions(waf))
        self._write_config_file(modsec_dir / "main.conf", self._modsec.render_main(modsec_dir))

    def _write_config_file(self, path: Path, content: str) -> None:
        """Write a config file and remember the old one until nginx accepts it."""
        with exclusive_file_lock(path):
            if path in self._unvalidated:
                previous = self._unvalidated[path][0]
            else:
                previous = path.read_text() if path.exists() else None
            self._unvalidated[path] = (previous, content)
            replace_private_text_locked(path, content)

    @contextmanager
    def _restore_on_failure(self) -> Iterator[None]:
        """Restore the unvalidated files when the block fails."""
        try:
            yield
        except BaseException:
            self._restore_unvalidated()
            raise

    def _restore_unvalidated(self) -> None:
        """Put back the files nginx rejected, except a file that another operation rewrote since."""
        for path, (previous, written) in self._unvalidated.items():
            with exclusive_file_lock(path):
                if (path.read_text() if path.exists() else None) != written:
                    continue
                if previous is None:
                    path.unlink(missing_ok=True)
                else:
                    replace_private_text_locked(path, previous)
        self._unvalidated.clear()
        for path, previous in self._unvalidated_privileged.items():
            if previous is None:
                run_command(Privileges.get_command(["rm", "-f", str(path)]))
            else:
                self._stage_and_copy(previous, path)
        self._unvalidated_privileged.clear()

    @property
    def config_dir(self) -> Path:
        """The nginx config directory."""
        # Path("") is truthy (no __bool__ override), so `or` alone never falls
        # back here - compare explicitly against the empty-config sentinel.
        configured = self.bench.config.nginx.config_dir
        return configured if configured != Path("") else HostPlatform.nginx_config_dir

    @property
    def include_path(self) -> Path:
        """The shared include file."""
        return self.bench.config_path / "nginx" / "include.conf"

    @property
    def has_shared_include(self) -> bool:
        """True when the installer's 00-pilot.conf already globs this bench in,
        so publishing a vhost needs no privileges at all."""
        try:
            directives = self.pilot_include.read_text()
        except OSError:
            return False
        patterns = re.findall(r"^\s*include\s+([^;]+);", directives, re.MULTILINE)
        return any(fnmatch(str(self.include_path), pattern.strip()) for pattern in patterns)

    def install_config(self) -> None:
        """Link the bench config into nginx."""
        nginx_dir = self.config_dir
        symlink_path = nginx_dir / f"{self.bench.config.name}.conf"

        # A symlink from before the shared include would load the same vhost
        # twice, so it goes either way.
        if symlink_path.exists() or symlink_path.is_symlink():
            run_command(Privileges.get_command(["unlink", str(symlink_path)]))
        if not self.has_shared_include:
            self._prune_dangling_symlinks(nginx_dir)
            run_command(Privileges.get_command(["ln", "-s", str(self.include_path), str(symlink_path)]))
        self._set_worker_user()
        if self.bench.config.waf.enabled:
            self._ensure_modsecurity_module()
        self.install_default_server()
        self._reload_or_rollback(symlink_path)

    def enable_at_boot(self) -> None:
        """A reboot must bring nginx back, or the host serves nothing.

        The distro package is disabled at install time to free port 80, so
        production setup owns the enabled state. A host installed before the
        grant carried the enable verb keeps its running nginx, and the failure
        is reported rather than ending the deploy.
        """
        if not HostPlatform().is_linux:
            return
        try:
            run_command(SystemService("nginx").get_command("enable"))
        except CommandError as error:
            logging.warning("Could not enable nginx at boot: %s", error)

    def _stage_and_copy(self, content: str, target: Path, validate: list[str] | None = None) -> None:
        """Sudo-copy content into a root-owned target via a bench-owned staging file."""
        stage_and_copy(self.bench.config_path / "nginx", content, target, validate)

    def _ensure_modsecurity_module(self) -> None:
        """Enable ModSecurity where the platform needs a load_module line."""
        if self._module_already_loaded():
            return
        module_path = WafManager.module_path()
        if module_path is None:
            return
        original = self.nginx_conf.read_text()
        self._stage_and_copy(f"load_module {module_path};\n" + original, self.nginx_conf)

    @staticmethod
    def _module_already_loaded() -> bool:
        """Whether nginx.conf already loads ModSecurity."""
        try:
            if "ngx_http_modsecurity_module" in NginxManager.nginx_conf.read_text():
                return True
        except OSError:
            return True
        for modules_dir in NginxManager.module_dirs:
            if modules_dir.is_dir() and any("modsecurity" in entry.name for entry in modules_dir.iterdir()):
                return True
        return False

    @staticmethod
    def _prune_dangling_symlinks(nginx_dir: Path) -> None:
        """A bench dropped without its own teardown leaves a dangling symlink
        here, which fails nginx -t for every bench sharing this config dir."""
        if not nginx_dir.is_dir():
            return
        for entry in nginx_dir.iterdir():
            if entry.is_symlink() and not entry.exists():
                run_command(Privileges.get_command(["unlink", str(entry)]))

    def _reload_or_rollback(self, symlink_path: Path) -> None:
        """Reload, or unpublish this bench when no config is left for it, then re-raise."""
        try:
            self.reload()
        except Exception:
            if not self.include_path.exists():
                self._unpublish(symlink_path)
            raise

    def _unpublish(self, symlink_path: Path) -> None:
        """Take this bench's vhost out of nginx's view, however it got there."""
        if self.has_shared_include:
            if self.include_path.exists():
                self.include_path.rename(self.include_path.with_name("include.conf.broken"))
        elif symlink_path.exists() or symlink_path.is_symlink():
            run_command(Privileges.get_command(["unlink", str(symlink_path)]))

    def _set_worker_user(self) -> None:
        """Run nginx workers as the bench owner. Idempotent."""
        owner = pwd.getpwuid(self.bench.path.stat().st_uid).pw_name
        directive = f"user {owner};"
        original = self.nginx_conf.read_text()
        if self.user_directive.search(original):
            updated = self.user_directive.sub(directive, original, count=1)
        else:
            updated = directive + "\n" + original
        if updated == original:
            return
        self._stage_and_copy(updated, self.nginx_conf)

    def uninstall_config(self) -> None:
        """Take this bench's vhost out of nginx and reload. Certs are kept."""
        with self.config_lock():
            self._unpublish(self.config_dir / f"{self.bench.config.name}.conf")
            self.reload()

    def reload(self) -> None:
        """Test and reload nginx; restore the old files when the test fails."""
        try:
            run_command(Privileges.get_command(["nginx", "-t"]), timeout=10)
        except CommandError:
            self._restore_unvalidated()
            raise
        self._unvalidated.clear()
        self._unvalidated_privileged.clear()
        if not HostPlatform().is_linux:
            run_command(["nginx", "-s", "reload"])
            return
        # reload needs a running nginx; a fresh install may not be started yet.
        service = SystemService("nginx")
        run_command(service.get_command("reload" if service.is_running else "start"))

    def cert_path(self, site: "SiteConfig") -> Path:
        """The site's certificate file."""
        return live_cert_path(self.bench.certificate_name(site))

    def has_cert(self, site: "SiteConfig") -> bool:
        """Whether the site has a certificate."""
        return cert_files_exist(self.bench.certificate_name(site))

    def serviceable_tls_domains(self, site: "SiteConfig", ssl_ready: bool) -> list[str]:
        """Return TLS domains covered by the current certificate."""
        from pilot.managers.letsencrypt import has_domain_coverage, is_public_domain

        domains = site.tls_domains
        if not ssl_ready or not domains or not self.has_cert(site):
            return []
        # Local names are not public SANs, so coverage is not required.
        certificate = self.cert_path(site)
        return [
            domain
            for domain in domains
            if not is_public_domain(domain) or has_domain_coverage(certificate, [domain])
        ]

    @property
    def admin_cert_path(self) -> Path:
        """The Admin certificate file."""
        return live_cert_path(self.bench.config.admin.domain)

    @property
    def has_admin_cert(self) -> bool:
        """Whether the Admin has a certificate."""
        return cert_files_exist(self.bench.config.admin.domain)
