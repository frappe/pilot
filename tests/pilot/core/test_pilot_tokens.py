from __future__ import annotations

import json
import time
from pathlib import Path

import pytest

from admin.backend.internal.session import Session
from pilot.config import BenchConfig
from pilot.core.bench import Bench
from pilot.core.bench.pilot_tokens import PilotTokenRenewal
from pilot.internal import hs256_jwt

HOUR = 3600


@pytest.fixture
def bench(tmp_path: Path) -> Bench:
    # Pilot reads the folders next to a bench as other benches, and pytest puts all tests side by side.
    bench_root = tmp_path / "benches" / "demo"
    bench_root.mkdir(parents=True)
    config = BenchConfig.from_flat("demo", {"admin_password": "secret"})
    (bench_root / "bench.toml").write_text(config.dumps())
    return Bench(bench_root)


def _set_token(bench: Bench, site: str, token: str | None) -> None:
    path = bench.sites_path / site / "site_config.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps({"db_name": "kept"} | ({"pilot_auth_token": token} if token else {})))


def _token(bench: Bench, site: str, issued: float, expires: float) -> str:
    """A Pilot token with its times given as seconds from now."""
    now = int(time.time())
    claims = {
        "sub": "admin",
        "iat": now + int(issued),
        "exp": now + int(expires),
        "scope": "site",
        "site": site,
    }
    return hs256_jwt.encode(claims, Session(bench).ensure_jwt_secret())


def _read_token(bench: Bench, site: str) -> str | None:
    config = json.loads((bench.sites_path / site / "site_config.json").read_text())
    assert config["db_name"] == "kept"
    return config.get("pilot_auth_token")


@pytest.mark.parametrize(
    ("issued", "expires"),
    [(-2 * HOUR, HOUR), (-25 * HOUR, -22 * HOUR), (-HOUR, 364 * 24 * HOUR)],
    ids=["past half its life", "expired while the host slept", "one-year token of an older Pilot"],
)
def test_a_due_token_is_replaced_and_works_until_the_site_reads_the_new_one(
    bench: Bench, issued: float, expires: float
) -> None:
    old = _token(bench, "a.localhost", issued, expires)
    _set_token(bench, "a.localhost", old)

    PilotTokenRenewal(bench.path).renew_due()

    new = _read_token(bench, "a.localhost")
    session = Session(Bench(bench.path))
    claims = session.verify_token(new)
    assert new != old
    assert claims["exp"] - claims["iat"] == 3 * HOUR
    assert session.verify_token(old, is_direct=True)["site"] == "a.localhost"


def test_a_replaced_token_stops_working_after_two_minutes(bench: Bench) -> None:
    """The one-year token of an older Pilot is still inside its own expiry, so only this ends it."""
    old = _token(bench, "a.localhost", -HOUR, 364 * 24 * HOUR)
    session = Session(Bench(bench.path))
    claims = {"replaces": session._token_key(old), "scope": "site", "site": "a.localhost"}
    now = int(time.time())
    current = hs256_jwt.encode(claims | {"iat": now - 121, "exp": now + HOUR}, session.ensure_jwt_secret())
    _set_token(bench, "a.localhost", current)

    assert session.verify_token(current)
    assert session.verify_token(old, is_direct=True) is None


def test_a_fresh_token_and_a_site_without_one_are_left_alone(bench: Bench) -> None:
    fresh = _token(bench, "a.localhost", -HOUR, 2 * HOUR)
    _set_token(bench, "a.localhost", fresh)
    _set_token(bench, "b.localhost", None)

    PilotTokenRenewal(bench.path).renew_due()

    assert _read_token(bench, "a.localhost") == fresh
    assert _read_token(bench, "b.localhost") is None


@pytest.mark.parametrize("broken", ["[]", "{", '{"domains": 1, "pilot_auth_token": "due"}'])
def test_one_broken_site_does_not_stop_the_renewal_of_the_others(bench: Bench, broken: str) -> None:
    old = _token(bench, "b.localhost", -2 * HOUR, HOUR)
    _set_token(bench, "a.localhost", None)
    _set_token(bench, "b.localhost", old)
    (bench.sites_path / "a.localhost" / "site_config.json").write_text(broken)

    PilotTokenRenewal(bench.path).renew_due()

    assert _read_token(bench, "b.localhost") != old
