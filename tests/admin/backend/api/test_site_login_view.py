from __future__ import annotations

import json
import threading
from pathlib import Path
from unittest.mock import patch

from tests.admin.backend.test_admin_app import _client


def _write_site(bench_root: Path, name: str = "s.localhost", **config) -> None:
    site_path = bench_root / "sites" / name
    site_path.mkdir(parents=True)
    (site_path / "site_config.json").write_text(json.dumps(config))


def test_create_login_link_returns_url_with_sid(tmp_path: Path) -> None:
    bench_root = tmp_path / "benches" / "current"
    client = _client(bench_root)
    _write_site(bench_root)

    with patch(
        "pilot.core.site.login.SiteLogin.create_session",
        return_value="frappe-session-id",
    ) as create_session:
        response = client.post("/api/v1/sites/s.localhost/login")

    assert response.status_code == 201
    body = response.get_json()
    assert response.headers["Location"] == body["url"]
    assert response.headers["Cache-Control"] == "no-store"
    assert body["url"] == "http://s.localhost:8000/?sid=frappe-session-id"
    create_session.assert_called_once_with("Administrator", "")


def test_create_login_link_resolves_a_renamed_sites_old_hostname(tmp_path: Path) -> None:
    bench_root = tmp_path / "benches" / "current"
    client = _client(bench_root)
    _write_site(bench_root, "new.localhost", domains=["old.localhost"])

    with patch(
        "pilot.core.site.login.SiteLogin.create_session",
        return_value="frappe-session-id",
    ):
        response = client.post("/api/v1/sites/old.localhost/login")

    assert response.status_code == 201
    assert response.get_json()["url"] == "http://new.localhost:8000/?sid=frappe-session-id"


def test_create_login_link_hints_when_the_host_does_not_resolve(tmp_path: Path) -> None:
    bench_root = tmp_path / "benches" / "current"
    client = _client(bench_root)
    _write_site(bench_root, "erp.example.test")

    with (
        patch(
            "pilot.core.site.login.SiteLogin.create_session",
            return_value="frappe-session-id",
        ),
        patch("pilot.core.site.login.socket.getaddrinfo", side_effect=OSError),
    ):
        response = client.post("/api/v1/sites/erp.example.test/login")

    assert response.status_code == 201
    hint = response.get_json()["hint"]
    assert "erp.example.test" in hint
    assert "/etc/hosts" in hint


def test_create_login_link_omits_the_hint_for_localhost_names(tmp_path: Path) -> None:
    bench_root = tmp_path / "benches" / "current"
    client = _client(bench_root)
    _write_site(bench_root)

    with patch(
        "pilot.core.site.login.SiteLogin.create_session",
        return_value="frappe-session-id",
    ):
        response = client.post("/api/v1/sites/s.localhost/login")

    assert response.status_code == 201
    assert "hint" not in response.get_json()


def test_site_detail_exposes_the_served_url(tmp_path: Path) -> None:
    bench_root = tmp_path / "benches" / "current"
    client = _client(bench_root)
    _write_site(bench_root)

    detail = client.get("/api/v1/sites/s.localhost").get_json()

    assert detail["url"] == "http://s.localhost:8000"


def test_login_link_rejects_missing_and_symlinked_sites(tmp_path: Path) -> None:
    bench_root = tmp_path / "benches" / "current"
    client = _client(bench_root)
    outside = tmp_path / "outside"
    _write_site(outside, "linked.localhost")
    sites = bench_root / "sites"
    sites.mkdir()
    (sites / "linked.localhost").symlink_to(
        outside / "sites" / "linked.localhost",
        target_is_directory=True,
    )

    missing = client.post("/api/v1/sites/missing.localhost/login")
    linked = client.post("/api/v1/sites/linked.localhost/login")

    assert missing.status_code == linked.status_code == 404


def test_a_login_token_naming_an_email_signs_that_user_in() -> None:
    from admin.backend.internal.session import Session

    claims = {"scope": "site", "sub": "asha@example.com", "name": "Asha Rao"}

    assert Session.get_login_user(claims) == ("asha@example.com", "Asha Rao")


def test_a_login_token_without_an_email_signs_administrator_in() -> None:
    from admin.backend.internal.session import Session

    for claims in ({"sub": "admin"}, {"sub": "not an email"}, {}, None):
        assert Session.get_login_user(claims) == ("Administrator", "")


def _login(
    client, body: dict | None = None, sid: str | None = "frappe-session-id", user=("Administrator", "")
):
    """Post a login, then wait for the alert thread so its event can be asserted."""
    with (
        patch("pilot.core.site.login.SiteLogin.create_session", return_value=sid),
        patch("admin.backend.internal.session.Session.get_login_user", return_value=user),
        patch("pilot.core.bench.Bench.audit_action") as audit,
        patch("pilot.core.notification.events.raise_event") as raise_event,
    ):
        response = client.post("/api/v1/sites/s.localhost/login", json=body)
        for thread in threading.enumerate():
            if thread.name == "site-admin-login":
                thread.join()
    return response, audit, raise_event


def test_a_login_is_audited_and_raised_with_its_reason(tmp_path: Path) -> None:
    bench_root = tmp_path / "benches" / "current"
    client = _client(bench_root)
    _write_site(bench_root)

    response, audit, raise_event = _login(client, {"reason": "  Investigating ticket 42 "})

    assert response.status_code == 201
    audit.assert_called_once_with(
        "admin_login",
        {
            "site": "s.localhost",
            "user": "Administrator",
            "reason": "Investigating ticket 42",
        },
    )
    event = raise_event.call_args.kwargs
    assert event["event"] == "site_admin_login"
    assert event["message"] == "Administrator logged in to s.localhost. Reason: Investigating ticket 42"


def test_a_failed_login_is_neither_audited_nor_raised(tmp_path: Path) -> None:
    bench_root = tmp_path / "benches" / "current"
    client = _client(bench_root)
    _write_site(bench_root)

    response, audit, raise_event = _login(client, sid=None)

    assert response.status_code == 503
    audit.assert_not_called()
    raise_event.assert_not_called()


def test_a_reason_that_is_not_short_text_is_rejected(tmp_path: Path) -> None:
    bench_root = tmp_path / "benches" / "current"
    client = _client(bench_root)
    _write_site(bench_root)

    for reason in (42, "x" * 501):
        response, _, raise_event = _login(client, {"reason": reason})
        assert response.status_code == 422
        raise_event.assert_not_called()


def test_a_login_names_the_central_member_who_signed_in(tmp_path: Path) -> None:
    from admin.backend.internal.session import Session
    from pilot.core.bench import Bench

    bench_root = tmp_path / "benches" / "current"
    client = _client(bench_root)
    client.set_cookie("sid", Session(Bench(bench_root)).issue_session_token(email="jane@example.com")[0])
    _write_site(bench_root)

    _, audit, raise_event = _login(client)

    assert audit.call_args.args[1]["user"] == "jane@example.com"
    assert raise_event.call_args.kwargs["message"] == "jane@example.com logged in to s.localhost."


def test_a_login_as_a_named_user_is_neither_audited_nor_raised(tmp_path: Path) -> None:
    bench_root = tmp_path / "benches" / "current"
    client = _client(bench_root)
    _write_site(bench_root)

    response, audit, raise_event = _login(client, user=("asha@example.com", "Asha Rao"))

    assert response.status_code == 201
    audit.assert_not_called()
    raise_event.assert_not_called()
