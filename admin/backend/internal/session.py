from __future__ import annotations

import hashlib
import hmac
import json
import logging
import re
import secrets
import threading
import time
from concurrent.futures import Future
from typing import TYPE_CHECKING, ClassVar

from admin.backend.internal.jwks_cache import JwksCache
from pilot.config import BenchConfig
from pilot.exceptions import ConfigError
from pilot.internal import hs256_jwt
from pilot.internal.atomic_file import exclusive_file_lock, replace_private_text_locked

if TYPE_CHECKING:
    from pathlib import Path

    from pilot.core.bench import Bench


class _JtiStore:
    """A private ``{jti: {"exp": int, ...}}`` file, cached in-process by mtime: a cheap
    ``stat()`` decides whether the cached dict still matches disk, so a single gunicorn
    worker handling many threads avoids re-reading and re-parsing on every request while
    still picking up a change written by anyone else (another worker, a restart).

    Every store shares that record shape, so subclasses only set FILENAME and add
    whatever extra keys they want to carry next to ``exp``.
    """

    FILENAME: ClassVar[str]
    _cache: ClassVar[dict[Path, tuple[float | None, dict]]] = {}

    def __init__(self, bench: Bench) -> None:
        self._path = bench.path / self.FILENAME

    def add(self, jti: str, exp: int, **fields) -> None:
        """Record a jti until ``exp``. Extra fields ride alongside for stores that keep
        more than an expiry."""
        self._merge({jti: {"exp": int(exp), **fields}})

    def extend(self, entries: dict[str, int]) -> None:
        """Add many ``{jti: exp}`` entries in one write."""
        if entries:
            self._merge({jti: {"exp": int(exp)} for jti, exp in entries.items()})

    def all(self) -> dict:
        """Every stored token ID."""
        with exclusive_file_lock(self._path):
            return dict(self._entries())

    def __contains__(self, jti: str) -> bool:
        with exclusive_file_lock(self._path):
            return jti in self._entries()

    def discard(self, *jtis: str) -> None:
        """Forget these jtis. Absent ones are ignored, and cost no write."""
        with exclusive_file_lock(self._path):
            entries = self._entries()
            if not any(jti in entries for jti in jtis):
                return
            for jti in jtis:
                entries.pop(jti, None)
            self._persist(entries)

    def _merge(self, records: dict[str, dict]) -> None:
        """Fold ``records`` into the file under one lock, pruning what has expired."""
        with exclusive_file_lock(self._path):
            entries = self._entries()
            entries.update(records)
            self._persist(entries)

    def _persist(self, entries: dict) -> None:
        """Prune and write. Callers hold ``exclusive_file_lock``."""
        entries = self._prune(entries)
        replace_private_text_locked(self._path, json.dumps(entries))
        self._cache[self._path] = (self._mtime(), entries)

    def _entries(self) -> dict:
        """This file's entries, from cache if the file hasn't changed since, else disk.

        Re-pruned against the current time either way, so entries that expired since the
        last write still disappear even without a fresh disk read (pruning is a cheap
        dict filter - it's the read/parse that the cache is skipping)."""
        mtime = self._mtime()
        cached = self._cache.get(self._path)
        raw = cached[1] if cached is not None and cached[0] == mtime else self._load_raw()
        entries = self._prune(raw)
        if len(entries) != len(raw):  # garbage-collect expired entries from disk too
            replace_private_text_locked(self._path, json.dumps(entries))
            mtime = self._mtime()
        self._cache[self._path] = (mtime, entries)
        return entries

    def _mtime(self) -> float | None:
        """The store's modification time, or None."""
        try:
            return self._path.stat().st_mtime
        except FileNotFoundError:
            return None

    def _load_raw(self) -> dict:
        """The raw store data."""
        try:
            data = json.loads(self._path.read_text(encoding="utf-8"))
        except (FileNotFoundError, ValueError):
            return {}
        return data if isinstance(data, dict) else {}

    @staticmethod
    def _prune(entries: dict) -> dict:
        """Live records only. Every store holds ``{jti: {"exp": int, ...}}``; subclasses
        just carry extra keys alongside ``exp``."""
        now = int(time.time())
        live = {}
        for jti, record in entries.items():
            # Files written before the record shape existed held a bare exp int. Read
            # them rather than dropping them: a forgotten revocation is a live token.
            if isinstance(record, int):
                record = {"exp": record}
            if isinstance(record, dict) and isinstance(record.get("exp"), int) and record["exp"] > now:
                live[jti] = record
        return live


class ActiveTokens(_JtiStore):
    """Live sessions this bench has issued, and Central's once verified, each with its most
    recent IP and last-seen time - refreshed on every request."""

    FILENAME = ".active-jtis.json"


class RevokedTokens(_JtiStore):
    """Token identifiers revoked before their expiry."""

    FILENAME = ".revoked-jtis.json"
    # Not a token ID: the record of the last time every session was ended.
    CUTOFF_KEY = "revoked-before"
    CUTOFF_TTL = 365 * 24 * 3600

    def add_new(self, jti: str, exp: int) -> bool:
        """Record a jti until ``exp``; False when it is there already."""
        with exclusive_file_lock(self._path):
            entries = self._entries()
            if jti in entries:
                return False
            self._persist({**entries, jti: {"exp": int(exp)}})
            return True

    def set_cutoff(self) -> None:
        """Refuse every remote token issued before now, also one this bench has not seen yet."""
        now = int(time.time())
        self.add(self.CUTOFF_KEY, now + self.CUTOFF_TTL, issued_at=now)

    @property
    def cutoff(self) -> int:
        """The time before which an issued remote token no longer counts, or 0."""
        return int(self.all().get(self.CUTOFF_KEY, {}).get("issued_at", 0))


class Session:
    """Issues and verifies a single bench's session tokens.

    Locally issued tokens are HS256, signed with the bench's stored secret. Remotely
    issued tokens are verified against the issuer's keys in the host's JWKS cache.
    """

    # A sign-in link's own scope, which only the sign-in route takes.
    LOGIN_LINK_SCOPE = "login_link"
    DEFAULT_TTL = 24 * 3600
    LOGIN_TTL = 5 * 60
    PILOT_TOKEN_TTL = 3 * 3600
    # Frappe caches a site's config for one minute, so the site still sends the token it had before.
    REPLACED_PILOT_TOKEN_SECONDS = 2 * 60
    # The setup link, and so the session redeeming it, live 3h - shorter than a password
    # login because the link travels in a URL, over plain http.
    SETUP_SESSION_TTL = 3 * 3600
    # A sign-in on a site's own domain, for its embedded code editor.
    SITE_EDITOR_TTL = 3 * 3600
    # Central sets iat to its current second, so a host clock a few milliseconds behind would
    # refuse a fresh token. A woken VM can lag by up to 2 s before time sync catches up.
    JWKS_CLOCK_LEEWAY_SECONDS = 5

    # Asymmetric only: a published JWKS public key must never be accepted as an HMAC secret.
    _JWKS_ALGORITHMS: ClassVar[list[str]] = [
        "RS256",
        "RS384",
        "RS512",
        "ES256",
        "ES384",
        "ES512",
        "PS256",
        "PS384",
        "PS512",
        "EdDSA",
    ]
    _staged_jwks_configs: ClassVar[dict[Path, tuple[int | None, Future[tuple[str, str]]]]] = {}
    _staged_jwks_lock: ClassVar[threading.Lock] = threading.Lock()

    def __init__(self, bench: Bench) -> None:
        self.bench = bench

    @property
    def admin_config(self):
        """The Admin config."""
        return self.bench.config.admin

    def ensure_jwt_secret(self) -> str:
        """Return this bench's JWT secret, generating and persisting one if absent."""
        if not self.admin_config.jwt_secret:
            with BenchConfig.open(self.bench.path, mode="rw") as config:
                if not config.admin.jwt_secret:
                    config.admin.jwt_secret = secrets.token_urlsafe(32)
                self.admin_config.jwt_secret = config.admin.jwt_secret
        return self.admin_config.jwt_secret

    def rotate_jwt_secret(self) -> None:
        """Replace this bench's JWT secret, which ends every token signed with the old one."""
        secret = secrets.token_urlsafe(32)
        # Raw, so the shared config read with bench.toml is not written back.
        with BenchConfig.open(self.bench.path, mode="raw") as data:
            data.setdefault("admin", {})["jwt_secret"] = secret
        self.admin_config.jwt_secret = secret

    def issue_session_token(
        self,
        scope: str = "bench",
        site: str | None = None,
        ttl: int = DEFAULT_TTL,
        ip: str = "unknown",
        user: dict | None = None,
    ) -> tuple[str, str]:
        """Mint a token and register its jti: a local token is accepted only once registered.
        `user` is Central's claim that names who signed in, for the audit log."""
        jti = secrets.token_urlsafe(16)
        token = self._encode(ttl=ttl, scope=scope, jti=jti, site=site, user=user)
        ActiveTokens(self.bench).add(jti, int(time.time()) + ttl, ip=ip, last_seen=int(time.time()))
        return token, jti

    def issue_login_token(self) -> str:
        """A short-lived, single-use token for the ?sid= sign-in link."""
        return self.issue_session_token(scope=self.LOGIN_LINK_SCOPE, ttl=self.LOGIN_TTL)[0]

    def issue_setup_link_token(self) -> str:
        """The ?sid= link that opens the setup wizard on a bench nobody has signed in to.
        Its exp is the session's lifetime: redeeming it inherits the link's remaining life."""
        return self.issue_session_token(scope=self.LOGIN_LINK_SCOPE, ttl=self.SETUP_SESSION_TTL)[0]

    def redeem_login_token(self, claims: dict | None) -> bool:
        """Spend a sign-in link, so it neither signs in again nor works as a session."""
        claims = claims or {}
        jti, exp = claims.get("jti"), claims.get("exp")
        if not jti or not exp or claims.get("scope") not in ("bench", self.LOGIN_LINK_SCOPE):
            return False
        if not RevokedTokens(self.bench).add_new(jti, exp):
            return False
        ActiveTokens(self.bench).discard(jti)
        return True

    def issue_site_token(self, site: str, ttl: int = DEFAULT_TTL) -> str:
        """A token scoped to a single site for site-to-bench API calls."""
        if not site:
            raise ValueError("Site name is required.")
        return self.issue_session_token(scope="site", site=site, ttl=ttl)[0]

    def issue_pilot_token(self, site: str, replaces: str = "") -> str:
        """Mint the site token stored in site_config.json. It has no jti: it is accepted while
        it matches that file, so revoking sessions does not cut the site off. The token it
        replaces is accepted for a moment more."""
        if not site:
            raise ValueError("Site name is required.")
        replaced_key = self._token_key(replaces) if replaces else None
        return self._encode(ttl=self.PILOT_TOKEN_TTL, scope="site", site=site, replaces=replaced_key)

    def is_pilot_token_due(self, token: str, site: str) -> bool:
        """Whether the site's Pilot token needs a replacement: less than half its life is left, or
        it is invalid, for another site or issued for longer than a Pilot token lives now."""
        claims = self._decode_local(token)
        if claims is None or claims.get("site") != site:
            return True
        remaining = claims["exp"] - time.time()
        return not self.PILOT_TOKEN_TTL / 2 < remaining <= self.PILOT_TOKEN_TTL

    def verify_token(self, token: str, ip: str = "unknown", is_direct: bool = False) -> dict | None:
        """Verify a token: local HS256 first, then the bench's JWKS keys if configured.

        A local token must also be one this bench issued. A token whose jti has been revoked
        is rejected. Otherwise its entry in the active tracker is refreshed with this
        request's IP and time.

        `is_direct` marks a call from this host that no proxy forwarded. A host that slept past
        the expiry wakes with an expired Pilot token, and such a call may use it until the renewal.
        """
        claims = self._decode_local(token)
        if claims is None and is_direct:
            claims = self._decode_expired_pilot_token(token)
        is_local = claims is not None
        if claims is None:
            claims = self._decode_remote(token)
        if claims is None or (is_local and not self.is_issued_here(claims, token)):
            logging.warning("Rejected unknown or invalid session token from %s", ip)
            return None
        if (
            is_local
            and claims.get("scope") == "site"
            and self._token_key(token) in RevokedTokens(self.bench)
        ):
            return None
        jti, exp = claims.get("jti"), claims.get("exp")
        if jti:
            if jti in RevokedTokens(self.bench):
                return None
            if exp:
                ActiveTokens(self.bench).add(jti, exp, ip=ip, last_seen=int(time.time()))
        return claims

    def is_from_central(self, token: str) -> bool:
        """Whether the token is valid and not revoked, and Central signed it, not this bench."""
        if self._decode_local(token) is not None or (claims := self._decode_remote(token)) is None:
            return False
        jti = claims.get("jti")
        return not jti or jti not in RevokedTokens(self.bench)

    def _decode_remote(self, token: str) -> dict | None:
        """The claims of a remote token issued after the last time every session was ended, or None."""
        claims = self._decode_jwks(token)
        # Central's clock can run a little behind this host's.
        if claims and claims["iat"] + self.JWKS_CLOCK_LEEWAY_SECONDS < RevokedTokens(self.bench).cutoff:
            return None
        return claims

    def is_issued_here(self, claims: dict, token: str) -> bool:
        """Whether this bench issued the local token: its jti is registered, or it is a
        site's current Pilot token. The signature alone does not prove it."""
        if jti := claims.get("jti"):
            return jti in ActiveTokens(self.bench)
        site = claims.get("site")
        return (
            claims.get("scope") == "site"
            and isinstance(site, str)
            and self._is_current_site_token(site, token)
        )

    def revoke_token(self, token: str) -> bool:
        """Revoke one encoded token until its signed expiry."""
        claims = self._decode(token)
        exp = claims.get("exp") if claims else None
        if not isinstance(exp, int) or exp <= int(time.time()):
            return False
        key = self._token_key(token)
        revoked = RevokedTokens(self.bench)
        try:
            revoked.add(key, exp)
        except OSError:
            # The replace can commit before its directory durability sync fails.
            if key not in revoked:
                raise
        return True

    def has_scope(
        self, claims: dict | None, site: str, token: str = "", scopes: tuple[str, ...] = ("site",)
    ) -> bool:
        """Whether the claims allow access to the site through a route that takes these site scopes."""
        if not claims:
            return False
        scope = claims.get("scope")
        if scope == "bench":
            return True
        if scope not in scopes:
            return False
        if claims.get("site") == site:
            return True
        return scope == "site" and self._is_current_site_token(site, token)

    @staticmethod
    def get_login_user(claims: dict | None) -> tuple[str, str]:
        """The site user a login token names, with their full name. A token whose subject is
        not an email, such as a bench admin's, signs in as Administrator."""
        claims = claims or {}
        subject = claims.get("sub")
        full_name = claims.get("name")
        if not isinstance(subject, str) or not re.fullmatch(r"[^@\s]{1,64}@[^@\s]{1,189}", subject):
            return "Administrator", ""
        return subject, full_name[:140] if isinstance(full_name, str) else ""

    def revoke_jti(self, jti: str) -> bool:
        """Revoke an active session by its jti, using its tracked expiry.

        Returns False when the jti is not a known active session (nothing to revoke).
        """
        active = ActiveTokens(self.bench)
        record = active.all().get(jti)
        if record is None:
            return False
        RevokedTokens(self.bench).add(jti, record["exp"])
        active.discard(jti)
        return True

    def revoke_all(self) -> int:
        """Revoke every live session, and remote tokens issued before now. Returns how many were live."""
        live = self.active_jtis()
        revoked = RevokedTokens(self.bench)
        revoked.extend(live)
        revoked.set_cutoff()
        ActiveTokens(self.bench).discard(*live)
        return len(live)

    def active_jtis(self) -> dict[str, int]:
        """Live session jtis mapped to their expiry. Revoking removes the entry, so
        whatever the tracker still holds is live."""
        return {jti: record["exp"] for jti, record in ActiveTokens(self.bench).all().items()}

    def active_sessions(self) -> dict[str, dict]:
        """Live sessions mapped to their exp/ip/last_seen."""
        return ActiveTokens(self.bench).all()

    def _decode(self, token: str) -> dict | None:
        """Signature/expiry-checked claims: local HS256, then JWKS if configured."""
        claims = self._decode_local(token)
        if claims is None:
            claims = self._decode_jwks(token)
        return claims

    def _is_current_site_token(self, site: str, token: str) -> bool:
        """Whether the token is the site's current token."""
        if not token:
            return False
        from pilot.internal.site_paths import site_config_path

        path = site_config_path(self.bench.path, site)
        if path is None:
            return False
        try:
            config = json.loads(path.read_text())
        except (OSError, json.JSONDecodeError) as exc:
            raise ConfigError("Site configuration is unavailable.") from exc
        configured = config.get("pilot_auth_token") if isinstance(config, dict) else None
        if not isinstance(configured, str):
            return False
        return hmac.compare_digest(configured, token) or self._is_recently_replaced(token, configured)

    def _is_recently_replaced(self, token: str, current: str) -> bool:
        """Whether the site's current token replaced this one a moment ago."""
        claims = self._decode_local(current)
        if claims is None or time.time() - claims["iat"] > self.REPLACED_PILOT_TOKEN_SECONDS:
            return False
        return hmac.compare_digest(claims.get("replaces", ""), self._token_key(token))

    @staticmethod
    def _token_key(token: str) -> str:
        """The store key of a token."""
        return f"token:{hashlib.sha256(token.encode()).hexdigest()}"

    def _encode(
        self,
        ttl: int,
        scope: str,
        jti: str | None = None,
        site: str | None = None,
        user: dict | None = None,
        replaces: str | None = None,
    ) -> str:
        """A signed token."""
        now = int(time.time())
        payload = {"sub": "admin", "iat": now, "exp": now + ttl, "scope": scope}
        if jti:
            payload["jti"] = jti
        if site:
            payload["site"] = site
        if user:
            payload["user"] = user
        if replaces:
            payload["replaces"] = replaces
        return hs256_jwt.encode(payload, self.ensure_jwt_secret())

    def _decode_expired_pilot_token(self, token: str) -> dict | None:
        """The claims of a Pilot token whatever its expiry, or None for any other token."""
        claims = self._decode_local(token, verify_expiry=False)
        if claims is None or claims.get("jti") or claims.get("scope") != "site":
            return None
        return claims

    def _decode_local(self, token: str, verify_expiry: bool = True) -> dict | None:
        """The claims of a locally signed token, or None."""
        import jwt

        secret = self.admin_config.jwt_secret
        if not token or not secret:
            return None
        try:
            return jwt.decode(
                token,
                secret,
                algorithms=["HS256"],
                options={"require": ["exp"], "verify_exp": verify_expiry},
            )
        except jwt.InvalidTokenError:
            return None

    def _decode_jwks(self, token: str) -> dict | None:
        """The claims of a JWKS-signed token, or None."""
        import jwt

        url, audience = self._jwks_config()
        if not token or not url or not audience:
            return None
        try:
            kid = jwt.get_unverified_header(token).get("kid")
            if not isinstance(kid, str):
                return None
            signing_key = JwksCache(self.bench.path.parent, url).signing_key(kid)
            if signing_key is None:
                return None
            return jwt.decode(
                token,
                signing_key.key,
                algorithms=self._JWKS_ALGORITHMS,
                audience=audience,
                leeway=self.JWKS_CLOCK_LEEWAY_SECONDS,
                options={"require": ["exp", "aud", "iat", "jti", "scope"], "verify_aud": True},
            )
        except jwt.PyJWTError:
            return None

    def _jwks_config(self) -> tuple[str, str]:
        """Use the staged issuer only during the Central bootstrap window."""
        url = getattr(self.admin_config, "jwks_url", "")
        audience = getattr(self.admin_config, "jwks_audience", "")
        central = getattr(self.bench.config, "central", None)
        if not getattr(central, "is_awaiting_bootstrap", False):
            if path := getattr(self.bench, "path", None):
                with self._staged_jwks_lock:
                    self._staged_jwks_configs.pop(path.parent, None)
            return url, audience

        directory = self.bench.path.parent
        generation = self._common_config_generation(directory)
        return self._staged_jwks_config(directory, generation)

    @classmethod
    def _staged_jwks_config(cls, directory: Path, generation: int | None) -> tuple[str, str]:
        """The staged JWKS settings, loaded once per config generation."""
        with cls._staged_jwks_lock:
            cached = cls._staged_jwks_configs.get(directory)
            if cached is not None and cached[0] == generation:
                future = cached[1]
                loads_metadata = False
            else:
                future = Future()
                cls._staged_jwks_configs[directory] = (generation, future)
                loads_metadata = True

        if not loads_metadata:
            return future.result()

        try:
            config = cls._load_staged_jwks_config(directory)
        except Exception as error:
            future.set_exception(error)
            cls._discard_staged_jwks_config(directory, future)
            raise

        future.set_result(config)
        if config == ("", ""):
            cls._discard_staged_jwks_config(directory, future)
        return config

    @classmethod
    def _discard_staged_jwks_config(cls, directory: Path, future: Future[tuple[str, str]]) -> None:
        """Forget a staged JWKS lookup."""
        with cls._staged_jwks_lock:
            cached = cls._staged_jwks_configs.get(directory)
            if cached is not None and cached[1] is future:
                cls._staged_jwks_configs.pop(directory, None)

    @staticmethod
    def _load_staged_jwks_config(directory: Path) -> tuple[str, str]:
        """The JWKS settings from the instance metadata."""
        from pilot.integrations.central import CentralClientError, InstanceMetadata

        try:
            credentials = InstanceMetadata().get_credentials()
        except CentralClientError as error:
            logging.warning("Cannot use the staged Central JWKS issuer: %s", error)
            return "", ""
        if credentials is None:
            return "", ""

        url = credentials["jwks_url"]
        if initial_cache := credentials.get("initial_jwks_cache"):
            JwksCache(directory, url).seed(initial_cache)
        return url, credentials["jwks_audience_id"]

    @staticmethod
    def _common_config_generation(directory: Path) -> int | None:
        """The common config generation, or None."""
        from pilot.config.common import CommonConfig

        try:
            return CommonConfig.path(directory).stat().st_mtime_ns
        except FileNotFoundError:
            return None
