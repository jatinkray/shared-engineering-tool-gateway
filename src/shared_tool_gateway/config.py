"""Environment-based configuration; application code contains no environment-specific values."""

from __future__ import annotations

import os
from dataclasses import dataclass, field
from pathlib import Path

_BACKENDS = {"sample", "real"}
_AUDIT_BACKENDS = {"postgres", "jsonl"}


@dataclass(frozen=True, slots=True)
class Settings:
    app_env: str = "local"
    log_level: str = "INFO"
    host: str = "127.0.0.1"
    port: int = 8000
    # Dataclass default is jsonl so tests stay file-based; from_env defaults to postgres.
    audit_backend: str = "jsonl"
    audit_log_path: str = "./var/invocations.jsonl"
    audit_database_url: str = field(default="", repr=False)
    # "sample" serves packaged fixtures; "real" calls Gitea and Meilisearch over HTTP.
    tool_backend: str = "sample"
    tool_http_timeout: float = 5.0
    gitea_url: str = ""
    gitea_token: str = field(default="", repr=False)
    gitea_org: str = "engineering"
    meili_url: str = ""
    meili_key: str = field(default="", repr=False)
    meili_index: str = "documentation"

    @classmethod
    def from_env(cls) -> Settings:
        """Create settings from environment variables, with safe local defaults."""
        try:
            port = int(os.getenv("PORT", "8000"))
        except ValueError as exc:
            raise ValueError("PORT must be an integer") from exc
        if not 1 <= port <= 65535:
            raise ValueError("PORT must be between 1 and 65535")
        audit_backend = os.getenv("AUDIT_BACKEND", "postgres").strip().lower()
        if audit_backend not in _AUDIT_BACKENDS:
            raise ValueError("AUDIT_BACKEND must be 'postgres' or 'jsonl'")
        audit_log_path = os.getenv("AUDIT_LOG_PATH", "./var/invocations.jsonl").strip()
        if not audit_log_path:
            raise ValueError("AUDIT_LOG_PATH must not be empty")
        tool_backend = os.getenv("TOOL_BACKEND", "sample").strip().lower()
        if tool_backend not in _BACKENDS:
            raise ValueError("TOOL_BACKEND must be 'sample' or 'real'")
        try:
            timeout = float(os.getenv("TOOL_HTTP_TIMEOUT", "5"))
        except ValueError as exc:
            raise ValueError("TOOL_HTTP_TIMEOUT must be a number of seconds") from exc
        if timeout <= 0:
            raise ValueError("TOOL_HTTP_TIMEOUT must be greater than 0")
        settings = cls(
            app_env=os.getenv("APP_ENV", "local"),
            log_level=os.getenv("LOG_LEVEL", "INFO").upper(),
            host=os.getenv("HOST", "127.0.0.1"),
            port=port,
            audit_backend=audit_backend,
            audit_log_path=audit_log_path,
            audit_database_url=_secret("AUDIT_DATABASE_URL"),
            tool_backend=tool_backend,
            tool_http_timeout=timeout,
            gitea_url=os.getenv("GITEA_URL", "").strip().rstrip("/"),
            gitea_token=_secret("GITEA_TOKEN"),
            gitea_org=os.getenv("GITEA_ORG", "engineering").strip(),
            meili_url=os.getenv("MEILI_URL", "").strip().rstrip("/"),
            meili_key=os.getenv("MEILI_KEY", "").strip(),
            meili_index=os.getenv("MEILI_INDEX", "documentation").strip(),
        )
        if audit_backend == "postgres" and not settings.audit_database_url:
            raise ValueError("AUDIT_BACKEND=postgres requires AUDIT_DATABASE_URL")
        if tool_backend == "real":
            # Fail at startup, not on the first tool call, when the real backend is half-configured.
            missing = [
                name
                for name, value in (
                    ("GITEA_URL", settings.gitea_url),
                    ("MEILI_URL", settings.meili_url),
                )
                if not value
            ]
            if missing:
                raise ValueError(f"TOOL_BACKEND=real requires {', '.join(missing)}")
        return settings


def _secret(name: str) -> str:
    """Read ``NAME``, or else the file named by ``NAME_FILE`` (keeps tokens out of the env)."""
    value = os.getenv(name, "").strip()
    if value:
        return value
    path = os.getenv(f"{name}_FILE", "").strip()
    if not path:
        return ""
    try:
        return Path(path).read_text(encoding="utf-8").strip()
    except OSError as exc:
        # Only the variable name: the path or the error text could describe the secret's location.
        raise ValueError(f"{name}_FILE could not be read") from exc
