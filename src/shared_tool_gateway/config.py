"""Environment-based configuration; application code contains no environment-specific values."""

from __future__ import annotations

import os
from dataclasses import dataclass


@dataclass(frozen=True, slots=True)
class Settings:
    app_env: str = "local"
    log_level: str = "INFO"
    host: str = "127.0.0.1"
    port: int = 8000
    audit_log_path: str = "./var/invocations.jsonl"

    @classmethod
    def from_env(cls) -> Settings:
        """Create settings from environment variables, with safe local defaults."""
        try:
            port = int(os.getenv("PORT", "8000"))
        except ValueError as exc:
            raise ValueError("PORT must be an integer") from exc
        if not 1 <= port <= 65535:
            raise ValueError("PORT must be between 1 and 65535")
        audit_log_path = os.getenv("AUDIT_LOG_PATH", "./var/invocations.jsonl").strip()
        if not audit_log_path:
            raise ValueError("AUDIT_LOG_PATH must not be empty")

        return cls(
            app_env=os.getenv("APP_ENV", "local"),
            log_level=os.getenv("LOG_LEVEL", "INFO").upper(),
            host=os.getenv("HOST", "127.0.0.1"),
            port=port,
            audit_log_path=audit_log_path,
        )
