"""The VPN rules in a real nginx, with a small server in place of Frappe and the Admin."""

from __future__ import annotations

import http.client
import itertools
import json
import os
import shutil
import socket
import subprocess
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch
from urllib.parse import unquote

import pytest

from pilot.config import BenchConfig
from pilot.config.central import HostnameAlias
from pilot.config.site_access import SiteAccess
from pilot.config.vpn import VpnConfig, VpnNetwork, WireGuardTunnel
from pilot.core.bench import Bench
from pilot.managers import nginx as nginx_module
from pilot.managers.nginx import NginxManager

pytestmark = pytest.mark.skipif(not shutil.which("nginx"), reason="nginx is not installed")

VPN_DEVICE = "10.8.0.7"
VISITOR = "203.0.113.50"


def _rule(access: str, *conditions: tuple[str, str, str]) -> dict:
    return {
        "name": "",
        "access": access,
        "conditions": [{"field": f, "operator": o, "value": v} for f, o, v in conditions],
    }


PRIVATE_SITE = {
    "default": "vpn",
    "rules": [
        _rule("everyone", ("path", "is", "/api/method/pay.hook"), ("method", "is", "POST")),
        _rule("vpn", ("path", "is_or_under", "/shop/admin")),
        _rule("everyone", ("path", "is_or_under", "/shop")),
        _rule("everyone", ("path", "matches", r'^/feeds/[a-z"-]+\.xml$'), ("method", "is", "GET")),
    ],
}
PUBLIC_SITE = {
    "default": "everyone",
    "rules": [
        _rule("vpn", ("path", "is", "/desk")),
        _rule("vpn", ("path", "is_or_under", "/reports.html")),
        _rule("vpn", ("path", "is", "/Überblick")),
        _rule("vpn", ("path", "is_or_under", "/api/method/pay")),
        _rule("vpn", ("path", "is", "/api/v2/method/refund")),
        _rule("vpn", ("path", "is", "/api/method/login.as")),
        _rule("vpn", ("path", "is", "/api/method/report.html")),
        _rule("vpn", ("path", "is", "/api/method/index")),
        _rule("vpn", ("path", "is", "/api/v1/method/first")),
    ],
}


class EchoHandler(BaseHTTPRequestHandler):
    """Answers with what reached the application."""

    def _answer(self) -> None:
        sent = self.rfile.read(int(self.headers.get("Content-Length") or 0)).decode()
        received = {
            "path": self.path,
            "access": self.headers.get("X-Pilot-Access"),
            "ip": self.headers["X-Real-IP"],
        }
        body = json.dumps(received | ({"sent": sent} if sent else {}))
        self.send_response(200)
        self.end_headers()
        if self.command != "HEAD":
            self.wfile.write(body.encode())

    do_GET = do_POST = do_HEAD = _answer

    def log_message(self, *args) -> None:
        pass


# Outside the range for client connections, and different for each test worker. Else another program can take
# the port before nginx does.
PORTS = itertools.count(20000 + int(os.environ.get("PYTEST_XDIST_WORKER", "gw0")[2:]) * 100)


def _free_port() -> int:
    for port in PORTS:
        with socket.socket() as sock:
            if sock.connect_ex(("127.0.0.1", port)) != 0:
                return port
    raise AssertionError("no free port")


class Edge:
    """A running nginx. The test plays the edge proxy, so it can set the address of the visitor."""

    def __init__(self, port: int, tunnel_port: int) -> None:
        self.port, self.tunnel_port = port, tunnel_port

    def request(
        self,
        path: str,
        method: str = "GET",
        ip: str = VISITOR,
        host: str = "private.test",
        source: str = "127.0.0.1",
        body: str | None = None,
        **headers,
    ):
        connection = http.client.HTTPConnection("127.0.0.1", self.port, timeout=5, source_address=(source, 0))
        connection.request(method, path, body=body, headers={"Host": host, "X-Forwarded-For": ip, **headers})
        return self._read(connection)

    def through_tunnel(self, path: str, host: str = "private.test"):
        with socket.create_connection(("127.0.0.1", self.tunnel_port), timeout=5) as sock:
            sock.sendall(f"PROXY TCP4 {VPN_DEVICE} 10.8.0.12 5000 80\r\n".encode())
            sock.sendall(f"GET {path} HTTP/1.1\r\nHost: {host}\r\nConnection: close\r\n\r\n".encode())
            response = http.client.HTTPResponse(sock)
            response.begin()
            return SimpleNamespace(status=response.status, body=response.read().decode())

    @staticmethod
    def _read(connection):
        response = connection.getresponse()
        return SimpleNamespace(status=response.status, body=response.read().decode())


@pytest.fixture(scope="module")
def edge(tmp_path_factory):
    tmp_path = tmp_path_factory.mktemp("edge")
    backend = ThreadingHTTPServer(("127.0.0.1", 0), EchoHandler)
    threading.Thread(target=backend.serve_forever, daemon=True).start()
    port, tunnel_port, https_port = _free_port(), _free_port(), _free_port()
    tunnel = SimpleNamespace(http=f"127.0.0.1:{tunnel_port}", https=f"127.0.0.1:{_free_port()}")

    bench = _bench(tmp_path / "bench", backend.server_port, port, https_port)
    with (
        patch.object(nginx_module, "TUNNEL_LISTEN", tunnel),
        patch.object(NginxManager, "serviceable_tls_domains", return_value=[]),
    ):
        manager = NginxManager(bench)
        manager._renderer._proxy_servers_cache = ["127.0.0.1"]
        manager.generate_config()
        server_config = manager._renderer.generate_server_config(bench.config_path / "nginx" / "error_pages")
    process = _start_nginx(tmp_path, server_config, manager.include_path, port)
    yield Edge(port, tunnel_port)
    process.terminate()
    process.wait(timeout=10)
    backend.shutdown()


def _bench(root: Path, backend_port: int, port: int, https_port: int) -> Bench:
    config = BenchConfig._from_dict(
        {
            "bench": {
                "name": "test-bench",
                "python": "3.14",
                "http_port": backend_port,
                "socketio_port": backend_port,
            },
            "apps": [{"name": "frappe", "repo": "https://github.com/frappe/frappe", "branch": "version-16"}],
            "admin": {"domain": "pilot.test", "port": backend_port - 1, "is_vpn_only": True},
        }
    )
    config.nginx.http_port, config.nginx.https_port = port, https_port
    key = "A" * 43 + "="
    config.vpn = VpnConfig(
        networks=[VpnNetwork("Office", f"{VPN_DEVICE}/32")],
        wireguard=WireGuardTunnel("Home", "10.8.0.12", key, key, "vpn.test:51820", ["10.8.0.0/24"]),
    )
    config.central.enabled = True
    config.central.hostname_aliases = [
        HostnameAlias("site", "site-*.zone.test", "private.test", True),
        HostnameAlias("site", "open-*.zone.test", "open.test", False),
        HostnameAlias("admin", "admin-*.zone.test", "pilot.test", False),
        HostnameAlias("admin", "old-*.zone.test", "pilot.test", True),
    ]
    config.letsencrypt.webroot_path = root / "acme"
    challenge = root / "acme" / ".well-known" / "acme-challenge"
    challenge.mkdir(parents=True)
    (challenge / "token").write_text("certificate check")
    (root / "logs").mkdir()
    for name, access in (("private.test", PRIVATE_SITE), ("public.test", PUBLIC_SITE), ("open.test", None)):
        (root / "sites" / name).mkdir(parents=True)
        (root / "sites" / name / "site_config.json").write_text(
            json.dumps({"vpn_access": access} if access else {})
        )
    return Bench(config, root)


def _start_nginx(tmp_path: Path, server_config: str, include: Path, port: int) -> subprocess.Popen:
    # A test host may have no IPv6.
    (tmp_path / "server.conf").write_text(server_config)
    temporary = "".join(
        f"{name}_temp_path {tmp_path}/{name};"
        for name in ("client_body", "proxy", "fastcgi", "uwsgi", "scgi")
    )
    (tmp_path / "nginx.conf").write_text(
        f"daemon off; pid {tmp_path}/nginx.pid; error_log {tmp_path}/error.log;\nevents {{}}\n"
        f"http {{ access_log off; {temporary}\ninclude {tmp_path}/server.conf;\ninclude {include};\n}}\n"
    )
    process = subprocess.Popen(["nginx", "-p", str(tmp_path), "-c", str(tmp_path / "nginx.conf")])
    for _ in range(100):
        if process.poll() is not None:
            pytest.fail("nginx stopped. Its output says why.")
        with socket.socket() as sock:
            if sock.connect_ex(("127.0.0.1", port)) == 0:
                return process
        time.sleep(0.05)
    pytest.fail("nginx did not start")


REQUESTS = [
    # method, path, may a visitor open it
    ("POST", "/api/method/pay.hook", True),
    ("GET", "/api/method/pay.hook", False),
    ("POST", "/api/method/pay.hook.other", False),
    ("GET", "/shop", True),
    ("HEAD", "/shop/", True),
    ("GET", "/shop/cart?next=/../desk", True),
    ("GET", "/shopadmin", False),
    # A rule that opens a path is exact.
    ("GET", "/shop.html", False),
    ("GET", "/Shop", False),
    ("GET", "/shop/Admin.html", False),
    ("GET", "/shop/admin/orders", False),
    ("GET", "/shop/%61dmin", False),
    ("GET", "/feeds/a%22b.xml", True),
    ("HEAD", "/feeds/all.xml", True),
    ("POST", "/feeds/all.xml", False),
    ("GET", "/feeds/all.xml%0a", False),
    ("GET", "/", False),
    ("GET", "/api/method/frappe.client.get_list", False),
    # nginx reads these as /shop, and Frappe gets the raw path.
    ("GET", "/desk/../shop", False),
    ("GET", "/api/resource/User/%2e%2e/%2e%2e/%2e%2e/shop", False),
    ("GET", "/desk%2f..%2fshop", False),
    ("GET", "/shop/.well-known/acme-challenge/../../../desk", False),
    ("GET", "/_errors/403.html", None),
]


@pytest.mark.parametrize(("method", "path", "is_open"), REQUESTS)
def test_visitor_opens_only_public_requests(edge: Edge, method: str, path: str, is_open: bool | None) -> None:
    status = edge.request(path, method).status

    assert status == {True: 200, False: 403, None: 404}[is_open]


@pytest.mark.parametrize(("method", "path", "is_open"), [entry for entry in REQUESTS if entry[2] is not None])
def test_vpn_device_opens_every_request(edge: Edge, method: str, path: str, is_open: bool) -> None:
    assert edge.request(path, method, ip=VPN_DEVICE).status == 200


def test_rules_agree_with_the_python_check(edge: Edge) -> None:
    # The Test button and the `cmd` check use the Python one.
    access = SiteAccess.from_dict(PRIVATE_SITE)
    for method, path, _ in REQUESTS:
        if "%" in path or ".." in path or "_errors" in path:
            continue
        expected = 200 if access.decide(method, path.split("?")[0])["access"] == "everyone" else 403
        assert edge.request(path, method).status == expected, (method, path)


def test_only_the_edge_proxy_reaches_a_site(edge: Edge) -> None:
    def direct(path: str) -> int:
        return edge.request(path, host="open.test", source="127.0.0.2").status

    assert direct("/desk") == 403
    assert direct("/.well-known/acme-challenge/token") == 200
    assert direct("/.well-known/acme-challenge/missing") == 404
    # nginx reads this as /desk, so the certificate exception must not let it in.
    assert direct("/.well-known/acme-challenge/../../desk") == 403


def test_visitor_sees_the_vpn_page(edge: Edge) -> None:
    assert "Connect to the VPN to open this page" in edge.request("/desk").body


@pytest.mark.parametrize("host", ["private.test", "public.test", "pilot.test"])
def test_certificate_path_is_open(edge: Edge, host: str) -> None:
    path = "/.well-known/acme-challenge/"

    assert edge.request(path + "token", host=host).body == "certificate check"
    assert edge.request(path + "missing", host=host).status == 404


@pytest.mark.parametrize(
    ("path", "status"),
    [
        ("/", 200),
        ("/desk", 403),
        ("/desk/", 403),
        ("/desk/user", 200),
        ("/desk%20", 403),
        ("/%20desk", 403),
        ("//desk", 403),
        # Frappe opens the same page for each of these.
        ("/desk.html", 403),
        ("/desk.md", 403),
        ("/desk/index", 403),
        ("/desk/index.html/", 403),
        ("/Desk", 403),
        ("/desktop", 200),
        ("/desk.htmlx", 200),
        ("/reports", 403),
        ("/%C3%9Cberblick", 403),
        ("/%C3%9CBERBLICK.html", 403),
        ("/reports/2026", 403),
        ("/reports-public", 200),
        ("/api/method/pay", 403),
        ("/api/v1/method/pay", 403),
        ("/api/v2/method/pay/x", 403),
        ("/api/v2/method/refund", 403),
        # Frappe runs the method and ignores what follows it.
        ("/api/v2/method/refund/x", 403),
        ("/api/method/login.as/x", 403),
        ("/api/v1/method/login.as/x.html", 403),
        ("/api/method/login.assist", 200),
        ("/api/method/report.html/x", 403),
        ("/api/method/index", 403),
        ("/api/method/first", 403),
        ("/api/v1/method/first", 403),
        ("/api/method/refund", 200),
        ("/api/method/report", 200),
        ("/api/method/payment", 200),
    ],
)
def test_public_site_closes_one_path(edge: Edge, path: str, status: int) -> None:
    assert edge.request(path, host="public.test").status == status
    decision = SiteAccess.from_dict(PUBLIC_SITE).decide("GET", unquote(path).replace(" ", "").replace("//", "/"))
    assert decision["access"] == ("everyone" if status == 200 else "vpn")


def test_application_learns_who_is_on_the_vpn(edge: Edge) -> None:
    def seen(**kwargs) -> dict:
        return json.loads(edge.request("/shop", **kwargs).body)

    # A visitor cannot claim it with a header.
    assert seen(**{"X-Pilot-Access": "vpn"}) == {"path": "/shop", "access": "public", "ip": VISITOR}
    assert seen(ip=VPN_DEVICE)["access"] == "vpn"
    assert seen(host="open.test", **{"X-Pilot-Access": "vpn"})["access"] == "public"


@pytest.mark.parametrize("host", ["public.test", "open-a1.zone.test"])
def test_realtime_learns_who_is_on_the_vpn(edge: Edge, host: str) -> None:
    # Lite mode serves realtime and every page from one process.
    forged = {"X-Pilot-Access": "vpn", "X-Real-IP": VPN_DEVICE}
    seen = json.loads(edge.request("/socket.io-page?cmd=pay", host=host, **forged).body)

    assert (seen["access"], seen["ip"]) == ("public", VISITOR)


def test_tunnel_opens_every_site_with_the_device_address(edge: Edge) -> None:
    response = edge.through_tunnel("/desk")

    assert json.loads(response.body) == {"path": "/desk", "access": "vpn", "ip": VPN_DEVICE}
    assert edge.through_tunnel("/", host="unknown.test").status == 404


@pytest.mark.parametrize(
    ("path", "headers", "status"),
    [
        ("/", {}, 403),
        ("/api/v1/settings", {}, 403),
        ("/api/v1/settings", {"Cookie": "sid=token"}, 403),
        ("/api/v1/health", {}, 200),
        # The Admin checks the token.
        ("/api/v1/settings", {"Authorization": "Bearer token"}, 200),
        ("/login", {"Authorization": "Bearer token"}, 403),
    ],
)
def test_pilot_behind_the_vpn(edge: Edge, path: str, headers: dict, status: int) -> None:
    assert edge.request(path, host="pilot.test", **headers).status == status
    assert edge.request(path, host="pilot.test", ip=VPN_DEVICE, **headers).status == 200


def test_pilot_behind_the_vpn_closes_its_sign_in_on_sites(edge: Edge) -> None:
    assert edge.request("/_pilot/login", host="open.test").status == 403
    assert edge.request("/_pilot/login", host="open.test", ip=VPN_DEVICE).status == 200


@pytest.mark.parametrize(
    ("host", "path", "status"),
    [
        ("admin-a1.zone.test", "/api/v1/settings", 200),
        ("old-a1.zone.test", "/api/v1/settings", 301),
        ("open-a1.zone.test", "/_pilot/login", 200),
    ],
)
def test_alias_of_pilot_opens_only_on_the_vpn(edge: Edge, host: str, path: str, status: int) -> None:
    assert edge.request(path, host=host, ip=VPN_DEVICE).status == status
    assert edge.request(path, host=host).status == 403
    # Only the edge proxy can say who the client is.
    assert edge.request(path, host=host, ip=VPN_DEVICE, source="127.0.0.2").status == 403


def test_readiness_check_of_an_alias_carries_no_command(edge: Edge) -> None:
    path = "/api/method/ping?cmd=frappe.client.get_list"
    answer = edge.request(path, method="POST", host="site-a1.zone.test", body="cmd=frappe.client.get_list")

    assert answer.status == 200
    received = json.loads(answer.body)
    assert received["path"] == "/api/method/ping"
    assert "sent" not in received
