from __future__ import annotations

import copy
import re
import tomllib
from collections.abc import Callable, Iterator, Mapping
from contextlib import contextmanager
from dataclasses import dataclass, field, fields, replace
from pathlib import Path
from typing import Any, ClassVar

from pilot.config.admin import AdminConfig
from pilot.config.alert_limit import ResourceLimitConfig
from pilot.config.app import AppConfig
from pilot.config.build import BuildConfig
from pilot.config.central import CentralConfig
from pilot.config.common import CommonConfig
from pilot.config.firewall import FirewallConfig, FirewallRule
from pilot.config.frappe_cloud import FrappeCloudConfig
from pilot.config.gunicorn import GunicornConfig
from pilot.config.letsencrypt import LetsEncryptConfig
from pilot.config.lite_mode import LiteModeConfig
from pilot.config.llm import LLMConfig
from pilot.config.mariadb import MariaDBConfig
from pilot.config.migration_backup import MigrationBackupConfig
from pilot.config.nginx import NginxConfig
from pilot.config.postgres import PostgresConfig
from pilot.config.processes import ProcessesConfig
from pilot.config.production import ProductionConfig
from pilot.config.proxy import ProxyConfig
from pilot.config.redis import RedisConfig
from pilot.config.s3 import S3Config
from pilot.config.schema import TomlSchema, field_names
from pilot.config.telemetry import TelemetryConfig
from pilot.config.waf import WafCondition, WafConfig, WafRule
from pilot.config.webhook import WebhookEndpoint, validate_webhook_endpoints
from pilot.config.worker import WorkerConfig, WorkerGroup, parse_timeout
from pilot.exceptions import ConfigError
from pilot.internal.atomic_file import (
    atomic_write_private_text,
    exclusive_file_lock,
    replace_private_text_locked,
)
from pilot.internal.toml import ConfigDict, Toml

# Wizard-editable flat key -> BenchConfig attribute path.
FLAT_KEYS = {
    "bench_name": "name",
    "python": "python_version",
    "socketio_backend": "socketio_backend",
    "watch_apps_js": "watch_apps_js",
    "reload_python": "reload_python",
    "watch_admin_js": "watch_admin_js",
    "db_type": "db_type",
    "enable_code_editor": "enable_code_editor",
    "mariadb_password": "mariadb.root_password",
    "mariadb_admin_user": "mariadb.admin_user",
    "mariadb_socket_path": "mariadb.socket_path",
    "mariadb_host": "mariadb.host",
    "mariadb_existing": "mariadb.existing",
    # DB ports are flat settings but not offset-managed; the server is shared.
    "mariadb_port": "mariadb.port",
    "postgres_password": "postgres.root_password",
    "postgres_admin_user": "postgres.admin_user",
    "postgres_port": "postgres.port",
    "postgres_host": "postgres.host",
    "postgres_existing": "postgres.existing",
    "admin_enabled": "admin.enabled",
    "admin_password": "admin.password",
    "admin_domain": "admin.domain",
    "admin_tls": "admin.tls",
    "admin_allow_site_to_pilot_communication": "admin.allow_site_to_pilot_communication",
    "admin_jwks_url": "admin.jwks_url",
    "admin_jwks_audience": "admin.jwks_audience",
    "admin_allow_bench_management": "admin.allow_bench_management",
    "letsencrypt_email": "letsencrypt.email",
    "production_process_manager": "production.process_manager",
    "production_sandbox": "production.sandbox",
    "lite_mode_enabled": "lite_mode.enabled",
}

# Framework branches the setup wizard offers, newest/recommended first.
FRAMEWORK_BRANCHES = ["version-16", "develop"]
ONBOARDING_STATES = ("", "minimized", "dismissed")

@dataclass
class SQLiteConfig:
    """Optional SQLite pragmas propagated to common_site_config.json."""

    busy_timeout_seconds: int | None = None
    synchronous: str | None = None
    cache_size_kb: int | None = None
    mmap_size: int | None = None
    temp_store: str | None = None
    wal_autocheckpoint: int | None = None
    journal_size_limit: int | None = None

    @classmethod
    def from_dict(cls, data: dict) -> "SQLiteConfig":
        return cls(**{f.name: data[f.name] for f in fields(cls) if f.name in data})

    def validate(self) -> None:
        for name, value in vars(self).items():
            if value is None:
                continue
            if name in ("synchronous", "temp_store"):
                allowed = ("NORMAL", "FULL", "OFF", "EXTRA") if name == "synchronous" else ("FILE", "MEMORY", "DEFAULT")
                if value not in allowed:
                    raise ConfigError(f"sqlite.{name} must be one of {', '.join(allowed)}, got '{value}'.")
            elif type(value) is not int or value < (1 if name in ("busy_timeout_seconds", "cache_size_kb") else 0):
                raise ConfigError(f"sqlite.{name} must be an integer, got '{value}'.")


@dataclass(frozen=True)
class _Section:
    """Describe one nested bench.toml table and its read/write handlers."""

    attr: str
    read: Callable[[dict], Any]
    write: Callable[[BenchConfig], Any | None]


@dataclass
class BenchConfig:
    """A bench's configuration, validation, persistence, and wizard view."""

    port_min = 1
    port_max = 65535

    bench_name_pattern = re.compile(r"^[a-zA-Z][a-zA-Z0-9_-]*$")
    # Every host-wide user unit is named "pilot-<what>.service". A bench owns
    # "<name>-*", so a bench named pilot could not be told apart from them.
    reserved_bench_names = frozenset({"pilot"})
    default_data: ClassVar[dict] = {
        "bench": {"name": "", "python": "3.14"},
        "apps": [
            {
                "name": "frappe",
                "repo": "https://github.com/frappe/frappe",
                "branch": FRAMEWORK_BRANCHES[0],
            }
        ],
    }
    # Wizard suggestion for a brand-new host with no common_config.toml yet.
    default_common_config = CommonConfig(mariadb=MariaDBConfig(root_password="root"))
    # Offset-managed ports stay out of wizard/settings input.
    port_fields = ("http_port", "socketio_port", "redis.cache_port", "redis.queue_port", "admin.port")
    sections: ClassVar[tuple[_Section, ...]] = (
        _Section(
            "redis",
            lambda data: RedisConfig.from_dict(data.get("redis", {})),
            lambda config: config._redis_section(),
        ),
        _Section(
            "workers",
            lambda data: WorkerConfig.from_dict(data.get("workers", [])),
            lambda config: config._workers_section(),
        ),
        _Section(
            "production",
            lambda data: ProductionConfig.from_dict(data.get("production")),
            lambda config: config._production_section(),
        ),
        _Section(
            "lite_mode",
            lambda data: LiteModeConfig.from_dict(data.get("lite_mode", {})),
            lambda config: config._lite_mode_section() if config.lite_mode.enabled else None,
        ),
        _Section(
            "gunicorn",
            lambda data: GunicornConfig.from_dict(data.get("gunicorn", {})),
            lambda config: config._gunicorn_section(),
        ),
        _Section(
            "sqlite",
            lambda data: SQLiteConfig.from_dict(data.get("sqlite", {})),
            lambda config: config._sqlite_section() if config.sqlite != SQLiteConfig() else None,
        ),
        _Section(
            "build",
            lambda data: BuildConfig.from_dict(data.get("build", {})),
            lambda config: config._build_section() if config.build.memory_limit_mb else None,
        ),
        _Section(
            "migration_backup",
            lambda data: MigrationBackupConfig.from_dict(data.get("migration_backup", {})),
            lambda config: vars(config.migration_backup) if config.migration_backup != MigrationBackupConfig() else None,
        ),
        _Section(
            "processes",
            lambda data: ProcessesConfig.from_dict(data.get("processes", {})),
            lambda config: {"disabled": config.processes.disabled} if config.processes.disabled else None,
        ),
        _Section(
            "admin",
            lambda data: AdminConfig.from_dict(data.get("admin", {})),
            lambda config: config._admin_section(),
        ),
        _Section(
            "firewall",
            lambda data: FirewallConfig.from_dict(data.get("firewall")),
            lambda config: (
                config._firewall_section() if (config.firewall.enabled or config.firewall.rules) else None
            ),
        ),
        _Section(
            "waf",
            lambda data: WafConfig.from_dict(data.get("waf")),
            lambda config: config._waf_section() if config.waf != WafConfig() else None,
        ),
        _Section(
            "s3",
            lambda data: S3Config(**BenchConfig._known_fields(S3Config, data.get("s3", {}))),
            lambda config: (
                config._s3_section()
                if (
                    config.s3.access_key
                    or config.s3.secret_key
                    or config.s3.bucket
                    or config.s3.provider
                    or config.s3.region
                    or config.s3.endpoint_url
                )
                else None
            ),
        ),
        _Section(
            "llm",
            lambda data: LLMConfig(**BenchConfig._known_fields(LLMConfig, data.get("llm", {}))),
            lambda config: config._llm_section() if (config.llm.api_key or config.llm.provider) else None,
        ),
    )

    FILENAME: ClassVar[str] = "bench.toml"

    name: str
    python_version: str
    mariadb: MariaDBConfig
    redis: RedisConfig
    workers: WorkerConfig
    postgres: PostgresConfig = field(default_factory=PostgresConfig)
    apps: list[AppConfig] = field(default_factory=list)
    http_port: int = 8000
    socketio_port: int = 9000
    socketio_backend: str = "node"
    watch_apps_js: bool = True
    reload_python: bool = True
    watch_admin_js: bool = False
    # The single database engine for this bench's sites: "mariadb" or "postgres".
    db_type: str = "mariadb"
    default_branch: str = ""
    enable_code_editor: bool = True
    # Whether `uv pip install -e` pulls an app's `dev` extra, such as frappe's watchdog.
    install_dev_extra: bool = True
    onboarding: str = ""
    # This bench's own country, when it differs from the server's; see Bench.country.
    country: str = ""
    # common_config.toml's country, shared by every bench.
    server_country: str = ""
    production: ProductionConfig = field(default_factory=ProductionConfig)
    lite_mode: LiteModeConfig = field(default_factory=LiteModeConfig)
    nginx: NginxConfig = field(default_factory=NginxConfig)
    gunicorn: GunicornConfig = field(default_factory=GunicornConfig)
    sqlite: SQLiteConfig = field(default_factory=SQLiteConfig)
    build: BuildConfig = field(default_factory=BuildConfig)
    migration_backup: MigrationBackupConfig = field(default_factory=MigrationBackupConfig)
    processes: ProcessesConfig = field(default_factory=ProcessesConfig)
    letsencrypt: LetsEncryptConfig = field(default_factory=LetsEncryptConfig)
    admin: AdminConfig = field(default_factory=AdminConfig)
    central: CentralConfig = field(default_factory=CentralConfig)
    proxy: ProxyConfig = field(default_factory=ProxyConfig)
    telemetry: TelemetryConfig = field(default_factory=TelemetryConfig)
    firewall: FirewallConfig = field(default_factory=FirewallConfig)
    waf: WafConfig = field(default_factory=WafConfig)
    s3: S3Config = field(default_factory=S3Config)
    llm: LLMConfig = field(default_factory=LLMConfig)
    resource_limits: ResourceLimitConfig = field(default_factory=ResourceLimitConfig)
    webhook_endpoints: list[WebhookEndpoint] = field(default_factory=list)
    frappe_cloud: FrappeCloudConfig = field(default_factory=FrappeCloudConfig)
    # What common_config.toml held when this was read, so a write can tell which
    # shared settings this view changed. Not a setting itself: kept out of
    # equality so it never makes a write look necessary, and out of repr.
    _common_baseline: CommonConfig | None = field(default=None, compare=False, repr=False)

    # -- construction --

    @classmethod
    def from_file(cls, path: Path) -> "BenchConfig":
        """Read and validate bench.toml from an arbitrary path."""
        with path.open("rb") as fh:
            data = tomllib.load(fh)
        config = cls._from_dict(data, common=cls._read_common(path))
        config.validate()
        return config

    @classmethod
    def default(cls, name: str = "", benches_root: Path | None = None) -> "BenchConfig":
        """Build a fresh config from the setup wizard's baseline values."""
        common = CommonConfig.read(benches_root) if benches_root else copy.deepcopy(cls.default_common_config)
        data = copy.deepcopy(cls.default_data)
        data["bench"]["name"] = name
        return cls._from_dict(data, common=common)

    @classmethod
    def default_flat_settings(cls) -> dict:
        """Default value for every wizard/settings flat key, except bench_name."""
        return {key: value for key, value in cls.default()._to_flat_dict().items() if key != "bench_name"}

    @classmethod
    def from_flat(
        cls,
        name: str,
        settings: dict | None = None,
        port_offset: int = 0,
        benches_root: Path | None = None,
    ) -> "BenchConfig":
        """Build a config from the setup wizard/settings API's flat-key input."""
        config = cls.default(name, benches_root=benches_root)
        config._apply_flat_settings(settings or {})
        if name:
            config.name = name
        if port_offset:
            for path in cls.port_fields:
                _set_path(config, path, _get_path(config, path) + port_offset)
        return config

    @classmethod
    def _from_dict(
        cls, data: dict, *, common: CommonConfig | None = None, strict: bool = False
    ) -> "BenchConfig":
        """The bench config from its TOML data and the common config."""
        cls._report_unknown_fields(data, strict=strict)
        if "nginx" in data:
            raise ConfigError(
                "[nginx] belongs in common_config.toml, not bench.toml: nginx is shared by every bench."
            )
        common = common or CommonConfig()
        bench_data = data.get("bench", {})
        apps = [
            AppConfig(
                name=a.get("name", ""),
                repo=a.get("repo", ""),
                branch=a.get("branch", ""),
                branches=a.get("branches", []),
                path=a.get("path", ""),
                follow_branch=bool(a.get("follow_branch", False)),
            )
            for a in data.get("apps", [])
        ]
        sections = {section.attr: section.read(data) for section in cls.sections}
        config = cls(
            name=bench_data.get("name", ""),
            python_version=bench_data.get("python", ""),
            http_port=bench_data.get("http_port", 8000),
            socketio_port=bench_data.get("socketio_port", 9000),
            socketio_backend=bench_data.get("socketio_backend", "node"),
            watch_apps_js=bench_data.get("watch_apps_js", True),
            reload_python=bench_data.get("reload_python", True),
            watch_admin_js=bench_data.get("watch_admin_js", False),
            db_type=bench_data.get("db_type", "mariadb"),
            default_branch=bench_data.get("default_branch", ""),
            enable_code_editor=bench_data.get("enable_code_editor", True),
            install_dev_extra=bench_data.get("install_dev_extra", True),
            onboarding=bench_data.get("onboarding", ""),
            country=bench_data.get("country", ""),
            server_country=common.country,
            apps=apps,
            mariadb=common.mariadb,
            postgres=common.postgres,
            letsencrypt=common.letsencrypt,
            nginx=common.nginx,
            central=common.central,
            proxy=common.proxy,
            telemetry=common.telemetry,
            resource_limits=common.resource_limits,
            webhook_endpoints=common.webhook_endpoints,
            frappe_cloud=common.frappe_cloud,
            **sections,
        )
        config.admin.jwks_url = common.jwks_url
        config.admin.jwks_audience = common.jwks_audience
        # What the shared file held when this was read, so a later write can tell
        # which shared settings this view actually changed.
        config._common_baseline = copy.deepcopy(common)
        return config

    @staticmethod
    def _known_fields(dataclass_type: type, data: dict) -> dict:
        """Keep only fields declared by the dataclass."""
        known = {f.name for f in fields(dataclass_type)}
        return {k: v for k, v in data.items() if k in known}

    @classmethod
    def _report_unknown_fields(cls, data: dict, *, strict: bool) -> None:
        """Optionally reject keys outside the known config schema."""
        if not strict:
            return
        paths = cls.unknown_config_paths(data)
        if paths:
            raise ConfigError(f"bench.toml has unrecognized fields: {', '.join(paths)}")

    # -- validation --

    def validate(self) -> None:
        """Raise when the bench config is invalid."""
        self._validate_required_fields()
        self._validate_bench_name()
        self._validate_app_names_unique()
        self._validate_ports()
        self._validate_socketio_backend()
        self._validate_db_type()
        self._validate_external_urls()
        self.redis.validate()
        self.workers.validate()
        self.letsencrypt.validate()
        self.mariadb.validate()
        self.gunicorn.validate()
        self.sqlite.validate()
        self.build.validate()
        self.migration_backup.validate()
        self.processes.validate()
        self.lite_mode.validate()
        self.production.validate(self.name)
        self.admin.validate(self.production.enabled, self.name)
        self.firewall.validate()
        self.waf.validate(self.nginx.client_max_body_size)
        self.llm.validate()
        self.resource_limits.validate()
        validate_webhook_endpoints(self.webhook_endpoints)

    def _validate_required_fields(self) -> None:
        """Raise when a required field is empty."""
        if not self.name:
            raise ConfigError("bench.name is required and must not be empty.")
        if not self.python_version:
            raise ConfigError("bench.python is required and must not be empty.")
        for app in self.apps:
            self._validate_app(app)

    def _validate_app(self, app: AppConfig) -> None:
        """Raise when an app entry is invalid."""
        if app.is_linked:
            if not app.name:
                raise ConfigError(f"Linked app at '{app.path}' must have a name.")
            return
        if not app.name or not app.repo or not app.branch:
            raise ConfigError(f"App '{app.name or '(unnamed)'}' must have name, repo, and branch.")
        if app.branches and app.branch not in app.branches:
            raise ConfigError(
                f"App '{app.name}': active branch '{app.branch}' is not listed in branches {app.branches}."
            )

    def _validate_bench_name(self) -> None:
        """Raise when the bench name is invalid."""
        if not self.bench_name_pattern.match(self.name):
            raise ConfigError(
                f"bench.name '{self.name}' is invalid. Must start with a letter and contain only letters, digits, underscores, or hyphens."
            )
        if self.name in self.reserved_bench_names:
            raise ConfigError(
                f"bench.name '{self.name}' is reserved: this host's own services are named "
                f"'{self.name}-<service>', so a bench of this name could not be told apart "
                f"from them."
            )

    def _validate_app_names_unique(self) -> None:
        """Raise when two apps share a name."""
        names = [app.name for app in self.apps]
        seen = set()
        for name in names:
            if name in seen:
                raise ConfigError(f"Duplicate app name '{name}'. App names must be unique.")
            seen.add(name)

    def _validate_ports(self) -> None:
        """Raise when a port is invalid or used twice."""
        ports = {
            "bench.http_port": self.http_port,
            "bench.socketio_port": self.socketio_port,
            "mariadb.port": self.mariadb.port,
            "postgres.port": self.postgres.port,
        }
        for name, port in ports.items():
            if not (self.port_min <= port <= self.port_max):
                raise ConfigError(
                    f"{name} {port} is out of range. Must be between {self.port_min} and {self.port_max}."
                )

    def _validate_socketio_backend(self) -> None:
        """Raise when the realtime backend is unknown."""
        if self.socketio_backend not in ("python", "node"):
            raise ConfigError(
                f"bench.socketio_backend '{self.socketio_backend}' is invalid. Must be 'python' or 'node'."
            )

    def _validate_external_urls(self) -> None:
        """Every endpoint this bench fetches from, checked before anything reaches it."""
        from pilot.internal.validators import validate_external_url

        endpoints = {
            "admin.jwks_url": self.admin.jwks_url,
            "telemetry.endpoint": self.telemetry.endpoint,
            "frappe_cloud.url": self.frappe_cloud.url,
            "llm.api_base": self.llm.api_base,
            "s3.endpoint_url": self.s3.endpoint_url,
        }
        for name, url in endpoints.items():
            if error := validate_external_url(url, name):
                raise ConfigError(error)

    def _validate_db_type(self) -> None:
        """Raise when the database type is unknown."""
        if self.db_type not in ("mariadb", "postgres", "sqlite"):
            raise ConfigError(
                f"bench.db_type '{self.db_type}' is invalid. Must be 'mariadb', 'postgres', or 'sqlite'."
            )

    # -- derived data --

    @property
    def admin_url(self) -> str:
        """Where the Admin UI answers: its public domain in production, localhost otherwise."""
        if self.production.enabled:
            return f"{self.admin.route_policy.public_scheme}://{self.admin.domain}"
        return f"http://localhost:{self.admin.port}"

    @property
    def framework_app(self) -> AppConfig:
        """The framework app, which is the first app."""
        if not self.apps:
            return AppConfig(name="frappe", repo="", branch="")
        return self.apps[0]

    def get_app_by_name(self, name: str) -> AppConfig:
        """The app config with this name; raise KeyError when there is none."""
        for app in self.apps:
            if app.name == name:
                return app
        raise KeyError(f"No app named '{name}' found in config.")

    # -- file store --

    @classmethod
    def toml_path(cls, bench_root: Path) -> Path:
        """Resolve either a bench directory or an explicit bench.toml path."""
        path = Path(bench_root)
        return path / cls.FILENAME if path.is_dir() else path

    @classmethod
    def _benches_root(cls, bench_root: Path) -> Path:
        """Return the parent directory containing sibling benches."""
        path = Path(bench_root)
        bench_dir = path if path.is_dir() else path.parent
        return bench_dir.parent

    @classmethod
    def _read_common(cls, bench_root: Path | None) -> CommonConfig | None:
        """Read host-shared config, or return None without a bench root."""
        return CommonConfig.read(cls._benches_root(bench_root)) if bench_root else None

    @classmethod
    def exists(cls, bench_root: Path) -> bool:
        """Whether the bench has a bench.toml."""
        return cls.toml_path(bench_root).exists()

    @classmethod
    def read(
        cls,
        bench_root: Path,
        *,
        validate: bool = True,
        strict: bool = False,
        common: CommonConfig | None = None,
    ) -> "BenchConfig":
        """Typed config. ``validate=False`` parses a half-configured file; ``common`` overrides the shared file."""
        path = cls.toml_path(bench_root)
        data = Toml.loads(path.read_text(encoding="utf-8"))
        if common is None:
            common = cls._read_common(bench_root)
        config = cls._from_dict(data, common=common, strict=strict)
        if validate:
            config.validate()
        return config

    @classmethod
    def read_raw(cls, bench_root: Path) -> dict:
        """Parsed TOML as a plain dict, preserving every section as written."""
        return Toml.loads(cls.toml_path(bench_root).read_text(encoding="utf-8"))

    @classmethod
    def get_linked_app_paths(cls, bench_root: Path) -> list[Path]:
        """Resolved checkouts linked into apps/, parsed without validation."""
        try:
            apps = cls.read_raw(bench_root).get("apps", [])
            return [Path(app["path"]).resolve() for app in apps if app.get("path")]
        except (OSError, RuntimeError, AttributeError, TypeError, tomllib.TOMLDecodeError) as error:
            raise ConfigError(f"Cannot read {cls.toml_path(bench_root)}: {error}") from error

    @classmethod
    def read_flat(cls, bench_root: Path) -> dict:
        """Wizard's flat-key settings dict (parse-only)."""
        with open(cls.toml_path(bench_root), "rb") as fh:
            data = tomllib.load(fh)
        return cls._from_dict(data, common=cls._read_common(bench_root))._to_flat_dict()

    def write(self, bench_root: Path) -> None:
        """Validate and write bench.toml and the common config."""
        atomic_write_private_text(self.toml_path(bench_root), self._validated_dumps(bench_root))
        self._write_common(bench_root)

    @classmethod
    @contextmanager
    def open(cls, bench_root: Path, mode: str = "rw") -> Iterator:
        """Lock bench.toml for one read-modify-write transaction."""
        if mode not in ("rw", "raw"):
            raise ValueError(f"Unsupported mode: {mode!r}. Use 'rw' or 'raw'.")
        path = cls.toml_path(bench_root)
        with exclusive_file_lock(path):
            if mode == "raw":
                data = Toml.loads(path.read_text(encoding="utf-8"))
                original_data = copy.deepcopy(data)
                yield data
                if data != original_data:
                    content = Toml.dumps(data)
                    cls._validate_serialized(content, bench_root)
                    replace_private_text_locked(path, content)
            else:
                config = cls.read(bench_root)
                original_config = copy.deepcopy(config)
                yield config
                if config != original_config:
                    replace_private_text_locked(path, config._validated_dumps(bench_root))
                    config._write_common(bench_root)

    @classmethod
    def write_flat(cls, bench_root: Path, name: str, settings: dict, port_offset: int = 0) -> None:
        """Atomically apply flat settings without replacing other TOML fields."""
        path = cls.toml_path(bench_root)
        with exclusive_file_lock(path):
            if path.exists():
                original = Toml.loads(path.read_text(encoding="utf-8"))
                config = cls._from_dict(original, common=cls._read_common(bench_root))
                config._apply_flat_settings(settings)
                if name:
                    config.name = name
                replacement = Toml.loads(config._validated_dumps(bench_root))
                content = Toml.dumps(cls._preserve_unknown_config(original, replacement))
                cls._validate_serialized(content, bench_root)
            else:
                config = cls.from_flat(
                    name, settings, port_offset=port_offset, benches_root=cls._benches_root(bench_root)
                )
                content = config._validated_dumps(bench_root)
            replace_private_text_locked(path, content)
            config._write_common(bench_root)

    @classmethod
    def write_raw(cls, bench_root: Path, data: dict) -> None:
        """Validate and write raw TOML data to bench.toml."""
        content = Toml.dumps(data)
        cls._validate_serialized(content, bench_root)
        atomic_write_private_text(cls.toml_path(bench_root), content)

    def _write_common(self, bench_root: Path) -> None:
        """Persist shared settings to common_config.toml.

        Starts from the baseline, so a shared field this view does not carry
        keeps its value instead of being written back as its default.
        """
        common = replace(
            self._common_baseline or CommonConfig(),
            mariadb=self.mariadb,
            postgres=self.postgres,
            letsencrypt=self.letsencrypt,
            nginx=self.nginx,
            central=self.central,
            proxy=self.proxy,
            telemetry=self.telemetry,
            resource_limits=self.resource_limits,
            webhook_endpoints=self.webhook_endpoints,
            frappe_cloud=self.frappe_cloud,
            jwks_url=self.admin.jwks_url,
            jwks_audience=self.admin.jwks_audience,
            country=self.server_country,
        )
        # This view of the shared file was read without holding its lock, so only
        # the settings it actually changed are applied - writing all of them back
        # would undo whatever another bench committed in the meantime.
        CommonConfig.apply_changes(self._benches_root(bench_root), self._common_baseline, common)

    @classmethod
    def _validate_serialized(cls, content: str, bench_root: Path | None = None) -> None:
        """Raise when the TOML text does not load as a valid config."""
        config = cls._from_dict(Toml.loads(content), common=cls._read_common(bench_root))
        config.validate()

    def _validated_dumps(self, bench_root: Path | None = None) -> str:
        """The validated TOML text."""
        self.validate()
        content = self.dumps()
        self._validate_serialized(content, bench_root)
        return content

    # -- TOML serialization --

    def dumps(self) -> str:
        """The config as TOML text."""
        return Toml.dumps(self._to_toml_dict())

    def _to_toml_dict(self) -> ConfigDict:
        """The config as TOML tables."""
        data: ConfigDict = {"bench": self._bench_section(), "apps": self._apps_section()}
        for section in self.sections:
            value = section.write(self)
            if value is not None:
                data[section.attr] = value
        return data

    def _bench_section(self) -> ConfigDict:
        """The [bench] table."""
        bench: ConfigDict = {
            "name": self.name,
            "python": self.python_version,
            "http_port": self.http_port,
            "socketio_port": self.socketio_port,
            "socketio_backend": self.socketio_backend,
            "watch_apps_js": self.watch_apps_js,
            "reload_python": self.reload_python,
            "watch_admin_js": self.watch_admin_js,
            "db_type": self.db_type,
            "enable_code_editor": self.enable_code_editor,
            "install_dev_extra": self.install_dev_extra,
        }
        if self.default_branch:
            bench["default_branch"] = self.default_branch
        if self.onboarding:
            bench["onboarding"] = self.onboarding
        if self.country:
            bench["country"] = self.country
        return bench

    def _apps_section(self) -> list[ConfigDict]:
        """The [[apps]] tables."""
        apps: list[ConfigDict] = []
        for app in self.apps:
            if app.is_linked:
                apps.append({"name": app.name, "path": app.path})
                continue
            app_data: ConfigDict = {"name": app.name, "repo": app.repo, "branch": app.branch}
            if app.branches:
                app_data["branches"] = app.branches
            if app.follow_branch:
                app_data["follow_branch"] = True
            apps.append(app_data)
        return apps

    def _redis_section(self) -> ConfigDict:
        """The [redis] table."""
        redis: ConfigDict = {
            "cache_port": self.redis.cache_port,
            "queue_port": self.redis.queue_port,
        }
        if self.redis.version:
            redis["version"] = self.redis.version
        if not self.redis.redisearch:
            redis["redisearch"] = False
        return redis

    def _workers_section(self) -> list[ConfigDict]:
        """The [[workers]] tables."""
        # TOML has no null, so an unset timeout is left out.
        return [
            {key: value for key, value in group.to_dict().items() if value is not None}
            for group in self.workers.groups
        ]

    def _production_section(self) -> ConfigDict:
        """The [production] table."""
        production: ConfigDict = {"enabled": self.production.enabled}
        if self.production.process_manager:
            production["process_manager"] = self.production.process_manager
        if self.production.sandbox is not None:
            production["sandbox"] = self.production.sandbox
        return production

    def _lite_mode_section(self) -> ConfigDict:
        """The [lite_mode] table."""
        return {
            "enabled": self.lite_mode.enabled,
            "restart_after_requests": self.lite_mode.restart_after_requests,
            "restart_after_jobs": self.lite_mode.restart_after_jobs,
            "restart_idle_seconds": self.lite_mode.restart_idle_seconds,
            "request_drain_seconds": self.lite_mode.request_drain_seconds,
            "job_drain_seconds": self.lite_mode.job_drain_seconds,
        }

    def _gunicorn_section(self) -> ConfigDict:
        # Unset workers follow the host's CPUs, so a resized VM is picked up on the next restart.
        return {
            **({"workers": self.gunicorn.workers} if self.gunicorn.workers else {}),
            "threads": self.gunicorn.threads,
            "timeout": self.gunicorn.timeout,
            "worker_class": self.gunicorn.worker_class,
            "max_requests": self.gunicorn.max_requests,
            "max_requests_jitter": self.gunicorn.max_requests_jitter,
            **({"malloc_arena_max": self.gunicorn.malloc_arena_max} if self.gunicorn.malloc_arena_max is not None else {}),
        }

    def _sqlite_section(self) -> ConfigDict:
        """The [sqlite] table, with unset pragmas left out."""
        return {key: value for key, value in vars(self.sqlite).items() if value is not None}

    def _build_section(self) -> ConfigDict:
        """The [build] table."""
        return {"memory_limit_mb": self.build.memory_limit_mb}

    def _admin_section(self) -> ConfigDict:
        """The [admin] table."""
        admin: ConfigDict = {
            "port": self.admin.port,
            "timeout": self.admin.timeout,
            "enabled": self.admin.enabled,
            "password": self.admin.password,
            "domain": self.admin.domain,
            "tls": self.admin.tls,
            "allow_site_to_pilot_communication": self.admin.allow_site_to_pilot_communication,
            "allow_bench_management": self.admin.allow_bench_management,
        }
        if self.admin.route:
            admin["route"] = self.admin.route.to_dict()
        # jwks_url/jwks_audience are host-shared (common_config.toml), not written here.
        optional_admin = {
            "jwt_secret": self.admin.jwt_secret,
            "recovery_codes": self.admin.recovery_codes,
        }
        admin.update({key: value for key, value in optional_admin.items() if value})
        return admin

    def _firewall_section(self) -> ConfigDict:
        """The [firewall] table."""
        return {
            "enabled": self.firewall.enabled,
            "default": self.firewall.default,
            "rules": [
                {
                    "ip": rule.ip,
                    "action": rule.action,
                    "description": rule.description,
                }
                for rule in self.firewall.rules
            ],
        }

    def _waf_section(self) -> ConfigDict:
        """The [waf] table."""
        waf = self.waf
        return {
            "enabled": waf.enabled,
            "mode": waf.mode,
            "paranoia": waf.paranoia,
            "inbound_threshold": waf.inbound_threshold,
            "body_limit": waf.body_limit,
            "inspect_responses": waf.inspect_responses,
            "exclusions": waf.exclusions,
            "exempt_paths": waf.exempt_paths,
            "custom_rules": [
                {
                    "name": rule.name,
                    "action": rule.action,
                    "match": rule.match,
                    "enabled": rule.enabled,
                    "conditions": [
                        {
                            "field": c.field,
                            "operator": c.operator,
                            "value": c.value,
                            "header_name": c.header_name,
                        }
                        for c in rule.conditions
                    ],
                }
                for rule in waf.custom_rules
            ],
        }

    def _s3_section(self) -> ConfigDict:
        """The [s3] table."""
        return {
            "access_key": self.s3.access_key,
            "secret_key": self.s3.secret_key,
            "bucket": self.s3.bucket,
            "provider": self.s3.provider,
            "region": self.s3.region,
            "endpoint_url": self.s3.endpoint_url,
            "upload_migration_backups": self.s3.upload_migration_backups,
        }

    def _llm_section(self) -> ConfigDict:
        """The [llm] table."""
        return {
            "provider": self.llm.provider,
            "api_key": self.llm.api_key,
            "model": self.llm.model,
            "max_tokens": self.llm.max_tokens,
            "api_base": self.llm.api_base,
        }

    # -- wizard flat-key interface --

    def _apply_flat_settings(self, settings: dict) -> None:
        """Apply flat settings, such as API fields."""
        for key, value in settings.items():
            self._apply_setting(key, value)

    def _apply_setting(self, key: str, value) -> None:
        """Apply one flat setting."""
        if key == "admin_password":
            self.admin.set_password(str(value))
        elif key == "production_sandbox":
            self.production.sandbox = _sandbox_setting(value)
        elif key in FLAT_KEYS:
            _set_path(self, FLAT_KEYS[key], value)
        elif key == "app_repo":
            self.apps[0].repo = str(value)
        elif key == "app_branch":
            self.apps[0].branch = str(value)
        elif key == "workers":
            self.workers.groups = _workers_to_groups(value)
        elif key == "production_process_manager":
            # Store the manager preference only. Production is enabled (and the
            # deployment built) by `pilot setup production`, never by editing config.
            self.production.process_manager = "" if str(value) in ("", "none") else str(value)
        # unknown keys (wizard extras like is_linux) are ignored

    def _to_flat_dict(self) -> dict:
        """Wizard/settings flat-key view of this config."""
        settings = {key: _get_path(self, path) for key, path in FLAT_KEYS.items()}
        app = self.framework_app
        settings["app_repo"] = app.repo
        settings["app_branch"] = app.branch
        settings["workers"] = [group.to_dict() for group in self.workers.groups]
        settings["production_process_manager"] = self.production.process_manager or "none"
        settings["country"] = self.country
        return settings

    # -- wizard defaults --

    @classmethod
    def default_ports(cls) -> dict[str, int]:
        """Default value for every port field, keyed by its dotted attribute path."""
        config = cls.default()
        return {path: _get_path(config, path) for path in cls.port_fields}

    @classmethod
    def current_port_offset(cls, toml_path: Path) -> int:
        """Return the offset already baked into an existing bench.toml."""
        if not toml_path.exists():
            return 0
        try:
            with open(toml_path, "rb") as f:
                data = tomllib.load(f)
            return (
                data.get("bench", {}).get("http_port", cls.default_ports()["http_port"])
                - cls.default_ports()["http_port"]
            )
        except (OSError, tomllib.TOMLDecodeError):
            return 0

    # -- unknown-field schema (older/foreign bench.toml compatibility) --

    @staticmethod
    def unknown_config_paths(data: Mapping) -> list[str]:
        """Return dotted paths for keys outside the declared schema."""
        return _bench_schema().get_unknown_paths(data)

    @staticmethod
    def _preserve_unknown_config(original: Mapping, replacement: Mapping) -> dict:
        """Keep fields outside the managed schema when replacing known config."""
        return _preserve_unknown(original, replacement, _bench_schema())


def _get_path(config: BenchConfig, path: str):
    """The value at a dotted path."""
    obj = config
    for part in path.split("."):
        obj = getattr(obj, part)
    return obj


def _set_path(config: BenchConfig, path: str, value) -> None:
    """Set the value at a dotted path."""
    *parents, leaf = path.split(".")
    obj = config
    for part in parents:
        obj = getattr(obj, part)
    current = getattr(obj, leaf)
    if isinstance(current, bool):
        value = _sbool(value)
    elif isinstance(current, int):
        value = int(value)
    elif isinstance(current, str):
        value = str(value)
    setattr(obj, leaf, value)


def _sandbox_setting(value) -> bool | None:
    """`production.sandbox` from a flat value. Empty or "default" unsets it."""
    if value is None or str(value).lower() in ("", "default"):
        return None
    parsed = _sbool(value)
    if not isinstance(parsed, bool):
        raise ConfigError(f"production_sandbox must be true, false or default, got {value!r}.")
    return parsed


def _sbool(value):
    """Frappe sbool: "true"/"1" become True, "false"/"0" become False."""
    if isinstance(value, str):
        lowered = value.lower()
        if lowered in ("true", "1"):
            return True
        if lowered in ("false", "0"):
            return False
    return value


def _workers_to_groups(value) -> list[WorkerGroup]:
    """Build worker groups from list or comma-separated queue settings."""
    if not isinstance(value, list) or not value:
        return WorkerConfig().groups
    groups = []
    for entry in value:
        queues = entry.get("queues") or []
        if isinstance(queues, str):
            queues = [q.strip() for q in queues.split(",") if q.strip()]
        queues = [str(q) for q in queues if str(q).strip()]
        if not queues:
            continue
        groups.append(
            WorkerGroup(
                queues=queues,
                count=max(1, int(entry.get("count", 1))),
                timeout=parse_timeout(entry.get("timeout")),
            )
        )
    return groups or WorkerConfig().groups


# The [bench] table flattens top-level fields whose keys differ from the
# BenchConfig attribute names (python vs python_version), so it is listed here.
_BENCH_KEYS = {
    "name",
    "python",
    "http_port",
    "socketio_port",
    "socketio_backend",
    "watch_apps_js",
    "reload_python",
    "watch_admin_js",
    "db_type",
    "default_branch",
    "enable_code_editor",
    "install_dev_extra",
    "onboarding",
    "country",
}


def _bench_schema() -> TomlSchema:
    """The schema of known bench.toml keys."""
    return TomlSchema(
        tables={
            "bench": TomlSchema(keys=set(_BENCH_KEYS) | {"allow_developer_mode"}),
            "redis": TomlSchema(keys=field_names(RedisConfig)),
            "production": TomlSchema(
                keys=field_names(ProductionConfig) | {"lightweight", "nginx", "use_companion_manager"}
            ),
            "lite_mode": TomlSchema(keys=field_names(LiteModeConfig)),
            "gunicorn": TomlSchema(keys=field_names(GunicornConfig)),
            "sqlite": TomlSchema(keys=field_names(SQLiteConfig)),
            "build": TomlSchema(keys=field_names(BuildConfig)),
            "migration_backup": TomlSchema(keys=field_names(MigrationBackupConfig)),
            "processes": TomlSchema(keys=field_names(ProcessesConfig)),
            "admin": TomlSchema(keys=field_names(AdminConfig)),
            "s3": TomlSchema(keys=field_names(S3Config)),
            "llm": TomlSchema(keys=field_names(LLMConfig)),
            "firewall": TomlSchema(
                keys=field_names(FirewallConfig) - {"rules"},
                arrays={"rules": TomlSchema(keys=field_names(FirewallRule))},
            ),
            "waf": TomlSchema(
                keys=field_names(WafConfig) - {"custom_rules"},
                arrays={
                    "custom_rules": TomlSchema(
                        keys=field_names(WafRule) - {"conditions"},
                        arrays={"conditions": TomlSchema(keys=field_names(WafCondition))},
                    )
                },
            ),
        },
        arrays={
            "apps": TomlSchema(keys=field_names(AppConfig)),
            "workers": TomlSchema(keys=field_names(WorkerGroup) | {"queue"}),
        },
    )


def _preserve_unknown(original: Mapping, replacement: Mapping, table: TomlSchema) -> dict:
    """The replacement table with the original's unknown keys kept."""
    result = copy.deepcopy(dict(replacement))
    for key, value in original.items():
        if key in table.tables and isinstance(value, Mapping):
            current = result.get(key, {})
            if isinstance(current, Mapping):
                result[key] = _preserve_unknown(value, current, table.tables[key])
        elif key in table.arrays and isinstance(value, list):
            current = result.get(key, [])
            if isinstance(current, list):
                result[key] = _preserve_unknown_array(value, current, table.arrays[key])
        elif not table.is_known(key):
            result[key] = copy.deepcopy(value)
    return result


def _preserve_unknown_array(original: list, replacement: list, table: TomlSchema) -> list:
    """The replacement array with the original's unknown keys kept."""
    result = copy.deepcopy(replacement)
    for index, (old_entry, new_entry) in enumerate(zip(original, result, strict=False)):
        if isinstance(old_entry, Mapping) and isinstance(new_entry, Mapping):
            result[index] = _preserve_unknown(old_entry, new_entry, table)
    return result
