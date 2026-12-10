"""HTTP server entry points.

``app`` is the ASGI application, so ``uvicorn shared_tool_gateway.main:app`` still works. For
JSON logs on every line (application, uvicorn startup, and access), start the server with
``shared-tool-gateway-serve`` or ``python -m shared_tool_gateway.main``. That path passes the
gateway log config to uvicorn.
"""

from __future__ import annotations

import uvicorn

from .app import create_app
from .config import Settings
from .logging_config import uvicorn_log_config

app = create_app()


def serve() -> None:
    """Run the HTTP server with unified JSON logs. Host and port come from HOST and PORT."""
    settings = Settings.from_env()
    uvicorn.run(
        "shared_tool_gateway.main:app",
        host=settings.host,
        port=settings.port,
        log_config=uvicorn_log_config(settings.log_level),
        access_log=True,
    )


if __name__ == "__main__":
    serve()
