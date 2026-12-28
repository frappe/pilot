import json
import os
import re

ACCESS_HEADER = "X-Pilot-Access"


def decide(access, method, path):
    """Who can open a request, and the index of the first rule that matches (None for the default)."""
    for index, rule in enumerate(access["rules"]):
        if rule.get("enabled", True) and all(
            matches(condition, method, path, rule["access"] == "vpn") for condition in rule["conditions"]
        ):
            return {"access": rule["access"], "rule": index}
    return {"access": access["default"], "rule": None}


def matches(condition, method, path, is_closing=False):
    """Whether a request passes one condition. HEAD counts as GET, and a slash at the end is ignored.
    Patterns are ASCII, as in nginx. A rule that closes a page also closes its other paths."""
    operator, value = condition["operator"], condition["value"]
    if condition["field"] == "method":
        return (("GET" if method == "HEAD" else method) == value) == (operator == "is")
    if operator == "matches":
        return re.search(value, path, re.ASCII) is not None
    if is_closing:
        if not has_api_version(value):
            path, value = without_api_version(path), without_api_version(value)
        path, value = page_of(path), page_of(value)
        operator = "is_or_under" if is_api_method(value) else operator
    path, value = path.rstrip("/"), value.rstrip("/")
    return path == value or (operator == "is_or_under" and path.startswith(value + "/"))


def page_of(path):
    """The page that Frappe opens for a path: /desk for /desk.html, /desk.md, /desk/index and /Desk.
    An API method is not a page, so its name stays complete."""
    # The lower() of bytes changes only A to Z, as nginx does.
    path = path.encode().lower().decode()
    if is_api_method(path):
        return path.rstrip("/")
    # Read from the end, so a long path costs one pass.
    ending = re.match(r"(?:/|lmth\.|dm\.|xedni/)*", path[::-1]).end()
    return path[: len(path) - ending]


def has_api_version(path):
    """Whether a path names a version of the API that /api alone does not mean. Frappe answers /api/x as
    /api/v1/x."""
    return re.match(r"/api/v(?!1(?:/|$))[0-9]+(?:/|$)", path, re.IGNORECASE) is not None


def without_api_version(path):
    """The path with /api in place of /api/v1, /api/v2 and so on."""
    return re.sub(r"^/api/v[0-9]+(?=/|$)", "/api", path, flags=re.IGNORECASE)


def is_api_method(path):
    """Whether a path names an API method. Frappe runs the method x for every path under /api/method/x."""
    return re.match(r"/api/(?:v[0-9]+/)?method(?:/|$)", path, re.IGNORECASE) is not None


def check_command(request):
    """Refuse a `cmd` that the site's VPN rules do not open to this visitor.

    Frappe runs the method named in `cmd` from the query or the body before it looks at the path, so a
    path that is open to everyone would open every API method. nginx cannot read the body, so this
    checks `cmd` as the path /api/method/<cmd>."""
    import frappe

    command = frappe.local.form_dict.get("cmd")
    if not command or request.headers.get(ACCESS_HEADER) == "vpn":
        return
    # Read from disk, because Frappe caches the site config for a minute.
    with open(os.path.join(frappe.local.site_path, "site_config.json")) as config_file:
        access = json.load(config_file).get("vpn_access")
    if access and decide(access, request.method, f"/api/method/{command}")["access"] != "everyone":
        frappe.throw("Connect to the VPN to use this.", frappe.PermissionError)


def install():
    """Check `cmd` on each request, when Frappe has the form and before it signs a user in. Safe to run again."""
    import frappe.app

    start_session = frappe.app.HTTPRequest
    if getattr(start_session, "is_guarded", False):
        return

    def guarded_http_request():
        """Check `cmd`, then start the session of the request."""
        check_command(frappe.local.request)
        return start_session()

    guarded_http_request.is_guarded = True
    frappe.app.HTTPRequest = guarded_http_request


if __name__ == "__main__":
    import runpy
    import sys

    # `python file.py module args` in place of `python -m module args`.
    sys.path[0] = os.getcwd()
    sys.argv = sys.argv[1:]
    install()
    runpy.run_module(sys.argv[0], run_name="__main__", alter_sys=True)
