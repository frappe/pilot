"""Tests for what makes an online update go back to the old release."""

from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest

from pilot.core.bench import Bench
from pilot.core.bench.release_check import BrokenReleaseError, ReleaseCheck
from pilot.exceptions import CommandError
from tests.pilot.managers.test_managers_extra import make_bench

OLD, NEW = 8111, 8000
SAVE = "POST /api/suite/writer/documents/{}/body"


@pytest.fixture
def check(tmp_path: Path) -> ReleaseCheck:
    check = ReleaseCheck(make_bench(tmp_path))
    check.poll_seconds = 0
    return check


def log(check: ReleaseCheck, request: str, status: int, count: int = 1, host: str = "a.localhost") -> None:
    with check.log_path.open("a") as file:
        for number in range(count):
            line = request.format(f"doc{number}")
            file.write(f'1.2.3.4 [23/Dec/2026:06:36:32 +0000] "{line}" {status} "{host}" 0.006\n')


def serve(check: ReleaseCheck, monkeypatch, answers: dict[int, tuple[int, str]]) -> None:
    monkeypatch.setattr(check, "fetch", lambda port, site, path: answers[port])


def test_an_endpoint_that_starts_to_fail_breaks_the_release(check: ReleaseCheck) -> None:
    log(check, SAVE, 200, 50)
    log(check, "GET /home", 200, 500)
    switched_at = check.log_size
    log(check, "GET /home", 200, 500)
    log(check, SAVE, 500, 5)

    with pytest.raises(BrokenReleaseError, match=r"5 of 5 .* POST /api/suite/writer/documents/\*/body"):
        check.watch(switched_at, 0)


@pytest.mark.parametrize(
    ("before", "after"),
    [
        pytest.param([], [(SAVE, 500, 4)], id="too few to tell"),
        pytest.param([(SAVE, 500, 20)], [(SAVE, 500, 20)], id="failed before the update too"),
        pytest.param([], [(SAVE, 503, 20)], id="busy"),
        pytest.param([], [(SAVE, 403, 20)], id="refused"),
        pytest.param([], [(SAVE, 500, 9), (SAVE, 200, 91)], id="a few of many"),
    ],
)
def test_other_failures_do_not_break_the_release(check: ReleaseCheck, before: list, after: list) -> None:
    for request in before:
        log(check, *request)
    switched_at = check.log_size
    for request in after:
        log(check, *request)

    check.watch(switched_at, 0)


def test_failures_spread_over_many_endpoints_break_the_release(check: ReleaseCheck) -> None:
    log(check, "GET /home", 200, 80)
    for letter in "abcdefghij":
        log(check, f"GET /{letter}", 500)

    with pytest.raises(BrokenReleaseError, match="10 of 90"):
        check.watch(0, 0)


def test_a_bench_without_requests_passes(check: ReleaseCheck) -> None:
    check.watch(0, 0)


def test_the_pages_users_open_are_checked(check: ReleaseCheck) -> None:
    log(check, "GET /drive", 200, 3)
    log(check, "GET /mail", 200, 2)
    log(check, "GET /mail", 200, 9, host="b.localhost")
    log(check, "GET /api/method/ping", 200, 9)
    log(check, "GET /gone", 404, 9)

    assert check.get_pages(check.read_log(0), "a.localhost") == ["/", "/login", "/drive", "/mail"]


@pytest.mark.parametrize(
    ("old", "new", "is_broken"),
    [
        ((200, ""), (500, ""), True),
        ((200, ""), (0, ""), True),
        ((500, ""), (500, ""), False),
        ((200, ""), (302, ""), False),
        ((200, ""), (404, ""), False),
        ((200, ""), (200, '<script src="/assets/new.js?v=1">'), True),
        ((200, '<link href="/assets/x.css">'), (200, '<link href="/assets/x.css">'), False),
        ((200, ""), (200, '<script src="/assets/built.js">'), False),
    ],
)
def test_a_page_counts_only_when_the_old_release_serves_it(
    check: ReleaseCheck, monkeypatch, old: tuple, new: tuple, is_broken: bool
) -> None:
    assets = check.bench.sites_path / "assets"
    assets.mkdir(parents=True)
    (assets / "built.js").touch()
    serve(check, monkeypatch, {OLD: old, NEW: new})

    if is_broken:
        with pytest.raises(BrokenReleaseError):
            check.check_page("a.localhost", "/", OLD, NEW)
    else:
        check.check_page("a.localhost", "/", OLD, NEW)


def test_new_code_that_fails_a_job_is_broken(check: ReleaseCheck, monkeypatch) -> None:
    site = SimpleNamespace(config=SimpleNamespace(name="a.localhost"))
    monkeypatch.setattr(Bench, "sites", lambda self: [site])
    run = MagicMock()
    monkeypatch.setattr("pilot.core.bench.release_check.run_command", run)

    check.check_jobs({"FRAPPE_RELEASE": "r1"})
    assert run.call_args.kwargs["env"] == {"FRAPPE_RELEASE": "r1"}

    run.side_effect = CommandError("RuntimeError: broken jobs")
    with pytest.raises(BrokenReleaseError, match="broken jobs"):
        check.check_jobs({})


@pytest.mark.parametrize("returncode", [0, 3])
def test_a_worker_that_does_not_stay_up_is_broken(check: ReleaseCheck, monkeypatch, returncode: int) -> None:
    run = MagicMock(return_value=SimpleNamespace(returncode=returncode))
    monkeypatch.setattr("pilot.core.bench.release_check.subprocess.run", run)

    if returncode:
        with pytest.raises(BrokenReleaseError, match="does not run"):
            check.check_workers()
    else:
        check.check_workers()
