"""Integration test for generated ModSecurity nginx config."""

from __future__ import annotations

import json
import shutil
import subprocess
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path

import pytest

from pilot.config import BenchConfig, WafConfig
from pilot.core.bench import Bench
from pilot.managers.nginx import NginxManager
from pilot.managers.waf import WafManager
from tests.integration.nginx_wrapper import catch_all_http_directives

pytestmark = pytest.mark.integration

_HTTP_PORT = 8974
_DATA: dict = {
    "bench": {"name": "test-bench", "python": "3.14"},
    "apps": [{"name": "frappe", "repo": "https://github.com/frappe/frappe", "branch": "version-16"}],
    "mariadb": {"root_password": "root"},
    "redis": {"cache_port": 13000, "queue_port": 11000},
}


@pytest.fixture(autouse=True)
def _require_waf():
    if shutil.which("nginx") is None:
        pytest.skip("nginx not on PATH")
    if not WafManager.is_installed():
        pytest.skip("ModSecurity module or CRS not installed")


def _make_bench(tmp_path: Path) -> Bench:
    config = BenchConfig._from_dict(_DATA)
    config.nginx.http_port = _HTTP_PORT
    config.waf = WafConfig(enabled=True, mode="DetectionOnly")
    bench = Bench(config, tmp_path)
    bench.create_directories()
    site = bench.sites_path / "site1.localhost"
    site.mkdir(parents=True, exist_ok=True)
    (site / "site_config.json").write_text("{}")
    return bench


def _wrapper_conf(tmp_path: Path, bench: Bench, include_conf: Path, module: str) -> Path:
    conf = tmp_path / "nginx.conf"
    conf.write_text(
        f"load_module {module};\n"
        f"pid {tmp_path}/nginx.pid;\n"
        f"error_log {tmp_path}/error.log;\n"
        "events {}\n"
        "http {\n"
        f"{catch_all_http_directives(bench)}"
        f"    access_log {tmp_path}/access.log;\n"
        f"    include {include_conf};\n"
        "}\n"
    )
    return conf


def test_generated_waf_config_passes_nginx_t(tmp_path: Path) -> None:
    bench = _make_bench(tmp_path)
    NginxManager(bench).generate_config(ssl_ready=False)

    nginx_dir = bench.config_path / "nginx"
    site_conf = (nginx_dir / "include.conf").read_text()
    assert "modsecurity on;" in site_conf

    conf = _wrapper_conf(tmp_path, bench, nginx_dir / "include.conf", WafManager.module_path())
    result = subprocess.run(
        ["nginx", "-t", "-p", str(tmp_path), "-c", str(conf)],
        capture_output=True,
        text=True,
    )
    assert result.returncode == 0, result.stderr


_WAF_PORT = 8975
_SQL = "1' or '1'='1"
_CARD = json.dumps({"doctype": "Number Card", "filters_json": '[["User","enabled","=","1",false]]'})
_XSS_DOC = '{"description": "onclick=alert(1)"}'
_SAVED_DOC = json.dumps({"doctype": "Sales Order", "items": [{"item_code": "A", "item_tax_rate": "{}"}]})
_NEW_ITEM = json.dumps({"doctype": "Item", "__islocal": 1, "name": "new-item-qrx2t1", "item_code": "A"})
_DYNAMIC_CARD = json.dumps(
    {
        "doctype": "Number Card",
        "dynamic_filters_json": '[["Sales Invoice","posting_date",">=","${frappe.datetime.get_today()}"]]',
    }
)
_POWERSHELL_DOC = json.dumps(
    {"doctype": "ToDo", "name": "abc", "description": "powershell -enc ZQBj ; Invoke-WebRequest http://x"}
)
_IMPORTABLE = json.dumps({"name": ["in", ["Downtime Entry", "Shipping Rule"]]}, separators=(",", ":"))
_FILTER_PAGE = "/desk/sales-order?name=" + urllib.parse.quote('["like","%a%"]')
_POSTHOG = "ph_phc_key_posthog=" + urllib.parse.quote(
    json.dumps({"distinct_id": "other.example.com", "$initial_person_info": {"r": "https://example.com/"}})
)


@pytest.fixture(scope="module")
def waf_url(tmp_path_factory):
    """An nginx that answers 200 to each request that the generated WAF rules let through."""
    path = tmp_path_factory.mktemp("waf")
    config = BenchConfig._from_dict(_DATA)
    config.waf = WafConfig(enabled=True, mode="On")
    bench = Bench(config, path)
    bench.create_directories()
    NginxManager(bench)._write_waf_files()
    conf = path / "nginx.conf"
    conf.write_text(
        f"load_module {WafManager.module_path()};\npid {path}/nginx.pid;\nerror_log {path}/error.log;\n"
        "events {}\nhttp {\naccess_log off;\n"
        f"server {{ listen {_WAF_PORT}; modsecurity on; "
        f"modsecurity_rules_file {bench.config_path}/modsecurity/main.conf; "
        f"location / {{ proxy_pass http://127.0.0.1:{_WAF_PORT + 1}; }} }}\n"
        f"server {{ listen {_WAF_PORT + 1}; location / {{ return 200 ok; }} }}\n}}\n"
    )
    command = ["nginx", "-p", str(path), "-c", str(conf)]
    subprocess.run(command, check=True)
    time.sleep(1)
    yield f"http://127.0.0.1:{_WAF_PORT}"
    subprocess.run([*command, "-s", "stop"], check=True)


def _get_status(
    url: str,
    method: str = "GET",
    content_type: str | None = None,
    cookie: str | None = None,
    referer: str | None = None,
    **fields: str,
) -> int:
    """Send `fields` in the body when there is a content type, otherwise in the query string."""
    encoded = urllib.parse.urlencode(fields)
    headers = {"Content-Type": content_type} if content_type else {}
    if cookie:
        headers["Cookie"] = cookie
    if referer:
        headers["Referer"] = referer
    if encoded and not content_type:
        url = f"{url}?{encoded}"
    body = encoded.encode() if content_type else None
    request = urllib.request.Request(url, data=body, method=method, headers=headers)
    try:
        with urllib.request.urlopen(request, timeout=5) as response:
            return response.status
    except urllib.error.HTTPError as error:
        return error.code


_FORM = "application/x-www-form-urlencoded"


@pytest.mark.parametrize(
    ("path", "options"),
    [
        ("/api/resource/User", {"fields": '["*"]'}),
        ("/api/method/get_list", {"method": "QUERY", "content_type": _FORM, "fields": '["*"]'}),
        ("/api/method/get_result", {"method": "POST", "content_type": _FORM, "doc": _CARD}),
        ("/api/method/frappe.model.utils.user_settings.save", {"method": "POST", "content_type": _FORM}),
        ("/socket.io/", {"method": "POST", "content_type": "text/plain"}),
        ("/socket.io/", {"sid": _SQL}),
        ("/login", {"cookie": _POSTHOG}),
        # A POSTed document body is stored data, not an attack.
        (
            "/api/method/frappe.desk.form.save.savedocs",
            {"method": "POST", "content_type": _FORM, "doc": _SQL},
        ),
        (
            "/api/method/frappe.desk.form.save.savedocs",
            {"method": "POST", "content_type": _FORM, "doc": _XSS_DOC},
        ),
        # The Frappe 16 desk reads with QUERY and sends the open document in `doc`.
        (
            "/api/method/get_round_off_applicable_accounts",
            {"method": "QUERY", "content_type": _FORM, "doc": _SAVED_DOC},
        ),
        (
            "/api/method/frappe.www.printview.get_html_and_style",
            {"method": "POST", "content_type": _FORM, "doc": _SAVED_DOC},
        ),
        (
            "/api/method/frappe.desk.form.save.savedocs",
            {"method": "POST", "content_type": _FORM, "doc": _NEW_ITEM},
        ),
        (
            "/api/method/frappe.desk.doctype.number_card.number_card.get_result",
            {"method": "QUERY", "content_type": _FORM, "doc": _DYNAMIC_CARD},
        ),
        (
            "/api/method/frappe.desk.doctype.number_card.number_card.get_percentage_difference",
            {"method": "QUERY", "content_type": _FORM, "doc": _DYNAMIC_CARD},
        ),
        ("/desk/user/someone@example.com", {}),
        # Data Import's Document Type field filters on every doctype the user can import.
        (
            "/api/method/frappe.desk.search.search_link",
            {"method": "QUERY", "content_type": _FORM, "filters": _IMPORTABLE},
        ),
    ],
)
def test_waf_accepts_frappe_requests(waf_url: str, path: str, options: dict) -> None:
    assert _get_status(waf_url + path, **options) == 200


@pytest.mark.parametrize(
    ("path", "options"),
    [
        ("/api/resource/User", {"fields": _SQL}),
        ("/api/resource/User", {"other": '["*"]'}),
        # A non-doc argument, and a query-string `doc`, still get the checks.
        (
            "/api/method/frappe.desk.form.save.savedocs",
            {"method": "POST", "content_type": _FORM, "other": _SQL},
        ),
        ("/api/method/get_result", {"doc": _SQL}),
        # Print rendering uses `doc` without a save, so it keeps the checks on every route to it.
        (
            "/api/method/frappe.utils.print_format.download_pdf",
            {"method": "POST", "content_type": _FORM, "doc": _XSS_DOC},
        ),
        (
            "/api/v2/method/frappe.www.printview.get_html_and_style",
            {"method": "POST", "content_type": _FORM, "doc": _SQL},
        ),
        (
            "/api/method/frappe.utils.print_format%2Edownload_pdf",
            {"method": "POST", "content_type": _FORM, "doc": _SQL},
        ),
        ("/api/method/get_result", {"method": "POST", "content_type": "text/plain"}),
        ("/api/%2e%2e/backup.sql", {}),
        ("/backup.sql", {}),
        ("/socket.io/", {"q": _SQL}),
        ("/api/resource/User", {"filters": '{"$in": [1]}'}),
        ("/login", {"cookie": "note=<script>alert(1)</script>"}),
        ("/files/backup.sql", {}),
        # A saved document keeps the PowerShell check.
        (
            "/api/method/frappe.desk.form.save.savedocs",
            {"method": "POST", "content_type": _FORM, "doc": _POWERSHELL_DOC},
        ),
        (
            "/api/method/frappe.desk.doctype.number_card.number_card.get_result",
            {"method": "QUERY", "content_type": _FORM, "doc": _POWERSHELL_DOC},
        ),
        # Only the filters of search_link skip the Unix command check.
        (
            "/api/method/frappe.desk.search.search_link",
            {"method": "QUERY", "content_type": _FORM, "txt": _IMPORTABLE},
        ),
        (
            "/api/method/frappe.client.get_list",
            {"method": "QUERY", "content_type": _FORM, "filters": _IMPORTABLE},
        ),
        # Only a Referer from the site's own desk skips the libinjection SQL check.
        ("/api/method/ping", {"referer": "http://evil.example/desk?q=" + urllib.parse.quote(_SQL)}),
        ("/api/method/ping", {"referer": f"http://127.0.0.1:{_WAF_PORT}/blog?q=" + urllib.parse.quote(_SQL)}),
    ],
)
def test_waf_keeps_the_other_checks(waf_url: str, path: str, options: dict) -> None:
    assert _get_status(waf_url + path, **options) == 403


def test_waf_checks_fields_that_is_sent_twice(waf_url: str) -> None:
    query = urllib.parse.urlencode([("fields", '["*"]'), ("fields", _SQL)])
    assert _get_status(f"{waf_url}/api/resource/User?{query}") == 403


def test_waf_accepts_list_filters_in_a_desk_referer(waf_url: str) -> None:
    assert (
        _get_status(f"{waf_url}/api/method/frappe.desk.reportview.get", referer=waf_url + _FILTER_PAGE) == 200
    )
