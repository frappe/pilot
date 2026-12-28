import contextlib
import copy
from pathlib import Path
from unittest.mock import PropertyMock, patch

import pytest

from pilot.config import BenchConfig, RoutePolicy, SiteConfig
from pilot.config.central import HostnameAlias
from pilot.core.bench import Bench
from pilot.exceptions import CommandError
from pilot.managers.nginx import (
    CLOUD_ADMIN_PREFIX,
    CLOUD_SITE_PREFIX,
    NginxConfigRenderer,
    NginxManager,
    cert_files_exist,
    vm_hostname_pattern,
)

_BASE_DATA: dict = {
    "bench": {"name": "test-bench", "python": "3.14"},
    "apps": [{"name": "frappe", "repo": "https://github.com/frappe/frappe", "branch": "version-16"}],
    "mariadb": {"root_password": "root"},
    "redis": {"cache_port": 13000, "queue_port": 11000},
}

_BASE_SITE = SiteConfig(name="site1.example.com", apps=["frappe"])
# A systemd bench with no `sandbox` setting runs in the sandbox.
_SANDBOXED_DATA: dict = {**_BASE_DATA, "production": {"enabled": True, "process_manager": "systemd"}}


def _make_bench(tmp_path: Path, data: dict) -> Bench:
    return Bench(BenchConfig._from_dict(data), tmp_path)


def _write_web_unit(bench: Bench, is_sandboxed: bool = True) -> None:
    """The web unit systemd runs; nginx reads from it whether the workload is sandboxed."""
    services = bench.config_path / "services"
    services.mkdir(parents=True, exist_ok=True)
    sandbox = "PrivateUsers=yes\n" if is_sandboxed else ""
    (services / f"{bench.config.name}-web.service").write_text(f"[Service]\nExecStart=gunicorn\n{sandbox}")


def _renderer(tmp_path: Path, data: dict | None = None, proxy_servers: list[str] | None = None):
    """Build a renderer without contacting the provider."""
    renderer = NginxConfigRenderer(_make_bench(tmp_path, data or _BASE_DATA))
    renderer._proxy_servers_cache = proxy_servers or []
    return renderer


def _site_config(tmp_path: Path, site: SiteConfig, ssl: bool = False, **kwargs) -> str:
    """The legacy `ssl` flag enables TLS for every site domain."""
    tls_domains = site.all_domains if ssl else []
    return _renderer(tmp_path, **kwargs).generate_bench_config([(site, tls_domains)], admin_ssl=False)


# --- site vhost -------------------------------------------------------------


def test_http_only_site_has_no_tls(tmp_path: Path) -> None:
    config = _site_config(tmp_path, _BASE_SITE, ssl=False)

    assert "listen 80;" in config
    assert "listen [::]:80;" in config
    assert "ssl_certificate" not in config
    assert "return 301 https://" not in config


def test_ssl_site_redirects_http_and_serves_https(tmp_path: Path) -> None:
    config = _site_config(tmp_path, _BASE_SITE, ssl=True)

    assert "listen 443 ssl http2;" in config
    assert "listen [::]:443 ssl http2;" in config
    assert "ssl_certificate" in config
    assert "ssl_certificate_key" in config
    assert "return 301 https://$host$request_uri" in config


def test_server_name_lists_all_domains(tmp_path: Path) -> None:
    site = SiteConfig(name="site1.example.com", apps=["frappe"], domains=["www.site1.example.com"])
    config = _site_config(tmp_path, site)

    assert "server_name site1.example.com www.site1.example.com;" in config


def test_no_canonical_redirect_without_explicit_primary(tmp_path: Path) -> None:
    # Without an explicit primary, site.primary falls back to the (internal) site
    # name; a 301 there would strand public traffic on an unreachable host.
    site = SiteConfig(name="site.localhost", apps=["frappe"], domains=["www.example.com"])

    assert "return 301 $scheme://" not in _site_config(tmp_path, site)


def test_canonical_redirect_with_explicit_primary(tmp_path: Path) -> None:
    site = SiteConfig(
        name="site.localhost",
        apps=["frappe"],
        domains=["www.example.com"],
        primary_domain="www.example.com",
    )
    config = _site_config(tmp_path, site)

    assert 'if ($host != "www.example.com")' in config
    assert "return 301 $scheme://www.example.com$request_uri;" in config


def test_canonical_redirect_preserves_edge_proxy_scheme(tmp_path: Path) -> None:
    site = SiteConfig(
        name="site.localhost",
        apps=["frappe"],
        domains=["www.example.com"],
        primary_domain="www.example.com",
    )
    config = _site_config(tmp_path, site, proxy_servers=["203.0.113.5"])

    assert "return 301 $pilot_scheme://www.example.com$request_uri;" in config


def test_proxy_headers_and_error_pages_present(tmp_path: Path) -> None:
    config = _site_config(tmp_path, _BASE_SITE)

    assert "X-Frappe-Site-Name" in config
    assert "X-Forwarded-Proto" in config
    assert "error_page 404 /_errors/404.html;" in config
    assert "location ^~ /_errors/ {" in config


def test_site_vhost_compresses_json_and_assets(tmp_path: Path) -> None:
    config = _site_config(tmp_path, _BASE_SITE)
    site_server = next(block for block in config.split("server {") if "location @previous_bundles" in block)

    assert "gzip on;" in site_server
    assert "gzip_proxied any;" in site_server
    assert "gzip_types application/javascript text/javascript text/css application/json image/svg+xml;" in site_server


def test_socketio_proxies_to_socketio_port(tmp_path: Path) -> None:
    data = copy.deepcopy(_BASE_DATA)
    data["bench"]["socketio_port"] = 9000
    config = _site_config(tmp_path, _BASE_SITE, data=data)

    assert "location /socket.io {" in config
    assert "proxy_pass         http://127.0.0.1:9000;" in config
    assert "proxy_set_header   Upgrade $http_upgrade;" in config


def test_dual_stack_listeners(tmp_path: Path) -> None:
    config = _site_config(tmp_path, _BASE_SITE, ssl=True)

    for line in ("listen 80;", "listen [::]:80;", "listen 443 ssl http2;", "listen [::]:443 ssl http2;"):
        assert line in config


# --- public files -----------------------------------------------------------


def test_public_files_are_served_regardless_of_extension(tmp_path: Path) -> None:
    """An extension allowlist used to drop anything but images and documents,
    so kernels, disk images and archives 404ed even though they were on disk."""
    config = _site_config(tmp_path, _BASE_SITE)

    assert "location /files/ {" in config
    assert f"root {tmp_path}/sites/site1.example.com/public;" in config
    # No extension list guards the prefix location.
    assert "jpg|jpeg|png" not in config


def test_public_files_fall_back_to_the_app(tmp_path: Path) -> None:
    config = _site_config(tmp_path, _BASE_SITE)

    assert "try_files $uri @app;" in config
    assert "location @app {" in config
    assert "proxy_pass         http://bench-test-bench;" in config
    assert "proxy_set_header   X-Frappe-Site-Name site1.example.com;" in config


def test_markup_uploads_are_forced_to_download(tmp_path: Path) -> None:
    """nginx serves public files off disk, so it must repeat the attachment
    header frappe would have sent. Inline user markup is stored XSS."""
    config = _site_config(tmp_path, _BASE_SITE)
    matcher = next(line for line in config.splitlines() if "location ~* ^/files/" in line)

    assert 'add_header Content-Disposition "attachment";' in config
    for extension in ("svg", "svgz", "html", "xhtml", "xml", "swf"):
        assert f"{extension}|" in matcher or f"{extension})" in matcher


def test_force_download_match_is_case_insensitive(tmp_path: Path) -> None:
    """A case-sensitive match would let evil.SVG render inline."""
    config = _site_config(tmp_path, _BASE_SITE)

    assert "location ~* ^/files/" in config


def test_force_download_location_precedes_the_prefix_location(tmp_path: Path) -> None:
    """nginx prefers a regex location over a prefix one, but only the first
    regex that matches, so this block has to come before any other /files regex."""
    config = _site_config(tmp_path, _BASE_SITE)

    assert config.index("location ~* ^/files/") < config.index("location /files/ {")


def test_every_files_fallback_has_a_named_location(tmp_path: Path) -> None:
    """try_files pointing at an undeclared @app fails nginx at startup, which a
    template test is the only cheap place to catch."""
    config = _site_config(tmp_path, _BASE_SITE, ssl=True)

    for block in config.split("server {")[1:]:
        if "try_files $uri @app;" in block:
            assert "location @app {" in block


# --- trusted proxy ----------------------------------------------------------


def test_direct_exposure_keeps_default_xff(tmp_path: Path) -> None:
    config = _site_config(tmp_path, _BASE_SITE, proxy_servers=[])

    assert "set_real_ip_from" not in config
    assert "realip_remote_addr" not in config
    assert "set $bench_from_proxy" not in config
    assert "if ($bench_from_proxy = 0)" not in config
    assert "X-Forwarded-For    $proxy_add_x_forwarded_for" in config


def test_cloudflare_proxy_takes_the_client_ip_from_cf_connecting_ip(tmp_path: Path) -> None:
    renderer = _renderer(tmp_path)
    renderer.bench.config.proxy.cloudflare = True
    config = renderer.generate_bench_config([(_BASE_SITE, _BASE_SITE.all_domains)], admin_ssl=False)

    assert config.count("set_real_ip_from   173.245.48.0/20;") == 2
    assert "set_real_ip_from   2400:cb00::/32;" in config
    assert config.count("real_ip_header     CF-Connecting-IP;") == 2
    assert "if ($bench_from_proxy = 0)" not in config


def test_edge_proxy_routes_keep_their_own_real_ip_with_cloudflare_on(tmp_path: Path) -> None:
    renderer = _renderer(tmp_path, proxy_servers=["203.0.113.5"])
    renderer.bench.config.proxy.cloudflare = True
    config = renderer.generate_bench_config([(_BASE_SITE, [])], admin_ssl=False)

    assert "real_ip_header     X-Forwarded-For;" in config
    assert "CF-Connecting-IP" not in config


def test_trusted_proxies_gate_peer_and_trust_xff(tmp_path: Path) -> None:
    config = _site_config(tmp_path, _BASE_SITE, proxy_servers=["203.0.113.5", "203.0.113.6"])

    assert "set_real_ip_from   203.0.113.5;" in config
    assert "set_real_ip_from   203.0.113.6;" in config
    assert "real_ip_header     X-Forwarded-For;" in config
    assert "geo $realip_remote_addr $bench_test_bench_from_proxy" in config
    assert "203.0.113.5 1;" in config
    assert "203.0.113.6 1;" in config
    assert "if ($bench_from_proxy = 0) { return 403; }" in config
    assert r'if ($uri ~ "^/(?:\.well-known/acme-challenge|_errors)/") { set $bench_from_proxy 1; }' in config


def test_trusted_proxy_accepts_ipv4_and_ipv6_networks(tmp_path: Path) -> None:
    config = _site_config(
        tmp_path,
        _BASE_SITE,
        proxy_servers=["203.0.113.0/24", "2001:db8::/48"],
    )

    assert "203.0.113.0/24 1;" in config
    assert "2001:db8::/48 1;" in config
    assert "set_real_ip_from   203.0.113.0/24;" in config
    assert "set_real_ip_from   2001:db8::/48;" in config
    assert "X-Forwarded-For    $http_x_forwarded_for" in config
    assert "$proxy_add_x_forwarded_for" not in config
    assert "X-Forwarded-Proto  $pilot_scheme" in config
    assert "set $pilot_socketio_origin $http_origin;" in config
    assert 'if ($pilot_socketio_origin = "") {' in config
    assert "set $pilot_socketio_origin $pilot_scheme://$http_host;" in config
    assert "proxy_set_header   Origin $pilot_socketio_origin;" in config


def test_trusted_proxy_scheme_falls_back_to_the_local_scheme(tmp_path: Path) -> None:
    config = _site_config(tmp_path, _BASE_SITE, proxy_servers=["203.0.113.5"])

    assert "set $pilot_scheme $http_x_forwarded_proto;" in config
    assert 'if ($pilot_scheme = "") { set $pilot_scheme $scheme; }' in config


def test_direct_site_builds_socketio_origin_from_local_scheme(tmp_path: Path) -> None:
    config = _site_config(tmp_path, _BASE_SITE, proxy_servers=[])

    assert "X-Forwarded-Proto  $scheme" in config
    assert "set $pilot_socketio_origin $http_origin;" in config
    assert "set $pilot_socketio_origin $scheme://$http_host;" in config
    assert "proxy_set_header   Origin $pilot_socketio_origin;" in config


# --- firewall ---------------------------------------------------------------


def _firewall_config(tmp_path: Path, enabled: bool, default: str, rules: list, proxy=None) -> str:
    data = copy.deepcopy(_BASE_DATA)
    data["firewall"] = {"enabled": enabled, "default": default, "rules": rules}
    data["admin"] = {"domain": "admin.example.com"}
    renderer = _renderer(tmp_path, data, proxy_servers=proxy)
    return renderer.generate_bench_config([(_BASE_SITE, [])], admin_ssl=False)


def test_firewall_off_renders_nothing(tmp_path: Path) -> None:
    out = _firewall_config(tmp_path, False, "deny", [{"ip": "1.2.3.4", "action": "deny"}])
    assert "deny 1.2.3.4;" not in out
    assert "deny all;" not in out


def test_firewall_blocklist_emits_only_deny(tmp_path: Path) -> None:
    out = _firewall_config(tmp_path, True, "allow", [{"ip": "203.0.113.4", "action": "deny"}])
    assert "deny 203.0.113.4;" in out
    assert "deny all;" not in out  # default allow => no terminal deny


def test_firewall_allowlist_emits_allow_then_deny_all(tmp_path: Path) -> None:
    out = _firewall_config(tmp_path, True, "deny", [{"ip": "203.0.113.4", "action": "allow"}])
    assert out.index("allow 203.0.113.4;") < out.index("deny all;")


def test_firewall_never_blocks_trusted_proxy(tmp_path: Path) -> None:
    # allow wins as access rules are first-match, even with an explicit deny.
    out = _firewall_config(
        tmp_path, True, "deny", [{"ip": "203.0.113.5", "action": "deny"}], proxy=["203.0.113.5"]
    )
    assert out.index("allow 203.0.113.5;") < out.index("deny 203.0.113.5;")
    assert out.index("allow 203.0.113.5;") < out.index("deny all;")


def test_firewall_applies_to_site_and_admin(tmp_path: Path) -> None:
    out = _firewall_config(tmp_path, True, "allow", [{"ip": "203.0.113.4", "action": "deny"}])
    # both the site and admin server blocks carry the rule
    assert out.count("deny 203.0.113.4;") == 2


# --- WAF --------------------------------------------------------------------


def test_waf_directives_gate_on_install(tmp_path: Path) -> None:
    from pilot.managers import nginx

    data = copy.deepcopy(_BASE_DATA)
    data["waf"] = {"enabled": True}
    data["admin"] = {"domain": "admin.example.com"}

    with patch.object(nginx.WafManager, "is_installed", staticmethod(lambda: True)):
        active = _renderer(tmp_path, data).generate_bench_config([(_BASE_SITE, [])], admin_ssl=False)
    with patch.object(nginx.WafManager, "is_installed", staticmethod(lambda: False)):
        inactive = _renderer(tmp_path, data).generate_bench_config([(_BASE_SITE, [])], admin_ssl=False)

    assert active.count("modsecurity on;") == 2  # site + admin
    assert "modsecurity" not in inactive


# --- admin vhost ------------------------------------------------------------

_ADMIN_DATA: dict = {
    **_BASE_DATA,
    "production": {"process_manager": "systemd", "nginx": True},
    "admin": {"enabled": True, "port": 7000, "password": "x", "domain": "admin.example.com"},
}


def test_admin_proxy_port_under_systemd(tmp_path: Path) -> None:
    bench = _make_bench(tmp_path, _ADMIN_DATA)
    config = _renderer(tmp_path, _ADMIN_DATA).generate_bench_config([], admin_ssl=False)

    assert "server_name admin.example.com;" in config
    # systemd socket-activates the admin on its internal port.
    assert f"proxy_pass         http://127.0.0.1:{bench.config.admin.internal_port};" in config


def test_admin_proxy_port_under_supervisor(tmp_path: Path) -> None:
    """Supervisor runs the same admin gunicorn config, bound to the internal port."""
    data = copy.deepcopy(_ADMIN_DATA)
    data["production"]["process_manager"] = "supervisor"
    config = _renderer(tmp_path, data).generate_bench_config([], admin_ssl=False)

    assert "proxy_pass         http://127.0.0.1:7001;" in config


def test_admin_ssl_redirects_http_to_https(tmp_path: Path) -> None:
    config = _renderer(tmp_path, _ADMIN_DATA).generate_bench_config([], admin_ssl=True)

    assert "listen 443 ssl http2" in config
    assert "ssl_certificate" in config
    assert "return 301 https://$host$request_uri" in config


def test_no_admin_vhost_without_domain(tmp_path: Path) -> None:
    config = _renderer(tmp_path, _BASE_DATA).generate_bench_config([(_BASE_SITE, [])], admin_ssl=False)
    assert "location = /api/v1/health" not in config


def test_setup_finish_gets_open_cors(tmp_path: Path) -> None:
    config = _renderer(tmp_path, _ADMIN_DATA).generate_bench_config([], admin_ssl=False)

    assert "location = /api/v1/setup/actions/finish" in config
    assert "if ($request_method = OPTIONS)" in config
    assert 'Access-Control-Allow-Methods "GET, POST, OPTIONS" always' in config


def test_http_to_https_redirect_still_serves_cors_paths_directly(tmp_path: Path) -> None:
    config = _renderer(tmp_path, _ADMIN_DATA).generate_bench_config([], admin_ssl=True)

    # One location block in the :80 redirect server, one in the :443 admin server.
    assert config.count("location = /api/v1/setup/actions/finish") == 2


# --- access log --------------------------------------------------------------


def test_site_vhost_logs_real_ip_via_pilot_access_format(tmp_path: Path) -> None:
    config = _site_config(tmp_path, _BASE_SITE)

    assert "access_log" in config
    assert "pilot_access" in config
    assert "nginx-access.log" in config


def test_only_the_app_location_gets_request_logging(tmp_path: Path) -> None:
    config = _site_config(tmp_path, _BASE_SITE)

    # Exactly one access_log directive: the proxied app location, not
    # /assets, /files, or /socket.io - those aren't measured by monitor.json.log
    # either, so keep the two IP sources comparable.
    assert config.count("access_log") == 1
    assets_block = config[config.index("location /assets") : config.index("location /socket.io")]
    assert "access_log" not in assets_block
    socketio_block = config[config.index("location /socket.io") :]
    socketio_block = socketio_block[: socketio_block.index("location /")]
    assert "access_log" not in socketio_block


def test_admin_only_vhost_has_no_access_log(tmp_path: Path) -> None:
    data = copy.deepcopy(_BASE_DATA)
    data["admin"] = {"domain": "admin.example.com"}
    config = _renderer(tmp_path, data).generate_bench_config([], admin_ssl=False)

    assert "access_log" not in config


def test_admin_vhost_offloads_editor_dashboard_and_in_app_embed_assets(tmp_path: Path) -> None:
    # Static bundles served straight from disk by nginx, off the single admin worker.
    data = copy.deepcopy(_BASE_DATA)
    data["admin"] = {"domain": "admin.example.com"}
    config = _renderer(tmp_path, data).generate_bench_config([], admin_ssl=False)

    assert "location /editor-assets/" in config
    assert "location /embed/cloud-settings/" in config
    assert "location /assets/" in config
    assert "/static/editor/;" in config
    assert "/static/in-app-embed/cloud-settings/;" in config
    assert "/static/dashboard/assets/;" in config
    assert 'add_header Cache-Control "public, immutable";' in config
    # Assets + API JSON compressed on the wire (nginx's default gzip_types is html-only).
    assert "gzip on;" in config
    assert "application/javascript text/javascript text/css application/json" in config


def test_site_vhost_proxies_only_the_site_editor_and_its_sign_in_to_the_admin(tmp_path: Path) -> None:
    config = _site_config(tmp_path, _BASE_SITE)
    start = config.index("location ~ ^/_pilot/(login|")
    block = config[start : config.index("}", start)]

    assert "location ^~ /_pilot/editor-assets/ {" in config
    assert "location ^~ /_pilot/assets/ {" in config
    assert "(login|editor/site/[^/]+|api/v1/(bootstrap|health|auth/session|sites/[^/]+/editor/.+))$" in block
    assert "rewrite ^/_pilot(/.*)$ $1 break;" in block
    assert "proxy_pass         http://127.0.0.1:" in block
    assert 'proxy_set_header   Cookie             "sid=$cookie_pilot_sid";' in block
    assert "proxy_set_header   X-Forwarded-Prefix /_pilot;" in block


def test_in_app_embed_bundle_revalidates_instead_of_immutable(tmp_path: Path) -> None:
    # Fixed filename (cloud-settings.js): nginx must let it revalidate so a rebuild
    # is picked up, not pin the old bytes for a year like the hashed dashboard assets.
    data = copy.deepcopy(_BASE_DATA)
    data["admin"] = {"domain": "admin.example.com"}
    config = _renderer(tmp_path, data).generate_bench_config([], admin_ssl=False)

    start = config.index("location /embed/cloud-settings/ ")
    embed_block = config[start : config.index("}", start)]
    assert 'add_header Cache-Control "no-cache";' in embed_block
    assert 'Cache-Control "public, immutable"' not in embed_block
    assert "add_header Access-Control-Allow-Origin * always;" in embed_block


def test_sdk_runtime_chunks_are_immutable_and_cross_origin(tmp_path: Path) -> None:
    # The SDK imports the ES runtime as a module from the site's origin; its chunk
    # names carry a content hash, so they can be cached for a year.
    data = copy.deepcopy(_BASE_DATA)
    data["admin"] = {"domain": "admin.example.com"}
    config = _renderer(tmp_path, data).generate_bench_config([], admin_ssl=False)

    start = config.index("location /embed/cloud-settings/esm/chunks/")
    chunk_block = config[start : config.index("}", start)]
    assert "/static/in-app-embed/cloud-settings/esm/chunks/;" in chunk_block
    assert 'add_header Cache-Control "public, immutable";' in chunk_block
    assert "add_header Access-Control-Allow-Origin * always;" in chunk_block


def test_every_vhost_gets_error_log_including_admin(tmp_path: Path) -> None:
    # Unlike access_log (app requests only, site vhosts only), error_log covers
    # every vhost - admin included - since operational errors matter there too.
    data = copy.deepcopy(_BASE_DATA)
    data["admin"] = {"domain": "admin.example.com"}
    config = _renderer(tmp_path, data).generate_bench_config([(_BASE_SITE, [])], admin_ssl=False)

    assert config.count("error_log") == 2  # one site vhost + one admin vhost
    assert "nginx-error.log" in config


# --- server-wide catch-all --------------------------------------------------


def test_server_config_is_default_server(tmp_path: Path) -> None:
    conf = _renderer(tmp_path).generate_server_config(Path("/usr/share/nginx/bench-error-pages"))

    assert "listen 80 default_server;" in conf
    assert "server_name _;" in conf
    assert "error_page 404 /_errors/404.html;" in conf
    assert "return 404;" in conf
    assert "alias /usr/share/nginx/bench-error-pages/;" in conf
    # A 443 default_server rejects https for http-only benches instead of
    # serving the first TLS vhost's cert.
    assert "listen 443 ssl http2 default_server;" in conf
    assert "ssl_reject_handshake on;" in conf
    assert "ssl_prefer_server_ciphers" not in conf
    assert "map $pilot_from_cloudflare $pilot_client_addr" in conf
    assert "173.245.48.0/20 1;" not in conf


def test_server_config_with_cloudflare_trusts_cf_connecting_ip_from_cloudflare_only(tmp_path: Path) -> None:
    renderer = _renderer(tmp_path)
    renderer.bench.config.proxy.cloudflare = True
    conf = renderer.generate_server_config(Path("/usr/share/nginx/bench-error-pages"))

    assert "173.245.48.0/20 1;" in conf
    assert "2400:cb00::/32 1;" in conf
    assert "1       $http_cf_connecting_ip;" in conf
    assert "default $remote_addr;" in conf
    assert "log_format pilot_access '$pilot_client_addr " in conf
    assert "ssl_prefer_server_ciphers off;" in conf


def test_server_config_declares_pilot_access_log_format(tmp_path: Path) -> None:
    conf = _renderer(tmp_path).generate_server_config(Path("/usr/share/nginx/bench-error-pages"))

    assert "log_format pilot_access" in conf
    assert "$remote_addr" in conf


# --- NginxManager: files and TLS decisions ----------------------------------


def _bench_with_site(tmp_path: Path, data: dict, site_config: str = "{}") -> Bench:
    bench = _make_bench(tmp_path, data)
    bench.create_directories()
    site_dir = tmp_path / "sites" / "site1.example.com"
    site_dir.mkdir(parents=True)
    (site_dir / "site_config.json").write_text(site_config)
    return bench


def test_generate_config_writes_full_bench_file(tmp_path: Path) -> None:
    bench = _bench_with_site(tmp_path, _BASE_DATA)
    NginxManager(bench).generate_config(ssl_ready=False)

    include_conf = tmp_path / "config" / "nginx" / "include.conf"
    content = include_conf.read_text()
    assert "upstream bench-test-bench {" in content
    assert "server_name site1.example.com;" in content


def test_generate_config_writes_error_page_files(tmp_path: Path) -> None:
    data = copy.deepcopy(_BASE_DATA)
    data["admin"] = {"domain": "admin.example.com"}
    bench = _bench_with_site(tmp_path, data)

    NginxManager(bench).generate_config(ssl_ready=False)

    error_dir = bench.config_path / "nginx" / "error_pages"
    assert sorted(p.name for p in error_dir.iterdir()) == [
        "403.html",
        "404.html",
        "502.html",
        "503.html",
        "reconnecting.html",
        "starting.html",
        "vpn.html",
    ]
    assert "Waiting for your site" in (error_dir / "starting.html").read_text()
    assert "Reconnecting" in (error_dir / "reconnecting.html").read_text()
    assert "404" in (error_dir / "404.html").read_text()


def test_localhost_ssl_site_gets_https_when_cert_present(tmp_path: Path) -> None:
    # A pure-.localhost SSL site has no public domains to validate a SAN against,
    # so cert existence alone enables HTTPS (the e2e suite runs on site1.localhost).
    data = copy.deepcopy(_BASE_DATA)
    data["letsencrypt"] = {"email": "admin@example.com"}
    data["admin"] = {"domain": "admin.example.com", "tls": True}
    bench = _make_bench(tmp_path, data)
    bench.create_directories()
    (tmp_path / "sites" / "site1.localhost").mkdir(parents=True)
    (tmp_path / "sites" / "site1.localhost" / "site_config.json").write_text('{"ssl": true}')

    manager = NginxManager(bench)
    manager.has_cert = lambda site: True
    manager.generate_config(ssl_ready=True)

    content = (tmp_path / "config" / "nginx" / "include.conf").read_text()
    assert "listen 443 ssl http2" in content
    assert "return 301 https://$host$request_uri;" in content


def test_admin_tls_disabled_serves_everything_http(tmp_path: Path) -> None:
    # admin.tls = False is bench-wide: even an SSL site with a cert on disk is
    # served plain-HTTP, because a central proxy terminates TLS upstream.
    data = copy.deepcopy(_BASE_DATA)
    data["letsencrypt"] = {"email": "admin@example.com"}
    data["admin"] = {"domain": "admin.example.com", "tls": False}
    bench = _bench_with_site(tmp_path, data, site_config='{"ssl": true}')

    manager = NginxManager(bench)
    manager.has_cert = lambda site: True
    manager.generate_config(ssl_ready=True)

    content = (tmp_path / "config" / "nginx" / "include.conf").read_text()
    assert "listen 80;" in content
    assert "ssl_certificate" not in content
    assert "return 301 https://" not in content


def test_site_without_ssl_flag_stays_http_even_with_cert(tmp_path: Path) -> None:
    # site_config.json lacks "ssl": true, so a cert on disk must not flip the
    # site to HTTPS - the flag is the operator's opt-in, checked bench-wide.
    data = copy.deepcopy(_BASE_DATA)
    data["admin"] = {"domain": "admin.example.com", "tls": True}
    bench = _bench_with_site(tmp_path, data)

    manager = NginxManager(bench)
    manager.has_cert = lambda site: True
    manager.generate_config(ssl_ready=True)

    content = (tmp_path / "config" / "nginx" / "include.conf").read_text()
    assert "listen 80;" in content
    assert "ssl_certificate" not in content
    assert "return 301 https://" not in content


def test_admin_tls_enabled_redirects_admin_to_https(tmp_path: Path) -> None:
    data = copy.deepcopy(_ADMIN_DATA)
    data["admin"]["tls"] = True
    bench = _bench_with_site(tmp_path, data)

    manager = NginxManager(bench)
    with patch.object(NginxManager, "has_admin_cert", new_callable=PropertyMock, return_value=True):
        manager.generate_config(ssl_ready=True)

    content = (tmp_path / "config" / "nginx" / "include.conf").read_text()
    assert "server_name admin.example.com;" in content
    assert "listen 443 ssl http2" in content
    assert "return 301 https://$host$request_uri" in content


def test_two_benches_use_distinct_upstreams(tmp_path: Path) -> None:
    """Each bench gets a uniquely named upstream."""

    def _config_for(name: str, http_port: int) -> str:
        data = copy.deepcopy(_BASE_DATA)
        data["bench"] = {"name": name, "python": "3.14", "http_port": http_port}
        bench = _bench_with_site(tmp_path / name, data)
        NginxManager(bench).generate_config(ssl_ready=False)
        return (tmp_path / name / "config" / "nginx" / "include.conf").read_text()

    a = _config_for("alpha", 8000)
    b = _config_for("beta", 8001)

    assert "upstream bench-alpha {" in a and "server 127.0.0.1:8000;" in a
    assert "upstream bench-beta {" in b and "server 127.0.0.1:8001;" in b
    assert "bench-beta" not in a and "bench-alpha" not in b


def test_install_config_rolls_back_symlink_when_reload_fails(tmp_path: Path) -> None:
    bench = _make_bench(tmp_path, _BASE_DATA)
    manager = NginxManager(bench)
    symlink_path = tmp_path / "test-bench.conf"
    symlink_path.symlink_to(tmp_path / "include.conf")

    with (
        patch.object(manager, "reload", side_effect=CommandError("nginx -t failed", returncode=1)),
        patch("pilot.managers.nginx.run_command") as mock_run,
        pytest.raises(CommandError),
    ):
        manager._reload_or_rollback(symlink_path)

    mock_run.assert_called_once()
    assert mock_run.call_args[0][0][-2:] == ["unlink", str(symlink_path)]


def test_a_rejected_change_keeps_a_published_bench_serving_its_previous_config(tmp_path: Path) -> None:
    """reload() puts the previous files back, so unpublishing would drop working sites."""
    bench = _make_bench(tmp_path, _BASE_DATA)
    manager = NginxManager(bench)
    manager.include_path.parent.mkdir(parents=True, exist_ok=True)
    manager.include_path.write_text("previous, tested config")
    symlink_path = tmp_path / "test-bench.conf"
    symlink_path.symlink_to(manager.include_path)

    with (
        patch.object(manager, "reload", side_effect=CommandError("nginx -t failed", returncode=1)),
        patch.object(manager, "_unpublish") as unpublish,
        pytest.raises(CommandError),
    ):
        manager._reload_or_rollback(symlink_path)

    unpublish.assert_not_called()


def test_stage_and_copy_creates_missing_nginx_config_dir(tmp_path: Path) -> None:
    """install() sets up sudo before creating config/nginx."""
    bench = _make_bench(tmp_path, _BASE_DATA)
    manager = NginxManager(bench)
    nginx_dir = bench.config_path / "nginx"
    assert not nginx_dir.exists()

    with patch("pilot.managers.sudoers.run_command") as mock_run:
        manager._stage_and_copy("content", Path("/etc/logrotate.d/test-bench-nginx"))

    mock_run.assert_called_once()
    assert nginx_dir.is_dir()


def test_stage_and_copy_validates_staged_file_before_copying(tmp_path: Path) -> None:
    bench = _make_bench(tmp_path, _BASE_DATA)
    manager = NginxManager(bench)
    target = Path("/etc/sudoers.d/test-bench-pilot-nginx")

    with patch("pilot.managers.sudoers.run_command") as mock_run:
        manager._stage_and_copy("content", target, validate=["visudo", "-cf"])

    assert mock_run.call_count == 2
    validate_call, cp_call = (call.args[0] for call in mock_run.call_args_list)
    staged = bench.config_path / "nginx" / target.name
    assert validate_call[-3:] == ["visudo", "-cf", str(staged)]
    assert cp_call[-3:] == ["cp", str(staged), str(target)]


def test_production_enables_nginx_at_boot(tmp_path: Path) -> None:
    """The distro package is disabled at install time, so a reboot needs this."""
    manager = NginxManager(_make_bench(tmp_path, _BASE_DATA))

    with (
        patch("pilot.managers.platform.HostPlatform.is_linux", new_callable=PropertyMock, return_value=True),
        patch("pilot.managers.nginx.run_command") as mock_run,
    ):
        manager.enable_at_boot()

    assert mock_run.call_args.args[0][-3:] == ["systemctl", "enable", "nginx"]


def test_an_older_sudo_grant_does_not_end_the_deploy(tmp_path: Path) -> None:
    """A host installed before the grant carried the enable verb keeps deploying."""
    manager = NginxManager(_make_bench(tmp_path, _BASE_DATA))

    with (
        patch("pilot.managers.platform.HostPlatform.is_linux", new_callable=PropertyMock, return_value=True),
        patch("pilot.managers.nginx.run_command", side_effect=CommandError("a password is required")),
    ):
        manager.enable_at_boot()


def test_setup_sudoers_grants_only_the_needed_nginx_verbs(tmp_path: Path) -> None:
    bench = _make_bench(tmp_path, _BASE_DATA)
    manager = NginxManager(bench)
    sudoers_file = Path("/etc/sudoers.d/runner-pilot-nginx")

    with (
        patch("pwd.getpwuid") as mock_getpwuid,
        patch("pilot.managers.sudoers.stage_and_copy") as mock_stage,
        patch("pilot.managers.sudoers.run_command") as mock_run,
        patch.object(NginxManager, "has_passwordless_sudo", False),
    ):
        mock_getpwuid.return_value.pw_name = "runner"
        manager.setup_sudoers()

    content, target = mock_stage.call_args.args[1:3]
    assert mock_stage.call_args.kwargs == {"validate": ["visudo", "-cf"]}
    assert target == sudoers_file
    assert "runner ALL=(root) NOPASSWD:" in content
    assert "-t," in content
    assert "-T," not in content
    assert "start nginx," in content
    assert "stop nginx," in content
    assert "reload nginx," in content
    assert content.rstrip().endswith("enable nginx")
    assert "NOPASSWD: ALL" not in content

    mock_run.assert_called_once()
    assert mock_run.call_args.args[0][-3:] == ["chmod", "440", str(sudoers_file)]


def test_prune_dangling_symlinks_removes_only_broken_ones(tmp_path: Path) -> None:
    nginx_dir = tmp_path / "conf.d"
    nginx_dir.mkdir()
    target = tmp_path / "real-target.conf"
    target.write_text("server {}\n")
    (nginx_dir / "alive-bench.conf").symlink_to(target)
    (nginx_dir / "dropped-bench.conf").symlink_to(tmp_path / "deleted-bench" / "include.conf")
    (nginx_dir / "00-bench-default.conf").write_text("server {}\n")

    with patch("pilot.managers.nginx.run_command") as mock_run:
        NginxManager._prune_dangling_symlinks(nginx_dir)

    mock_run.assert_called_once()
    assert mock_run.call_args[0][0][-2:] == ["unlink", str(nginx_dir / "dropped-bench.conf")]


def test_config_dir_falls_back_to_platform_default(tmp_path: Path) -> None:
    manager = NginxManager(_make_bench(tmp_path, _BASE_DATA))
    with patch("pilot.managers.platform.HostPlatform.nginx_config_dir", Path("/etc/nginx/conf.d")):
        assert manager.config_dir == Path("/etc/nginx/conf.d")


def test_config_dir_honors_explicit_value(tmp_path: Path) -> None:
    bench = _make_bench(tmp_path, _BASE_DATA)
    bench.config.nginx.config_dir = Path("/custom/nginx/dir")
    assert NginxManager(bench).config_dir == Path("/custom/nginx/dir")


def test_cert_files_exist_falls_back_to_http_on_failure() -> None:
    """Any failure - cert absent, or sudo denied - renders the vhost HTTP-only."""
    denied = CommandError("Command 'sudo' failed with exit code 1.\nsudo: a password is required")
    with patch("pilot.managers.nginx.run_command", side_effect=denied):
        assert cert_files_exist("site.example.com") is False


def test_cert_files_exist_true_when_both_files_present() -> None:
    with patch("pilot.managers.nginx.run_command") as mock_run:
        assert cert_files_exist("site.example.com") is True
    argv = mock_run.call_args.args[0]
    assert argv[-4:] == [
        "/etc/letsencrypt/live/site.example.com/fullchain.pem",
        "-a",
        "-f",
        "/etc/letsencrypt/live/site.example.com/privkey.pem",
    ]


# --- cloud VM hostnames ------------------------------------------------------

_VM_DOMAIN = "par-1.frappe.cloud"
_SITE_GLOB = f"{CLOUD_SITE_PREFIX}*.{_VM_DOMAIN}"
_ADMIN_GLOB = f"{CLOUD_ADMIN_PREFIX}*.{_VM_DOMAIN}"
_SITE_PATTERN = vm_hostname_pattern(_SITE_GLOB)
_ADMIN_PATTERN = vm_hostname_pattern(_ADMIN_GLOB)
_PLACEHOLDER_SITE = SiteConfig(name=f"site-a1b2c3.{_VM_DOMAIN}", apps=["frappe"])


def _cloud_config(
    tmp_path: Path,
    sites: list[tuple[SiteConfig, bool]],
    central_enabled: bool = True,
    hostname_mappings: dict[str, str] | None = None,
    redirect: bool = True,
    proxy_servers: list[str] | None = None,
) -> str:
    data = copy.deepcopy(_BASE_DATA)
    data["admin"] = {"domain": "admin.example.com"}
    renderer = _renderer(tmp_path, data, proxy_servers)
    # Central settings are host-shared.
    central = renderer.bench.config.central
    central.enabled = central_enabled
    central.hostname_aliases = [
        HostnameAlias(
            type="admin" if pattern.startswith(CLOUD_ADMIN_PREFIX) else "site",
            pattern=pattern,
            target=target,
            redirect=redirect,
        )
        for pattern, target in (hostname_mappings or {}).items()
    ]
    # Each site is given as (config, serves_https), which here means every one of
    # its domains terminates TLS on this host.
    entries = [(site, site.all_domains if ssl else []) for site, ssl in sites]
    return renderer.generate_bench_config(entries, admin_ssl=False)


def test_vm_hostnames_serve_site_and_admin(tmp_path: Path) -> None:
    config = _cloud_config(
        tmp_path,
        [(_PLACEHOLDER_SITE, False)],
        hostname_mappings={_SITE_GLOB: _PLACEHOLDER_SITE.name, _ADMIN_GLOB: "admin.example.com"},
    )

    assert _SITE_PATTERN in config
    assert _ADMIN_PATTERN in config
    assert "return 301 http://site-a1b2c3.par-1.frappe.cloud$request_uri;" in config
    assert "return 301 http://admin.example.com$request_uri;" in config


def test_the_admin_alias_comes_before_a_zone_wide_site_alias(tmp_path: Path) -> None:
    """nginx tries regex server names in order, and `*.zone` also matches the admin hostname."""
    zone_glob = f"*.{_VM_DOMAIN}"
    config = _cloud_config(
        tmp_path,
        [(_PLACEHOLDER_SITE, False)],
        hostname_mappings={zone_glob: _PLACEHOLDER_SITE.name, _ADMIN_GLOB: "admin.example.com"},
    )

    zone_block = config.index(f"server_name {vm_hostname_pattern(zone_glob)};")
    assert config.index(f"server_name {_ADMIN_PATTERN};") < zone_block


def test_vm_hostname_redirects_to_renamed_site(tmp_path: Path) -> None:
    renamed = SiteConfig(name="shop.example.com", apps=["frappe"])
    config = _cloud_config(tmp_path, [(renamed, False)], hostname_mappings={_SITE_GLOB: renamed.name})

    assert _SITE_PATTERN in config
    assert "return 301 http://shop.example.com$request_uri;" in config


def test_vm_hostname_redirects_to_https_site(tmp_path: Path) -> None:
    renamed = SiteConfig(name="shop.example.com", apps=["frappe"], ssl=True)
    config = _cloud_config(tmp_path, [(renamed, True)], hostname_mappings={_SITE_GLOB: renamed.name})

    assert "return 301 https://shop.example.com$request_uri;" in config


def test_vm_hostname_targets_named_site(tmp_path: Path) -> None:
    second = SiteConfig(name="other.example.com", apps=["frappe"])
    config = _cloud_config(
        tmp_path,
        [(_PLACEHOLDER_SITE, False), (second, False)],
        hostname_mappings={_SITE_GLOB: _PLACEHOLDER_SITE.name},
    )

    assert _SITE_PATTERN in config
    assert f"X-Frappe-Site-Name site-a1b2c3.{_VM_DOMAIN}" in config


def test_vm_hostname_pattern_targets_site(tmp_path: Path) -> None:
    config = _cloud_config(
        tmp_path,
        [(_PLACEHOLDER_SITE, False)],
        hostname_mappings={_SITE_GLOB: _PLACEHOLDER_SITE.name},
    )

    assert f"X-Frappe-Site-Name site-a1b2c3.{_VM_DOMAIN}" in config


def test_vm_alias_is_not_a_site_domain(tmp_path: Path) -> None:
    config = _cloud_config(
        tmp_path, [(_PLACEHOLDER_SITE, False)], hostname_mappings={_SITE_GLOB: _PLACEHOLDER_SITE.name}
    )

    assert f"server_name {_SITE_PATTERN};" in config
    assert f"server_name site-a1b2c3.localhost {_SITE_PATTERN}" not in config


def test_aliases_are_http_only(tmp_path: Path) -> None:
    site = SiteConfig(name="shop.example.com", apps=["frappe"], ssl=True)
    config = _cloud_config(tmp_path, [(site, True)], hostname_mappings={_SITE_GLOB: site.name})

    alias_block = config.split(_SITE_PATTERN)[1].split("}\n\nserver")[0]
    assert "listen 443" not in alias_block
    assert "return 301 https://shop.example.com$request_uri;" in alias_block


def _alias_block(config: str) -> str:
    """The site alias server block, which ends at the unindented closing brace."""
    return config.split(f"server_name {_SITE_PATTERN};")[1].split("\n}\n")[0]


def test_a_serving_alias_serves_static_files(tmp_path: Path) -> None:
    """An alias that serves the site needs the static locations of a site vhost.

    With only the application upstream, every /assets request reaches gunicorn,
    which does not serve them.
    """
    config = _cloud_config(
        tmp_path,
        [(_PLACEHOLDER_SITE, False)],
        hostname_mappings={_SITE_GLOB: _PLACEHOLDER_SITE.name},
        redirect=False,
        proxy_servers=["203.0.113.10"],
    )

    alias_block = _alias_block(config)
    # The edge terminates TLS, so the site must see its scheme, not the alias's plain HTTP.
    assert "if ($bench_test_bench_from_proxy = 1) { set $pilot_scheme $http_x_forwarded_proto; }" in alias_block
    assert "X-Forwarded-Proto  $scheme" not in alias_block
    assert "Origin $pilot_scheme://$http_host;" in alias_block
    assert f"root {tmp_path}/sites;" in alias_block
    assert "location /assets" in alias_block
    assert "location /socket.io" in alias_block
    assert "location ^~ /_pilot/embed/cloud-settings/ {" in alias_block
    assert "location ^~ /_pilot/embed/cloud-settings/esm/chunks/ {" in alias_block
    assert f"root {tmp_path}/sites/{_PLACEHOLDER_SITE.name}/public;" in alias_block
    assert "return 301" not in alias_block


def test_a_serving_alias_compresses_json_and_assets(tmp_path: Path) -> None:
    config = _cloud_config(
        tmp_path,
        [(_PLACEHOLDER_SITE, False)],
        hostname_mappings={_SITE_GLOB: _PLACEHOLDER_SITE.name},
        redirect=False,
    )

    alias_block = _alias_block(config)
    assert "gzip on;" in alias_block
    assert "gzip_proxied any;" in alias_block
    assert "application/json" in alias_block


def test_a_serving_alias_serves_public_files_of_any_extension(tmp_path: Path) -> None:
    config = _cloud_config(
        tmp_path,
        [(_PLACEHOLDER_SITE, False)],
        hostname_mappings={_SITE_GLOB: _PLACEHOLDER_SITE.name},
        redirect=False,
    )

    alias_block = _alias_block(config)
    assert "$http_x_forwarded_proto" not in alias_block  # no known proxy to trust
    assert "location /files/ {" in alias_block
    assert "location ~* ^/files/" in alias_block
    assert 'add_header Content-Disposition "attachment";' in alias_block
    assert "location @app {" in alias_block
    assert f"proxy_set_header   X-Frappe-Site-Name {_PLACEHOLDER_SITE.name};" in alias_block


def test_a_redirecting_alias_has_no_static_locations(tmp_path: Path) -> None:
    config = _cloud_config(
        tmp_path,
        [(_PLACEHOLDER_SITE, False)],
        hostname_mappings={_SITE_GLOB: _PLACEHOLDER_SITE.name},
    )

    alias_block = _alias_block(config)
    assert "location /assets" not in alias_block
    assert "return 301" in alias_block


def test_configured_cloud_alias_waits_until_its_site_exists(tmp_path: Path) -> None:
    mappings = {_SITE_GLOB: _PLACEHOLDER_SITE.name}
    pending = _alias_block(_cloud_config(tmp_path, [], hostname_mappings=mappings))
    assert "try_files /starting.html =503;" in pending
    assert "return 503" in pending
    assert "return 301" not in pending

    ready = _alias_block(_cloud_config(tmp_path, [(_PLACEHOLDER_SITE, False)], hostname_mappings=mappings))
    assert "try_files /starting.html" not in ready
    assert f"return 301 http://{_PLACEHOLDER_SITE.name}$request_uri;" in ready


def test_cloud_alias_gateway_recovery_preserves_api_errors(tmp_path: Path) -> None:
    config = _cloud_config(
        tmp_path,
        [(_PLACEHOLDER_SITE, False)],
        hostname_mappings={_SITE_GLOB: _PLACEHOLDER_SITE.name},
        redirect=False,
    )
    alias = _alias_block(config)
    assert "error_page 502 = @recover_502;" in alias
    assert "if ($request_method != GET) { return 502; }" in alias
    assert 'if ($request_uri ~ "^/api(?:/|$)") { return 502; }' in alias
    assert 'if ($http_accept !~* "text/html") { return 502; }' in alias


def test_self_hosted_bench_has_no_vm_hostnames(tmp_path: Path) -> None:
    config = _cloud_config(
        tmp_path,
        [(_PLACEHOLDER_SITE, False)],
        central_enabled=False,
        hostname_mappings={_SITE_GLOB: _PLACEHOLDER_SITE.name, _ADMIN_GLOB: "admin.example.com"},
    )

    assert _SITE_PATTERN not in config
    assert _ADMIN_PATTERN not in config


def test_unmapped_hostname_is_ignored(tmp_path: Path) -> None:
    config = _cloud_config(
        tmp_path, [(_PLACEHOLDER_SITE, False)], hostname_mappings={"other-*.example.com": "site1.local"}
    )

    assert _SITE_PATTERN not in config
    assert _ADMIN_PATTERN not in config


# --- per-domain TLS ---------------------------------------------------------


def _mixed_site() -> SiteConfig:
    """Build a site with edge and local TLS domains."""
    return SiteConfig(
        name="site-a1b2c3.zone.example",
        apps=["frappe"],
        domains=[{"domain": "shop.customer.com", "tls": True}],
        ssl=False,
    )


def test_a_domain_may_terminate_tls_while_the_site_does_not(tmp_path: Path) -> None:
    site = _mixed_site()

    assert site.tls_domains == ["shop.customer.com"]
    assert site.plain_domains == ["site-a1b2c3.zone.example"]


def test_provider_route_separates_public_https_from_origin_http(tmp_path: Path) -> None:
    from pilot.config import RoutePolicy

    site = SiteConfig(
        name="site-a1b2c3.zone.example",
        apps=["frappe"],
        ssl=False,
        route=RoutePolicy("https", "http", "x_forwarded_for"),
    )
    config = _renderer(tmp_path, proxy_servers=["203.0.113.10"]).generate_bench_config(
        [(site, site.tls_domains)], admin_ssl=False
    )

    assert "listen 80;" in config
    assert "listen 443 ssl" not in config
    assert "proxy_set_header   X-Forwarded-Proto  https;" in config
    assert "set_real_ip_from   203.0.113.10;" in config


def test_provider_passthrough_route_enables_proxy_protocol(tmp_path: Path) -> None:
    from pilot.config import RoutePolicy

    site = SiteConfig(
        name="site-a1b2c3.zone.example",
        apps=["frappe"],
        domains=[
            {
                "domain": "shop.customer.com",
                "route": RoutePolicy("https", "https", "proxy_protocol_v2").to_dict(),
            }
        ],
    )
    config = _renderer(tmp_path, proxy_servers=["203.0.113.10"]).generate_bench_config(
        [(site, site.tls_domains)], admin_ssl=False
    )

    assert "listen 443 ssl http2 proxy_protocol;" in config
    assert "real_ip_header     proxy_protocol;" in config
    assert "X-Forwarded-For    $pilot_client_addr;" in config
    assert "X-Real-IP          $pilot_client_addr;" in config
    assert "proxy_set_header   X-Forwarded-Proto  https;" in config


def test_proxy_route_with_no_servers_defines_a_fail_closed_gate(tmp_path: Path) -> None:
    from pilot.config import RoutePolicy

    site = SiteConfig(
        name="site-a1b2c3.zone.example",
        apps=["frappe"],
        route=RoutePolicy("https", "http", "x_forwarded_for"),
    )
    config = _renderer(tmp_path, proxy_servers=[]).generate_bench_config(
        [(site, site.tls_domains)], admin_ssl=False
    )

    assert "geo $realip_remote_addr $bench_test_bench_from_proxy {" in config
    assert "default 0;" in config
    assert "set $bench_from_proxy $bench_test_bench_from_proxy;" in config


def test_edge_terminated_domains_are_served_plain_and_never_redirected(tmp_path: Path) -> None:
    site = _mixed_site()
    config = _renderer(tmp_path).generate_bench_config([(site, site.tls_domains)], admin_ssl=False)

    plain = config.split("server_name site-a1b2c3.zone.example;")[1].split("server {")[0]
    assert "return 301 https://" not in plain
    assert "ssl_certificate" not in plain


def test_a_custom_domain_gets_its_own_https_vhost(tmp_path: Path) -> None:
    site = _mixed_site()
    config = _renderer(tmp_path).generate_bench_config([(site, site.tls_domains)], admin_ssl=False)

    assert "listen 443 ssl http2;" in config
    assert "server_name shop.customer.com;" in config
    # The custom domain still gets the HTTP->HTTPS redirect; the wildcard does not.
    assert "return 301 https://$host$request_uri" in config


def test_proxy_protocol_applies_only_to_the_https_listener(tmp_path: Path) -> None:
    site = _mixed_site()
    renderer = _renderer(tmp_path, proxy_servers=["203.0.113.10"])
    renderer.bench.config.proxy.protocol_v2 = True  # host-shared, from common_config.toml
    config = renderer.generate_bench_config([(site, site.tls_domains)], admin_ssl=False)

    assert "listen 443 ssl http2 proxy_protocol;" in config
    assert "listen [::]:443 ssl http2 proxy_protocol;" in config
    assert "listen 80 proxy_protocol;" not in config
    assert "real_ip_header     proxy_protocol;" in config
    assert "real_ip_header     X-Forwarded-For;" in config


def test_proxy_protocol_vhost_uses_local_scheme_while_edge_terminated_vhost_forwards_it(
    tmp_path: Path,
) -> None:
    site = _mixed_site()
    renderer = _renderer(tmp_path, proxy_servers=["203.0.113.10"])
    renderer.bench.config.proxy.protocol_v2 = True
    config = renderer.generate_bench_config([(site, site.tls_domains)], admin_ssl=False)

    passthrough = config.split("server_name shop.customer.com;")[-1]
    edge_terminated = config.split("server_name site-a1b2c3.zone.example;")[1].split("server {")[0]
    assert "X-Forwarded-Proto  $scheme" in passthrough
    assert "set $pilot_socketio_origin $scheme://$http_host;" in passthrough
    assert "X-Forwarded-Proto  $pilot_scheme" in edge_terminated
    assert "set $pilot_socketio_origin $pilot_scheme://$http_host;" in edge_terminated


def test_without_proxy_protocol_the_https_listener_is_plain(tmp_path: Path) -> None:
    site = _mixed_site()
    config = _renderer(tmp_path, proxy_servers=["203.0.113.10"]).generate_bench_config(
        [(site, site.tls_domains)], admin_ssl=False
    )

    listens = [line.strip() for line in config.splitlines() if line.strip().startswith("listen ")]
    assert "listen 443 ssl http2;" in listens
    assert not any("proxy_protocol" in line for line in listens)


def test_a_site_with_no_tls_domains_renders_one_vhost(tmp_path: Path) -> None:
    site = SiteConfig(name="site1.example.com", apps=["frappe"], domains=["www.example.com"])
    config = _renderer(tmp_path).generate_bench_config([(site, [])], admin_ssl=False)

    assert config.count("server_name site1.example.com www.example.com;") == 1


def test_a_domain_the_certificate_misses_drops_only_itself(tmp_path: Path) -> None:
    """An incomplete certificate falls back to HTTP per domain."""
    bench = _bench_with_site(tmp_path, copy.deepcopy(_BASE_DATA))
    site = SiteConfig(
        name="site1.example.com",
        apps=["frappe"],
        domains=["covered.example.com", "missing.example.com"],
        ssl=True,
    )
    manager = NginxManager(bench)
    manager.has_cert = lambda config: True

    with patch(
        "pilot.managers.letsencrypt.has_domain_coverage",
        side_effect=lambda cert, domains: "missing.example.com" not in domains,
    ):
        serviceable = manager.serviceable_tls_domains(site, ssl_ready=True)

    assert serviceable == ["site1.example.com", "covered.example.com"]


def test_no_tls_at_all_without_a_certificate(tmp_path: Path) -> None:
    bench = _bench_with_site(tmp_path, copy.deepcopy(_BASE_DATA))
    site = SiteConfig(name="site1.example.com", apps=["frappe"], ssl=True)
    manager = NginxManager(bench)
    manager.has_cert = lambda config: False

    assert manager.serviceable_tls_domains(site, ssl_ready=True) == []


def test_the_admin_alias_redirects_to_http_until_a_certificate_exists(tmp_path: Path) -> None:
    """An admin alias redirects to the scheme actually being served."""
    data = copy.deepcopy(_ADMIN_DATA)
    data["admin"]["tls"] = True
    config = _cloud_config(tmp_path, [], hostname_mappings={_ADMIN_GLOB: "admin.example.com"})

    assert "return 301 http://admin.example.com" in config
    assert "return 301 https://admin.example.com" not in config


def test_the_admin_alias_redirects_to_https_once_it_is_served(tmp_path: Path) -> None:
    data = copy.deepcopy(_ADMIN_DATA)
    data["admin"]["tls"] = True
    renderer = _renderer(tmp_path, data)
    central = renderer.bench.config.central
    central.enabled = True
    central.hostname_aliases = [HostnameAlias(type="admin", pattern=_ADMIN_GLOB, target="admin.example.com")]

    config = renderer.generate_bench_config([], admin_ssl=True)

    assert "return 301 https://admin.example.com" in config


def test_a_pinned_lineage_is_what_the_vhost_references(tmp_path: Path) -> None:
    # A pin is checked against sibling benches, and a bare tmp_path's siblings
    # are every other test's leftovers - one may well claim this name. A private
    # parent keeps this bench's siblings empty.
    bench_root = tmp_path / "benches" / "b1"
    bench_root.mkdir(parents=True)
    site = SiteConfig(name="new.example.com", apps=["frappe"], ssl=True, cert_name="old.example.com")
    config = _renderer(bench_root).generate_bench_config([(site, site.tls_domains)], admin_ssl=False)

    assert "/etc/letsencrypt/live/old.example.com/fullchain.pem" in config
    assert "/etc/letsencrypt/live/new.example.com/" not in config


def test_admin_takes_backup_uploads_of_at_least_one_gigabyte_while_sites_keep_their_limit(
    tmp_path: Path,
) -> None:
    config = _renderer(tmp_path, _ADMIN_DATA).generate_bench_config([], admin_ssl=False)
    admin = config[config.index("server_name admin.example.com;") :]

    assert "client_max_body_size 1024m;" in admin
    assert "client_max_body_size 1024m;" not in config[: config.index("server_name admin.example.com;")]


def test_site_requests_wait_as_long_as_the_web_worker_timeout(tmp_path: Path) -> None:
    renderer = _renderer(tmp_path, _ADMIN_DATA)
    renderer.bench.config.gunicorn.timeout = 600
    config = renderer.generate_bench_config([(_BASE_SITE, [])], admin_ssl=False)
    web = f"proxy_pass         http://bench-{renderer.bench.config.name};"
    admin = f"proxy_pass         http://127.0.0.1:{renderer.bench.config.admin.internal_port};"

    assert config.count(f"{web}\n        proxy_read_timeout 600;") == 2
    assert f"{web}\n        proxy_read_timeout 120;" not in config
    assert f"{admin}\n        proxy_read_timeout 120;" in config


def test_a_short_web_worker_timeout_keeps_the_default_proxy_wait(tmp_path: Path) -> None:
    renderer = _renderer(tmp_path)
    renderer.bench.config.gunicorn.timeout = 30
    config = renderer.generate_bench_config([(_BASE_SITE, [])], admin_ssl=False)

    assert "proxy_read_timeout 120;" in config
    assert "proxy_read_timeout 30;" not in config


def test_a_larger_site_limit_also_applies_to_the_admin(tmp_path: Path) -> None:
    renderer = _renderer(tmp_path, _ADMIN_DATA)
    renderer.bench.config.nginx.client_max_body_size = "2g"
    config = renderer.generate_bench_config([], admin_ssl=False)

    assert "client_max_body_size 2g;" in config[config.index("server_name admin.example.com;") :]


def test_backup_upload_chunks_stream_to_the_admin_without_the_waf(tmp_path: Path) -> None:
    data = {**copy.deepcopy(_ADMIN_DATA), "waf": {"enabled": True, "mode": "On"}}
    with patch("pilot.managers.nginx.NginxConfigRenderer._is_waf_active", return_value=True):
        config = _renderer(tmp_path, data).generate_bench_config([], admin_ssl=False)
    location = config[config.index("location ~ ^/api/v1/sites/[^/]+/uploads/[^/]+/files/") :]
    location = location[: location.index("}")]

    assert "modsecurity off;" in location
    assert "proxy_request_buffering off;" in location


def test_nginx_in_sbin_is_found_without_sbin_on_path(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    # Debian leaves /usr/sbin off a normal user's PATH.
    sbin = tmp_path / "sbin"
    sbin.mkdir()
    (sbin / "nginx").write_text("#!/bin/sh\n")
    (sbin / "nginx").chmod(0o755)
    monkeypatch.setenv("PATH", str(tmp_path / "bin"))
    monkeypatch.setattr("pilot.managers.platform.HostPlatform.extra_bin_dirs", (str(sbin),))

    assert NginxManager(_make_bench(tmp_path, _BASE_DATA)).is_installed()


def test_only_the_bad_gateway_page_retries_on_its_own() -> None:
    from pilot.managers.nginx import ERROR_PAGES, render_error_html

    # 502 is what nginx shows while the bench boots or restarts.
    pages = {code: render_error_html(code, *text) for code, text in ERROR_PAGES.items()}
    assert '<meta http-equiv="refresh" content="5">' in pages[502]
    assert all("http-equiv" not in page for code, page in pages.items() if code != 502)


def test_a_config_nginx_rejects_is_put_back(tmp_path: Path) -> None:
    from pilot.exceptions import CommandError

    bench = _bench_with_site(tmp_path, _BASE_DATA)
    include_conf = tmp_path / "config" / "nginx" / "include.conf"
    include_conf.parent.mkdir(parents=True, exist_ok=True)
    include_conf.write_text("# the config nginx runs now\n")
    manager = NginxManager(bench)

    manager.generate_config(ssl_ready=False)
    with (
        patch("pilot.managers.nginx.run_command", side_effect=CommandError("nginx: [emerg] bad")),
        pytest.raises(CommandError),
    ):
        manager.reload()

    assert include_conf.read_text() == "# the config nginx runs now\n"


def test_a_rejected_config_never_undoes_a_file_another_operation_wrote_since(tmp_path: Path) -> None:
    from pilot.exceptions import CommandError

    bench = _bench_with_site(tmp_path, _BASE_DATA)
    include_conf = tmp_path / "config" / "nginx" / "include.conf"
    include_conf.parent.mkdir(parents=True, exist_ok=True)
    include_conf.write_text("# old\n")
    manager = NginxManager(bench)

    manager.generate_config(ssl_ready=False)
    include_conf.write_text("# accepted by another operation\n")
    with (
        patch("pilot.managers.nginx.run_command", side_effect=CommandError("nginx: [emerg] bad")),
        pytest.raises(CommandError),
    ):
        manager.reload()

    assert include_conf.read_text() == "# accepted by another operation\n"


def test_a_site_alias_redirects_to_the_primary_domain_but_answers_central_probes(tmp_path: Path) -> None:
    edge = RoutePolicy("https", "http", "x_forwarded_for")
    renamed = SiteConfig(
        name="shop.example.com",
        apps=["frappe"],
        domains=["www.shop.example.com"],
        primary_domain="www.shop.example.com",
        route=edge,
    )
    config = _cloud_config(tmp_path, [(renamed, False)], hostname_mappings={_SITE_GLOB: renamed.name})

    assert "return 301 https://www.shop.example.com$request_uri;" in config
    assert "location = /api/method/ping {" in config


_REAL_CONFIG_LOCK = NginxManager.config_lock


def _is_locked(lock_file: Path) -> bool:
    import fcntl

    with open(lock_file) as other:
        try:
            fcntl.flock(other, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            return True
        fcntl.flock(other, fcntl.LOCK_UN)
    return False


def test_a_config_change_holds_the_host_lock_until_nginx_accepts_it(tmp_path: Path, monkeypatch) -> None:
    """Every bench shares one nginx, so no bench may test or reload while another writes."""
    monkeypatch.setattr(NginxManager, "config_lock", _REAL_CONFIG_LOCK)
    monkeypatch.setattr("pilot.core.server.Server.benches_dir", tmp_path / "benches")
    manager = NginxManager(_bench_with_site(tmp_path, _BASE_DATA))
    lock_file = tmp_path / "benches" / ".nginx.lock"
    locked_at_reload: list[bool] = []
    locked_at_provider: list[bool] = []

    def proxy_servers() -> list[str]:
        locked_at_provider.append(lock_file.exists() and _is_locked(lock_file))
        return []

    with (
        patch(
            "pilot.core.adapters.domain_provider.DomainRouteProvider.proxy_servers", side_effect=proxy_servers
        ),
        patch.object(manager, "install_default_server"),
        patch.object(manager, "reload", side_effect=lambda: locked_at_reload.append(_is_locked(lock_file))),
    ):
        manager.apply_config(ssl_ready=False)

    # The provider is a subprocess, so it is asked before every bench waits on the lock.
    assert locked_at_provider == [False]
    assert locked_at_reload == [True]
    assert not _is_locked(lock_file)


def test_a_config_change_refreshes_the_catch_all_before_reload(tmp_path: Path) -> None:
    manager = NginxManager(_bench_with_site(tmp_path, _BASE_DATA))
    calls: list[str] = []

    with (
        patch("pilot.core.adapters.domain_provider.DomainRouteProvider.proxy_servers", return_value=[]),
        patch.object(manager, "install_default_server", side_effect=lambda: calls.append("catch-all")),
        patch.object(manager, "reload", side_effect=lambda: calls.append("reload")),
    ):
        manager.apply_config(ssl_ready=False)

    assert calls == ["catch-all", "reload"]


def test_a_rejected_config_change_restores_the_shared_catch_all(tmp_path: Path) -> None:
    manager = NginxManager(_bench_with_site(tmp_path, _BASE_DATA))
    shared = tmp_path / "shared"
    shared.mkdir()
    catchall = shared / "00-bench-default.conf"
    catchall.write_text("previous")

    def reject_nginx_test(command, **kwargs):
        if "-t" in command:
            raise CommandError("nginx -t failed")

    with (
        patch("pilot.core.adapters.domain_provider.DomainRouteProvider.proxy_servers", return_value=[]),
        patch.object(NginxManager, "has_shared_include", new_callable=PropertyMock, return_value=True),
        patch("pilot.managers.nginx._shared_nginx_dir", return_value=shared),
        patch("pilot.managers.nginx.run_command", side_effect=reject_nginx_test),
        pytest.raises(CommandError),
    ):
        manager.apply_config(ssl_ready=False)

    assert catchall.read_text() == "previous"


def test_a_failed_catch_all_install_restores_the_bench_config(tmp_path: Path) -> None:
    manager = NginxManager(_bench_with_site(tmp_path, _BASE_DATA))
    include = manager.bench.config_path / "nginx" / "include.conf"
    include.parent.mkdir(parents=True, exist_ok=True)
    include.write_text("previous")

    with (
        patch("pilot.core.adapters.domain_provider.DomainRouteProvider.proxy_servers", return_value=[]),
        patch.object(manager, "install_default_server", side_effect=CommandError("install failed")),
        patch.object(manager, "reload") as reload,
        pytest.raises(CommandError),
    ):
        manager.apply_config(ssl_ready=False)

    reload.assert_not_called()
    assert include.read_text() == "previous"


def test_a_failed_render_restores_the_files_already_written(tmp_path: Path) -> None:
    manager = NginxManager(_bench_with_site(tmp_path, {**_BASE_DATA, "waf": {"enabled": True}}))
    rules = manager._modsec.modsec_dir() / "main.conf"
    rules.parent.mkdir(parents=True, exist_ok=True)
    rules.write_text("previous")

    with (
        patch("pilot.core.adapters.domain_provider.DomainRouteProvider.proxy_servers", return_value=[]),
        patch.object(manager._renderer, "generate_bench_config", side_effect=RuntimeError("render failed")),
        pytest.raises(RuntimeError),
    ):
        manager.apply_config(ssl_ready=False)

    assert rules.read_text() == "previous"


def test_a_config_change_renders_the_current_host_wide_cloudflare_switch(tmp_path: Path) -> None:
    manager = NginxManager(_bench_with_site(tmp_path / "bench", _BASE_DATA))
    (tmp_path / "common_config.toml").write_text("[proxy]\ncloudflare = true\n")
    rendered: list[str] = []

    with (
        patch("pilot.core.adapters.domain_provider.DomainRouteProvider.proxy_servers", return_value=[]),
        patch.object(
            manager,
            "install_default_server",
            side_effect=lambda: rendered.append(manager._renderer.generate_server_config(tmp_path)),
        ),
        patch.object(manager, "reload"),
    ):
        manager.apply_config(ssl_ready=False)

    assert "ssl_prefer_server_ciphers off;" in rendered[0]


def _legacy_apply(manager: NginxManager, conf_dir: Path, nginx_test_fails: bool) -> list[list[str]]:
    """Run apply_config on a host without the shared include; return the privileged commands."""
    commands: list[list[str]] = []

    def run(command, **kwargs):
        commands.append(command)
        if nginx_test_fails and "-t" in command:
            raise CommandError("nginx -t failed")

    with (
        patch("pilot.core.adapters.domain_provider.DomainRouteProvider.proxy_servers", return_value=[]),
        patch.object(NginxManager, "has_shared_include", new_callable=PropertyMock, return_value=False),
        patch("pilot.managers.platform.HostPlatform.nginx_config_dir", conf_dir),
        patch.object(
            manager, "_stage_and_copy", side_effect=lambda content, target: target.write_text(content)
        ),
        patch("pilot.managers.nginx.run_command", side_effect=run),
        contextlib.suppress(CommandError),
    ):
        manager.apply_config(ssl_ready=False)
    return commands


def test_a_legacy_host_skips_the_privileged_catch_all_when_unchanged(tmp_path: Path) -> None:
    manager = NginxManager(_bench_with_site(tmp_path / "bench", _BASE_DATA))
    catchall = tmp_path / "00-bench-default.conf"
    catchall.write_text(manager._renderer.generate_server_config(Path("/usr/share/nginx/bench-error-pages")))

    commands = _legacy_apply(manager, tmp_path, nginx_test_fails=False)

    assert not any("install" in command for command in commands)


def test_a_legacy_host_restores_the_catch_all_nginx_rejects(tmp_path: Path) -> None:
    manager = NginxManager(_bench_with_site(tmp_path / "bench", _BASE_DATA))
    catchall = tmp_path / "00-bench-default.conf"
    catchall.write_text("previous")

    _legacy_apply(manager, tmp_path, nginx_test_fails=True)

    assert catchall.read_text() == "previous"


def test_removing_a_bench_from_nginx_does_not_ask_the_domain_provider(tmp_path: Path, monkeypatch) -> None:
    """A failing provider must not keep a dropped bench's routes in nginx."""
    from pilot.exceptions import DomainProviderError

    monkeypatch.setattr(NginxManager, "config_lock", _REAL_CONFIG_LOCK)
    monkeypatch.setattr("pilot.core.server.Server.benches_dir", tmp_path / "benches")
    manager = NginxManager(_bench_with_site(tmp_path, _BASE_DATA))

    with (
        patch(
            "pilot.core.adapters.domain_provider.DomainRouteProvider.proxy_servers",
            side_effect=DomainProviderError("provider is down"),
        ),
        patch.object(manager, "_unpublish") as unpublish,
        patch.object(manager, "reload"),
    ):
        manager.uninstall_config()

    unpublish.assert_called_once()


# --- search engines ---------------------------------------------------------


def test_only_the_admin_is_kept_out_of_search_engines(tmp_path: Path) -> None:
    data = copy.deepcopy(_BASE_DATA)
    data["admin"] = {"domain": "admin.example.com"}
    config = _renderer(tmp_path, data).generate_bench_config([(_BASE_SITE, [])], admin_ssl=False)

    admin_block = config[config.index("server_name admin.example.com;") :]
    site_block = config[: config.index("server_name admin.example.com;")]
    assert 'add_header X-Robots-Tag "noindex, nofollow" always;' in admin_block
    assert 'location = /robots.txt {\n        default_type text/plain;\n        return 200 "User-agent: *\\nDisallow: /\\n";' in admin_block
    assert "X-Robots-Tag" not in site_block
    assert "robots.txt" not in site_block


def _location_bodies(config: str, opening: str) -> list[str]:
    """The body of every `location` block whose first line starts with `opening`."""
    bodies = []
    start = config.find(opening)
    while start != -1:
        depth, end = 0, start
        for end in range(config.index("{", start), len(config)):
            depth += {"{": 1, "}": -1}.get(config[end], 0)
            if depth == 0:
                break
        bodies.append(config[start:end])
        start = config.find(opening, end)
    return bodies


def test_the_locations_that_read_sites_follow_no_symlinks_below_the_bench(tmp_path: Path) -> None:
    """nginx runs as the bench user, so a link that a workload makes in sites/ could reach any of its files."""
    renderer = _renderer(tmp_path, _SANDBOXED_DATA)
    _write_web_unit(renderer.bench)
    _app_folder(renderer)
    config = renderer.generate_bench_config([(_BASE_SITE, [])], admin_ssl=False)
    rule = f"disable_symlinks on from={renderer.bench.path};"

    for opening in ("location /assets/ {", "location /files/ {", "location ~* ^/files/"):
        bodies = _location_bodies(config, opening)
        assert bodies, opening
        assert all(rule in body for body in bodies), opening
    app_assets = _location_bodies(config, "location ^~ /assets/")
    assert app_assets
    assert all("disable_symlinks on from=" in body for body in app_assets)


def test_a_bench_without_the_sandbox_keeps_its_links(tmp_path: Path) -> None:
    """Its workload already reads what the bench user can, so a link gives it nothing, and links such as a
    storage folder under sites/<site>/public/files keep working."""
    data = {**_BASE_DATA, "production": {"enabled": True, "process_manager": "systemd", "sandbox": False}}
    renderer = _renderer(tmp_path, data)
    _app_folder(renderer)
    config = renderer.generate_bench_config([(_BASE_SITE, [])], admin_ssl=False)

    assert _location_bodies(config, "location ^~ /assets/frappe/")
    assert "disable_symlinks" not in config


def test_a_bench_whose_units_fell_back_to_no_sandbox_keeps_its_links(tmp_path: Path) -> None:
    """The host could not start a sandboxed unit, so systemd runs the workload without it."""
    renderer = _renderer(tmp_path, _SANDBOXED_DATA)
    _write_web_unit(renderer.bench, is_sandboxed=False)

    config = renderer.generate_bench_config([(_BASE_SITE, [])], admin_ssl=False)

    assert "disable_symlinks" not in config


def test_acme_and_the_embed_still_follow_symlinks(tmp_path: Path) -> None:
    """Their folders are outside the bench, so a workload cannot plant a link there. A server-wide rule would
    check the whole path from /, and a webroot behind a link would fail certificate renewal."""
    renderer = _renderer(tmp_path, _SANDBOXED_DATA)
    _write_web_unit(renderer.bench)
    config = renderer.generate_bench_config([(_BASE_SITE, [])], admin_ssl=False)

    assert "disable_symlinks" in config
    assert "\n    disable_symlinks" not in config
    for opening in ("location /.well-known/acme-challenge/ {", "location ^~ /_pilot/embed/"):
        bodies = _location_bodies(config, opening)
        assert bodies, opening
        assert not any("disable_symlinks" in body for body in bodies), opening


def _app_folder(renderer, name: str = "frappe") -> Path:
    public = renderer.bench.path / "apps" / name / name / "public"
    public.mkdir(parents=True)
    (public.parent.parent / ".git").mkdir()
    return public.parent.parent


def test_app_assets_are_served_from_their_real_folders(tmp_path: Path) -> None:
    renderer = _renderer(tmp_path)
    app = _app_folder(renderer)
    (app / "node_modules").mkdir()
    (app / "frappe" / "public" / "node_modules").symlink_to(app / "node_modules")
    bench_root = renderer.bench.path.resolve()

    assert renderer.get_asset_locations() == [
        ("/assets/frappe/", bench_root / "apps/frappe/frappe/public", bench_root),
        ("/assets/frappe/node_modules/", bench_root / "apps/frappe/node_modules", bench_root),
    ]
    config = renderer.generate_bench_config([(_BASE_SITE, [])], admin_ssl=False)
    assert f"location ^~ /assets/frappe/ {{\n        alias {bench_root}/apps/frappe/frappe/public/;" in config


def test_a_link_that_leaves_its_app_is_not_served(tmp_path: Path) -> None:
    renderer = _renderer(tmp_path)
    app = _app_folder(renderer)
    (tmp_path / "secrets").mkdir()
    (app / "frappe" / "public" / "leak").symlink_to(tmp_path / "secrets")
    (app / "frappe" / "public" / "file-leak").symlink_to(renderer.bench.path / "bench.toml")

    assert [url for url, _, _ in renderer.get_asset_locations()] == ["/assets/frappe/"]


@pytest.mark.parametrize("was_sandboxed, reloads", [(True, 0), (False, 1)])
def test_nginx_reloads_when_the_sandbox_was_turned_on_or_off(
    tmp_path: Path, was_sandboxed: bool, reloads: int
) -> None:
    """Assets unchanged, but the units were sandboxed or not since nginx last got its config."""
    manager = NginxManager(_make_bench(tmp_path, _SANDBOXED_DATA))
    _app_folder(manager._renderer)
    _write_web_unit(manager.bench, was_sandboxed)
    manager.include_path.parent.mkdir(parents=True)
    manager.include_path.write_text(manager._renderer.generate_bench_config([(_BASE_SITE, [])], admin_ssl=False))
    _write_web_unit(manager.bench)

    with patch.object(NginxManager, "reload_for_site_change") as reload:
        manager.reload_for_asset_change()

    assert reload.call_count == reloads


def test_nginx_does_not_reload_for_a_bench_without_sites(tmp_path: Path) -> None:
    """Asset locations are only in site blocks, so a config without sites never lists them."""
    manager = NginxManager(_make_bench(tmp_path, _SANDBOXED_DATA))
    _app_folder(manager._renderer)
    _write_web_unit(manager.bench)
    manager.include_path.parent.mkdir(parents=True)
    manager.include_path.write_text(manager._renderer.generate_bench_config([], admin_ssl=False))

    with patch.object(NginxManager, "reload_for_site_change") as reload:
        manager.reload_for_asset_change()

    reload.assert_not_called()


@pytest.mark.parametrize("is_current, reloads", [(True, 0), (False, 1)])
def test_nginx_reloads_only_when_an_apps_assets_are_missing(tmp_path: Path, is_current: bool, reloads: int) -> None:
    manager = NginxManager(_make_bench(tmp_path, _BASE_DATA))
    _app_folder(manager._renderer)
    manager.include_path.parent.mkdir(parents=True)
    current = manager._renderer.render_asset_locations() if is_current else ""
    manager.include_path.write_text(f"{current}    location @previous_bundles {{")

    with patch.object(NginxManager, "reload_for_site_change") as reload:
        manager.reload_for_asset_change()

    assert reload.call_count == reloads


def test_nginx_loads_the_first_asset_fallback_even_if_the_config_was_already_written(tmp_path: Path) -> None:
    manager = NginxManager(_make_bench(tmp_path, _SANDBOXED_DATA))
    _app_folder(manager._renderer)
    manager.include_path.parent.mkdir(parents=True)
    manager.include_path.write_text(
        manager._renderer.generate_bench_config([(_BASE_SITE, [])], admin_ssl=False)
    )

    with (
        patch.object(manager, "is_installed", return_value=True),
        patch.object(manager, "apply_config") as apply,
    ):
        manager.prepare_asset_fallback()
        manager.prepare_asset_fallback()

    apply.assert_called_once()


def test_nginx_skips_asset_reload_for_an_admin_only_vhost(tmp_path: Path) -> None:
    manager = NginxManager(_make_bench(tmp_path, _SANDBOXED_DATA))
    _app_folder(manager._renderer)
    manager.include_path.parent.mkdir(parents=True)
    manager.include_path.write_text("server { location /assets/ { proxy_pass http://localhost; } }")

    with (
        patch.object(manager, "is_installed", return_value=True),
        patch.object(manager, "apply_config") as apply,
        patch.object(manager, "reload_for_site_change") as reload,
    ):
        manager.prepare_asset_fallback()
        manager.reload_for_asset_change()

    apply.assert_not_called()
    reload.assert_not_called()
