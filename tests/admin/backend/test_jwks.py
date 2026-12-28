from __future__ import annotations

import json
import secrets
import threading
import time
from concurrent.futures import Future, ThreadPoolExecutor
from pathlib import Path
from types import SimpleNamespace

import jwt
import pytest
from cryptography.hazmat.primitives.asymmetric import ec, rsa
from jwt import PyJWKClient
from jwt.algorithms import ECAlgorithm, RSAAlgorithm

from admin.backend.internal.jwks_cache import JwksCache
from admin.backend.internal.session import ActiveTokens, Session
from admin.backend.middleware import decode_session_token

JWKS_URL = "https://issuer.example.com/.well-known/jwks.json"
AUDIENCE = "bench-a"  # every bench binds remote tokens to its own audience

# One RSA and one EC keypair the "remote issuer" signs with; the public halves
# are published in the stubbed JWKS document below.
_RSA = rsa.generate_private_key(public_exponent=65537, key_size=2048)
_EC = ec.generate_private_key(ec.SECP256R1())


def _jwks_document() -> dict:
    rsa_jwk = json.loads(RSAAlgorithm.to_jwk(_RSA.public_key()))
    rsa_jwk.update(kid="rsa-key", alg="RS256", use="sig")
    ec_jwk = json.loads(ECAlgorithm.to_jwk(_EC.public_key()))
    ec_jwk.update(kid="ec-key", alg="ES256", use="sig")
    return {"keys": [rsa_jwk, ec_jwk]}


def _mint(key=_RSA, alg: str = "RS256", kid: str = "rsa-key", **claims) -> str:
    payload = {
        "sub": "admin",
        "scope": "bench",
        "aud": AUDIENCE,
        "iat": int(time.time()),
        "exp": int(time.time()) + 300,
        "jti": secrets.token_urlsafe(8),
        **claims,
    }
    # _mint(aud=None) omits the claim entirely
    payload = {name: value for name, value in payload.items() if value is not None}
    return jwt.encode(payload, key, algorithm=alg, headers={"kid": kid})


def _verify(token, jwks_url=JWKS_URL, audience=AUDIENCE):
    """Verify a remotely-issued token via a Session whose bench carries the given JWKS config."""
    admin = SimpleNamespace(jwt_secret="", jwks_url=jwks_url, jwks_audience=audience)
    return Session(SimpleNamespace(path=_Bench.path, config=SimpleNamespace(admin=admin))).verify_token(token)


def _local(secret: str, **claims) -> str:
    """A locally-signed HS256 token registered with the bench, as Pilot issues them."""
    jti = secrets.token_urlsafe(8)
    payload = {"sub": "admin", "scope": "bench", "jti": jti, "exp": int(time.time()) + 300, **claims}
    _Bench.path.mkdir(exist_ok=True)
    ActiveTokens(_Bench).add(payload["jti"], payload["exp"])
    return jwt.encode(payload, secret, algorithm="HS256")


@pytest.fixture(autouse=True)
def _stub_fetch(monkeypatch, tmp_path):
    monkeypatch.setattr(PyJWKClient, "fetch_data", lambda self: _jwks_document())
    # Next to the bench that _client() creates.
    monkeypatch.setattr(_Bench, "path", tmp_path / "benches" / "other", raising=False)
    _Bench.path.mkdir(parents=True)
    JwksCache._refreshing.clear()
    JwksCache._last_forced_fetch.clear()
    Session._staged_jwks_configs.clear()


def test_rsa_token_verifies() -> None:
    claims = _verify(_mint(scope="site", site="a.com"), JWKS_URL, AUDIENCE)
    assert claims and claims["site"] == "a.com"


def test_ec_token_verifies() -> None:
    # The reason for switching to PyJWT: EC (ES256) keys work too.
    claims = _verify(_mint(_EC, alg="ES256", kid="ec-key"), JWKS_URL, AUDIENCE)
    assert claims and claims["sub"] == "admin"


def test_expired_token_rejected() -> None:
    assert _verify(_mint(exp=int(time.time()) - 10), JWKS_URL, AUDIENCE) is None


def test_token_from_a_central_clock_a_little_ahead_verifies() -> None:
    assert _verify(_mint(iat=int(time.time()) + 3), JWKS_URL, AUDIENCE) is not None


def test_token_issued_far_in_the_future_rejected() -> None:
    assert _verify(_mint(iat=int(time.time()) + 30), JWKS_URL, AUDIENCE) is None


def test_token_without_exp_rejected() -> None:
    # A non-expiring token is refused outright (PyJWT does not require exp by
    # default); this also keeps the login endpoint from reading a missing exp.
    forever = jwt.encode(
        {"sub": "admin", "scope": "bench", "jti": "x", "aud": AUDIENCE},
        _RSA,
        algorithm="RS256",
        headers={"kid": "rsa-key"},
    )
    assert _verify(forever, JWKS_URL, AUDIENCE) is None


def test_tampered_signature_rejected() -> None:
    assert _verify(_mint()[:-4] + "AAAA", JWKS_URL, AUDIENCE) is None


def test_unknown_kid_rejected() -> None:
    assert _verify(_mint(kid="rotated-away"), JWKS_URL, AUDIENCE) is None


def test_symmetric_algorithm_not_accepted() -> None:
    # A published public key must never be replayable as an HMAC secret.
    forged = jwt.encode(
        {"sub": "admin", "aud": AUDIENCE, "exp": int(time.time()) + 300},
        "x" * 32,
        algorithm="HS256",
        headers={"kid": "rsa-key"},
    )
    assert _verify(forged, JWKS_URL, AUDIENCE) is None


def test_no_jwks_url_rejected() -> None:
    assert _verify(_mint(), "", AUDIENCE) is None


def test_audience_accepted_when_matching() -> None:
    assert _verify(_mint(aud="bench-a"), JWKS_URL, "bench-a")


def test_audience_rejected_when_mismatched() -> None:
    assert _verify(_mint(aud="bench-b"), JWKS_URL, "bench-a") is None


def test_audience_required_but_absent_rejected() -> None:
    assert _verify(_mint(aud=None), JWKS_URL, "bench-a") is None


def test_no_audience_config_rejects_remote_token() -> None:
    # Audience is mandatory for JWKS: with no configured audience a remote token
    # is not bound to this bench, so verification fails closed.
    assert _verify(_mint(aud="anything"), JWKS_URL, "") is None


def test_awaiting_central_host_uses_the_staged_imds_issuer(tmp_path: Path, monkeypatch) -> None:
    bench = SimpleNamespace(
        path=_Bench.path,
        config=SimpleNamespace(
            admin=SimpleNamespace(jwt_secret="", jwks_url="", jwks_audience=""),
            central=SimpleNamespace(is_awaiting_bootstrap=True),
        ),
    )
    credentials = {
        "jwks_url": JWKS_URL,
        "jwks_audience_id": "vm-boot-1",
        "initial_jwks_cache": _jwks_document(),
    }
    calls = []

    def get_credentials(self):
        calls.append(True)
        return credentials

    monkeypatch.setattr(
        "pilot.integrations.central.metadata.InstanceMetadata.get_credentials", get_credentials
    )
    monkeypatch.setattr(
        PyJWKClient,
        "fetch_data",
        lambda self: pytest.fail("The staged key set must avoid a JWKS fetch."),
    )

    claims = Session(bench).verify_token(_mint(aud="vm-boot-1"))
    repeated = Session(bench).verify_token(_mint(aud="vm-boot-1"))

    assert claims and claims["sub"] == "admin"
    assert repeated and repeated["sub"] == "admin"
    assert calls == [True]
    assert JwksCache(tmp_path / "benches", JWKS_URL).signing_key("rsa-key") is not None


def test_pending_issuer_cache_is_invalidated_by_shared_config_change(tmp_path: Path, monkeypatch) -> None:
    bench = SimpleNamespace(
        path=_Bench.path,
        config=SimpleNamespace(
            admin=SimpleNamespace(jwt_secret="", jwks_url="", jwks_audience=""),
            central=SimpleNamespace(is_awaiting_bootstrap=True),
        ),
    )
    common_config = tmp_path / "benches" / "common_config.toml"
    common_config.write_text("generation = 1")
    audiences = iter(("vm-boot-1", "vm-boot-2"))

    def get_credentials(self):
        return {
            "jwks_url": JWKS_URL,
            "jwks_audience_id": next(audiences),
            "initial_jwks_cache": _jwks_document(),
        }

    monkeypatch.setattr(
        "pilot.integrations.central.metadata.InstanceMetadata.get_credentials", get_credentials
    )

    assert Session(bench).verify_token(_mint(aud="vm-boot-1"))
    common_config.write_text("generation = 2")
    assert Session(bench).verify_token(_mint(aud="vm-boot-2"))


def test_concurrent_pending_authentication_shares_one_metadata_lookup(monkeypatch) -> None:
    bench = SimpleNamespace(
        path=_Bench.path,
        config=SimpleNamespace(
            admin=SimpleNamespace(jwt_secret="", jwks_url="", jwks_audience=""),
            central=SimpleNamespace(is_awaiting_bootstrap=True),
        ),
    )
    lookup_started = threading.Event()
    release_lookup = threading.Event()
    calls = []

    def get_credentials(self):
        calls.append(True)
        lookup_started.set()
        release_lookup.wait(timeout=1)
        return {
            "jwks_url": JWKS_URL,
            "jwks_audience_id": "vm-boot-1",
            "initial_jwks_cache": _jwks_document(),
        }

    monkeypatch.setattr(
        "pilot.integrations.central.metadata.InstanceMetadata.get_credentials", get_credentials
    )

    with ThreadPoolExecutor(max_workers=2) as pool:
        first = pool.submit(Session(bench).verify_token, _mint(aud="vm-boot-1"))
        assert lookup_started.wait(timeout=1)
        second = pool.submit(Session(bench).verify_token, _mint(aud="vm-boot-1"))
        release_lookup.set()

    assert first.result()
    assert second.result()
    assert calls == [True]


def test_empty_metadata_result_is_retried(monkeypatch) -> None:
    bench = SimpleNamespace(
        path=_Bench.path,
        config=SimpleNamespace(
            admin=SimpleNamespace(jwt_secret="", jwks_url="", jwks_audience=""),
            central=SimpleNamespace(is_awaiting_bootstrap=True),
        ),
    )
    results = iter(
        (
            None,
            {
                "jwks_url": JWKS_URL,
                "jwks_audience_id": "vm-boot-1",
                "initial_jwks_cache": _jwks_document(),
            },
        )
    )
    monkeypatch.setattr(
        "pilot.integrations.central.metadata.InstanceMetadata.get_credentials",
        lambda self: next(results),
    )

    assert Session(bench).verify_token(_mint(aud="vm-boot-1")) is None
    assert Session(bench).verify_token(_mint(aud="vm-boot-1"))


def test_awaiting_central_host_does_not_use_the_saved_issuer(monkeypatch) -> None:
    bench = SimpleNamespace(
        path=_Bench.path,
        config=SimpleNamespace(
            admin=SimpleNamespace(jwt_secret="", jwks_url=JWKS_URL, jwks_audience=AUDIENCE),
            central=SimpleNamespace(is_awaiting_bootstrap=True),
        ),
    )
    monkeypatch.setattr(
        "pilot.integrations.central.metadata.InstanceMetadata.get_credentials",
        lambda self: None,
    )

    assert Session(bench).verify_token(_mint()) is None


def test_bootstrapped_central_host_uses_the_saved_issuer(monkeypatch) -> None:
    bench = SimpleNamespace(
        path=_Bench.path,
        config=SimpleNamespace(
            admin=SimpleNamespace(jwt_secret="", jwks_url=JWKS_URL, jwks_audience=AUDIENCE),
            central=SimpleNamespace(is_awaiting_bootstrap=False),
        ),
    )

    def fail_if_called(self):
        raise AssertionError("IMDS must not be read after bootstrap")

    monkeypatch.setattr(
        "pilot.integrations.central.metadata.InstanceMetadata.get_credentials",
        fail_if_called,
    )
    staged = Future()
    staged.set_result(("staged-url", "staged-audience"))
    Session._staged_jwks_configs[_Bench.path.parent] = (None, staged)

    assert Session(bench).verify_token(_mint())
    assert _Bench.path.parent not in Session._staged_jwks_configs


class _Bench:
    class config:
        class admin:
            jwt_secret = "local-secret"
            jwks_url = JWKS_URL
            jwks_audience = AUDIENCE


def test_session_decode_accepts_local_secret() -> None:
    assert decode_session_token(_local("local-secret"), _Bench)["scope"] == "bench"


def test_session_decode_falls_back_to_jwks() -> None:
    assert decode_session_token(_mint(), _Bench)["sub"] == "admin"


def test_session_decode_rejects_unknown() -> None:
    assert decode_session_token(_local("stranger"), _Bench) is None


def test_session_decode_skips_jwks_when_unconfigured() -> None:
    class NoJwks:
        class config:
            class admin:
                jwt_secret = "local-secret"
                jwks_url = ""

    assert decode_session_token(_mint(), NoJwks) is None


def _client(tmp_path: Path):
    from admin.backend.app import create_app
    from pilot.config import BenchConfig

    bench_root = tmp_path / "benches" / "current"
    bench_root.mkdir(parents=True)
    toml_path = bench_root / "bench.toml"
    toml_path.write_text(
        BenchConfig.from_flat(bench_root.name, {"admin_enabled": True, "admin_password": "secret"}).dumps()
    )
    config = BenchConfig.from_file(toml_path)
    config.admin.jwt_secret = "local-secret"
    config.admin.jwks_url = JWKS_URL
    config.admin.jwks_audience = AUDIENCE
    config.write(toml_path)
    (bench_root / "env" / "bin").mkdir(parents=True)
    (bench_root / "env" / "bin" / "python").touch()
    app = create_app(bench_root)
    app.config["TESTING"] = True
    return app.test_client()


def test_jwks_bearer_token_authenticates(tmp_path: Path) -> None:
    client = _client(tmp_path)
    resp = client.get("/api/v1/benches", headers={"Authorization": f"Bearer {_mint()}"})
    assert resp.status_code != 401


def test_jwks_ec_bearer_token_authenticates(tmp_path: Path) -> None:
    client = _client(tmp_path)
    resp = client.get(
        "/api/v1/benches",
        headers={"Authorization": f"Bearer {_mint(_EC, alg='ES256', kid='ec-key')}"},
    )
    assert resp.status_code != 401


def test_jwks_sid_login_with_jti_sets_cookie(tmp_path: Path) -> None:
    client = _client(tmp_path)
    resp = client.post("/api/v1/auth/session", json={"sid": _mint(jti="login-1")})
    assert resp.status_code == 201
    assert resp.headers["Location"] == "/api/v1/auth/session"
    assert client.get("/api/v1/benches").status_code != 401


def test_audit_names_the_central_user_also_after_the_session_is_reissued(tmp_path: Path) -> None:
    from pilot.core.bench import Bench
    from pilot.core.bench.audit_log import AuditLog

    client = _client(tmp_path)
    user = {"email": "jane@example.com", "full_name": "Jane Doe"}
    client.post("/api/v1/auth/session", json={"sid": _mint(jti="login-1", user=user)})

    for _ in range(2):  # the second call runs on the session that the first one issued
        assert client.post("/api/v1/auth/sessions/revoke/all").status_code == 200

    entries = AuditLog(Bench(tmp_path / "benches" / "current")).entries(entry_type="session")
    actors = [entry["actor"] for entry in entries if entry["event"] == "other_sessions_revoked"]
    assert actors == ["jane@example.com", "jane@example.com"]


def test_jwks_sid_login_requires_jti(tmp_path: Path) -> None:
    # A token without a jti must not be exchangeable for a session (else it is
    # replayable until expiry).
    client = _client(tmp_path)
    assert client.post("/api/v1/auth/session", json={"sid": _mint(jti=None)}).status_code == 401


def test_jwks_sid_login_is_single_use(tmp_path: Path) -> None:
    client = _client(tmp_path)
    sid = _mint(jti="login-2")
    assert client.post("/api/v1/auth/session", json={"sid": sid}).status_code == 201
    assert client.post("/api/v1/auth/session", json={"sid": sid}).status_code == 401


def test_jwks_sid_login_without_exp_does_not_crash(tmp_path: Path) -> None:
    client = _client(tmp_path)
    forever = jwt.encode(
        {"sub": "admin", "scope": "bench", "jti": "noexp", "aud": AUDIENCE},
        _RSA,
        algorithm="RS256",
        headers={"kid": "rsa-key"},
    )
    assert client.post("/api/v1/auth/session", json={"sid": forever}).status_code == 401


def test_jwks_site_scoped_token_cannot_bootstrap_session(tmp_path: Path) -> None:
    # A site-scoped token (even with a jti) must not escalate to a bench session.
    client = _client(tmp_path)
    resp = client.post("/api/v1/auth/session", json={"sid": _mint(jti="login-3", scope="site", site="a.com")})
    assert resp.status_code == 401


def test_jwks_site_scoped_bearer_is_enforced(tmp_path: Path) -> None:
    client = _client(tmp_path)
    ok = client.get(
        "/api/v1/sites/a.com/apps",
        headers={"Authorization": f"Bearer {_mint(scope='site', site='a.com')}"},
    )
    denied = client.get(
        "/api/v1/sites/a.com/apps",
        headers={"Authorization": f"Bearer {_mint(scope='site', site='other.com')}"},
    )
    assert ok.status_code != 403
    assert denied.status_code == 403


@pytest.mark.parametrize("claim", ["iat", "jti", "scope"])
def test_token_without_a_required_claim_rejected(claim: str) -> None:
    assert _verify(_mint(**{claim: None})) is None


def test_revoking_all_sessions_also_refuses_older_remote_tokens(tmp_path: Path) -> None:
    client = _client(tmp_path)
    older, newer = _mint(iat=int(time.time()) - 60), _mint(iat=int(time.time()) + 5)
    client.post("/api/v1/auth/session", json={"sid": _mint()})
    assert client.post("/api/v1/auth/sessions/revoke/all").status_code == 200

    def status(token: str) -> int:
        fresh = client.application.test_client()
        return fresh.get("/api/v1/benches", headers={"Authorization": f"Bearer {token}"}).status_code

    assert status(older) == 401
    assert status(newer) != 401
