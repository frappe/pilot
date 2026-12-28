import re
from dataclasses import dataclass, field
from urllib.parse import urlsplit

from pilot.config.route import RoutePolicy
from pilot.exceptions import ConfigError


def default_allow_bench_management() -> bool:
    """Managing sibling benches is a development convenience. A release install keeps
    it off until an operator sets it in bench.toml."""
    from pilot import is_dev_build

    return is_dev_build


@dataclass
class AdminConfig:
    hostname_pattern = re.compile(
        r"^(?=.{1,253}$)[a-zA-Z0-9]([a-zA-Z0-9-]{0,61}[a-zA-Z0-9])?(\.[a-zA-Z0-9]([a-zA-Z0-9-]{0,61}[a-zA-Z0-9])?)*$"
    )

    port: int = 7000  # New series not conflicting with sites
    timeout: int = 180  # seconds
    enabled: bool = False
    # A hash from pilot.internal.password_hash. Benches that predate the
    # hash_admin_password patch still hold cleartext, which verify_password accepts.
    password: str = ""
    jwt_secret: str = ""
    jwks_url: str = ""  # trust session tokens minted by a remote issuer publishing keys here
    # Required with jwks_url; binds remote tokens to this bench.
    jwks_audience: str = ""
    domain: str = ""
    tls: bool = False
    # Write Pilot endpoints and the site auth token into new sites'
    # site_config.json. Disable to keep sites looking self-hosted to Frappe.
    allow_site_to_pilot_communication: bool = True
    route: RoutePolicy | None = None
    allow_bench_management: bool = field(default_factory=default_allow_bench_management)
    # Break-glass codes for when no enrolled device is available. Stored in the clear so
    # an operator with server access can still read them; the API returns them only when
    # they are issued, never on demand.
    recovery_codes: list[str] = field(default_factory=list)
    # Only devices on the VPN open Pilot. Central still reaches its API.
    is_vpn_only: bool = False

    @property
    def central_url(self) -> str:
        """Central's origin. Central serves its JWKS from its own host."""
        url = urlsplit(self.jwks_url)
        return f"{url.scheme}://{url.netloc}" if url.scheme and url.netloc else ""

    @classmethod
    def from_dict(cls, data: dict) -> "AdminConfig":
        """The Admin config from its TOML table."""
        return cls(
            port=data.get("port", 7000),
            timeout=data.get("timeout", 180),
            enabled=data.get("enabled", False),
            password=data.get("password", ""),
            jwt_secret=data.get("jwt_secret", ""),
            jwks_url=data.get("jwks_url", ""),
            jwks_audience=data.get("jwks_audience", ""),
            domain=data.get("domain", ""),
            tls=data.get("tls", False),
            allow_site_to_pilot_communication=data.get("allow_site_to_pilot_communication", True),
            route=RoutePolicy.from_dict(data["route"]) if data.get("route") else None,
            allow_bench_management=data.get("allow_bench_management", default_allow_bench_management()),
            recovery_codes=list(data.get("recovery_codes", [])),
            is_vpn_only=bool(data.get("is_vpn_only", False)),
        )

    def set_password(self, password: str) -> None:
        """Store a new password, hashed. The cleartext is never written anywhere."""
        from pilot.internal.password_hash import hash_password, is_hashed

        self.password = password if is_hashed(password) else hash_password(password)

    def verify_password(self, password: str) -> bool:
        """Whether the password matches the saved hash."""
        from pilot.internal.password_hash import verify_password

        return verify_password(password, self.password)

    @property
    def internal_port(self) -> int:
        """Localhost-only port behind nginx, where the bench's Pilot daemon serves the Admin."""
        return self.port + 1

    @property
    def route_policy(self) -> RoutePolicy:
        """The Admin route, or a direct route."""
        return self.route or RoutePolicy.direct(self.tls)

    def validate(self, production_enabled: bool, bench_name: str) -> None:
        """Raise when the Admin config is invalid."""
        if not self.domain:
            if production_enabled:
                raise ConfigError(
                    f"admin.domain is required in production but is missing for bench '{bench_name}'. "
                    f"Set it in bench.toml (e.g. admin.example.com) or pass "
                    f"'pilot setup production --admin-domain <domain>'."
                )
            return
        if not self.hostname_pattern.match(self.domain):
            raise ConfigError(f"admin.domain '{self.domain}' is not a valid hostname (bench '{bench_name}').")
