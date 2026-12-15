from dataclasses import dataclass

from pilot.exceptions import ConfigError


@dataclass
class GunicornConfig:
    workers: int | None = None  # None = one per CPU available to Pilot
    threads: int = 8
    timeout: int = 120
    worker_class: str = "gthread"
    max_requests: int = 2000  # recycle web worker after N requests to release heap; 0 = disabled
    max_requests_jitter: int = 500
    malloc_arena_max: int | None = None  # None = leave glibc's default arena count

    @classmethod
    def from_dict(cls, data: dict) -> "GunicornConfig":
        """The gunicorn config from its TOML table."""
        d = cls()
        return cls(
            workers=data.get("workers"),
            threads=data.get("threads", d.threads),
            timeout=data.get("timeout", d.timeout),
            worker_class=data.get("worker_class", d.worker_class),
            max_requests=data.get("max_requests", d.max_requests),
            max_requests_jitter=data.get("max_requests_jitter", d.max_requests_jitter),
            malloc_arena_max=data.get("malloc_arena_max", d.malloc_arena_max),
        )

    @property
    def worker_count(self) -> int:
        """The set worker count, or one per CPU available to Pilot."""
        from pilot.managers.platform import HostPlatform

        return self.workers or HostPlatform().available_cpu_count

    @staticmethod
    def is_positive_integer(value: object) -> bool:
        """Whether a value is a whole number of at least 1; a bool is not a number here."""
        return isinstance(value, int) and not isinstance(value, bool) and value >= 1

    def validate(self) -> None:
        """Raise when the gunicorn config is invalid."""
        if self.workers is not None and not self.is_positive_integer(self.workers):
            raise ConfigError(f"gunicorn.workers must be a positive integer, got '{self.workers}'.")
        if not self.is_positive_integer(self.threads):
            raise ConfigError(f"gunicorn.threads must be a positive integer, got '{self.threads}'.")
        if not self.is_positive_integer(self.timeout):
            raise ConfigError(f"gunicorn.timeout must be a positive integer, got '{self.timeout}'.")
        if not self.worker_class:
            raise ConfigError("gunicorn.worker_class must not be empty.")
        if not isinstance(self.max_requests, int) or self.max_requests < 0:
            raise ConfigError(
                f"gunicorn.max_requests must be a non-negative integer, got '{self.max_requests}'."
            )
        if not isinstance(self.max_requests_jitter, int) or self.max_requests_jitter < 0:
            raise ConfigError(
                f"gunicorn.max_requests_jitter must be a non-negative integer, got '{self.max_requests_jitter}'."
            )
        if self.malloc_arena_max is not None and not self.is_positive_integer(self.malloc_arena_max):
            raise ConfigError(f"gunicorn.malloc_arena_max must be positive, got '{self.malloc_arena_max}'.")
