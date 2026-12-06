from __future__ import annotations

from dataclasses import dataclass

_MEMORY_SHARE = 0.5
_MEMORY_PER_CONNECTION_MB = 10
_MIN_SHARED_BUFFERS_MB = 128
_MAX_SHARED_BUFFERS_MB = 8192
_MIN_CONNECTIONS = 100
_MAX_CONNECTIONS = 300


@dataclass(frozen=True)
class PostgresMemorySizing:
    """Startup values for Pilot's PostgreSQL."""

    total_memory_mb: int
    shared_buffers_mb: int
    effective_cache_size_mb: int
    max_connections: int

    @property
    def config_text(self) -> str:
        """The settings as postgresql.conf lines."""
        return (
            "# Managed by Pilot: sized from host memory.\n"
            f"# pilot-sized-for-memory-mb = {self.total_memory_mb}\n"
            f"shared_buffers = {self.shared_buffers_mb}MB\n"
            f"effective_cache_size = {self.effective_cache_size_mb}MB\n"
            f"max_connections = {self.max_connections}\n"
        )


def calculate_postgres_memory(total_memory_mb: int) -> PostgresMemorySizing:
    """Size PostgreSQL for half the host's memory; the benches keep the rest.

    Half of that goes to shared_buffers. Each warm connection keeps about 10 MB of
    catalog caches and plans, so the other half sets how many connections fit."""
    if total_memory_mb <= 0:
        raise ValueError("total_memory_mb must be greater than zero")
    postgres_memory_mb = int(total_memory_mb * _MEMORY_SHARE)
    shared_buffers_mb = min(_MAX_SHARED_BUFFERS_MB, max(_MIN_SHARED_BUFFERS_MB, postgres_memory_mb // 2))
    connections = (postgres_memory_mb - shared_buffers_mb) // _MEMORY_PER_CONNECTION_MB
    return PostgresMemorySizing(
        total_memory_mb=total_memory_mb,
        shared_buffers_mb=shared_buffers_mb,
        effective_cache_size_mb=max(shared_buffers_mb, postgres_memory_mb),
        max_connections=min(_MAX_CONNECTIONS, max(_MIN_CONNECTIONS, connections // 10 * 10)),
    )
