"""FastAPI application exposing a consistent tool discovery/invocation contract."""

from __future__ import annotations

import contextlib
from collections.abc import AsyncIterator
from typing import Any
from uuid import uuid4

from fastapi import FastAPI, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from mcp.server.streamable_http_manager import StreamableHTTPSessionManager
from pydantic import BaseModel, ConfigDict, Field
from starlette.exceptions import HTTPException as StarletteHTTPException
from starlette.routing import Mount, Route
from starlette.types import Receive, Scope, Send

from . import __version__
from .audit import JsonlAuditSink
from .config import Settings
from .logging_config import bind_request_id, bind_transport, configure_logging
from .mcp_server import build_mcp_server
from .registry import ToolRegistry
from .service import GatewayService, InvocationOutcome, validation_details
from .telemetry import configure_telemetry, shutdown_telemetry
from .tools import build_default_registry

REQUEST_ID_HEADER = "x-request-id"
_REQUEST_ID_MAX = 128


class RequestContextMiddleware:
    """Pure ASGI middleware: bind a request id and transport for each HTTP request.

    The caller's ``X-Request-ID`` is reused when it is a short printable token. Otherwise a UUID4
    is generated. The id is echoed on the response. A pure ASGI middleware is used because
    BaseHTTPMiddleware buffers streamed responses, which would break the streamable MCP endpoint.
    """

    def __init__(self, app: Any) -> None:
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return
        incoming = dict(scope.get("headers", [])).get(REQUEST_ID_HEADER.encode("latin-1"))
        request_id = _accept_request_id(incoming) or str(uuid4())
        bind_request_id(request_id)
        bind_transport("mcp-http" if scope.get("path", "").startswith("/mcp") else "rest")

        async def send_with_id(message: Any) -> None:
            if message["type"] == "http.response.start":
                headers = list(message.get("headers", []))
                headers.append((REQUEST_ID_HEADER.encode("latin-1"), request_id.encode("latin-1")))
                message = {**message, "headers": headers}
            await send(message)

        await self.app(scope, receive, send_with_id)


def _accept_request_id(raw: bytes | None) -> str | None:
    """Use the caller's id only when it is a short printable token, so it cannot inject log text."""
    if not raw or len(raw) > _REQUEST_ID_MAX:
        return None
    try:
        value = raw.decode("ascii")
    except UnicodeDecodeError:
        return None
    if not all(c.isalnum() or c in "-_." for c in value):
        return None
    return value


class InvokeRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    tool_name: str = Field(min_length=1, max_length=100, description="Registered tool name")
    input: dict[str, Any] = Field(description="Tool-specific JSON object")


def _error(
    *,
    code: str,
    message: str,
    status_code: int,
    invocation_id: str | None = None,
    details: list[dict[str, Any]] | None = None,
    headers: dict[str, str] | None = None,
) -> JSONResponse:
    body: dict[str, Any] = {
        "ok": False,
        "error": {"code": code, "message": message},
    }
    if details:
        body["error"]["details"] = details
    if invocation_id:
        body["invocation_id"] = invocation_id
    return JSONResponse(status_code=status_code, content=body, headers=headers)


def _outcome_response(outcome: InvocationOutcome) -> JSONResponse | dict[str, Any]:
    if outcome.ok:
        return {
            "ok": True,
            "invocation_id": outcome.invocation_id,
            "tool_name": outcome.tool_name,
            "data": outcome.data,
            "meta": {"duration_ms": outcome.duration_ms},
        }
    return _error(
        code=outcome.code or "",
        message=outcome.message or "",
        status_code=outcome.status,
        invocation_id=outcome.invocation_id,
        details=outcome.details or None,
    )


def create_app(
    settings: Settings | None = None,
    registry: ToolRegistry | None = None,
    audit_sink: JsonlAuditSink | None = None,
) -> FastAPI:
    settings = settings or Settings.from_env()
    configure_logging(settings.log_level)
    configure_telemetry()
    tool_registry = registry or build_default_registry(settings=settings)
    sink = audit_sink or JsonlAuditSink(settings.audit_log_path)
    service = GatewayService(tool_registry, sink)

    # Stateless streamable HTTP: each MCP request is self-contained, so no session state is kept.
    mcp_manager = StreamableHTTPSessionManager(
        app=build_mcp_server(service, tool_registry), stateless=True, json_response=True
    )

    @contextlib.asynccontextmanager
    async def lifespan(_: FastAPI) -> AsyncIterator[None]:
        try:
            async with mcp_manager.run():
                yield
        finally:
            # Flush buffered spans and metrics before the process exits.
            shutdown_telemetry()

    app = FastAPI(
        title="Shared Engineering Tool Gateway",
        description=(
            "A common discovery and invocation API for engineering tools used by "
            "developer tooling, AI assistants, and background agents. Also serves MCP at /mcp."
        ),
        version=__version__,
        lifespan=lifespan,
    )

    class _McpAsgi:
        async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
            await mcp_manager.handle_request(scope, receive, send)

    # Registered once: the middleware labels each request by path (REST or MCP over HTTP).
    app.add_middleware(RequestContextMiddleware)

    # A Mount alone answers the bare /mcp path with a 307 to /mcp/. Many MCP clients
    # do not follow a redirect on POST, so the bare path is routed directly.
    app.router.routes.append(Route("/mcp", endpoint=_McpAsgi()))
    app.router.routes.append(Mount("/mcp", app=_McpAsgi()))
    app.state.tool_registry = tool_registry
    app.state.audit_sink = sink
    app.state.settings = settings
    app.state.service = service

    @app.exception_handler(RequestValidationError)
    async def request_validation_handler(
        request: Request, exc: RequestValidationError
    ) -> JSONResponse:
        return _error(
            code="INVALID_REQUEST",
            message="The request body or parameters are invalid.",
            status_code=422,
            details=validation_details(exc.errors()),
        )

    @app.exception_handler(StarletteHTTPException)
    async def http_exception_handler(request: Request, exc: StarletteHTTPException) -> JSONResponse:
        # Router-level 404/405 (unknown path, wrong method) use the same envelope as tool errors.
        if exc.status_code == 405:
            code, message = "METHOD_NOT_ALLOWED", "The HTTP method is not allowed for this path."
        elif exc.status_code == 404:
            code, message = "ROUTE_NOT_FOUND", "No endpoint exists at this path."
        elif exc.status_code == 400 and request.url.path == "/v1/invoke":
            # Undecodable body bytes fail in FastAPI's parser before validation.
            # Same contract as malformed JSON.
            return _error(
                code="INVALID_REQUEST",
                message="The request body or parameters are invalid.",
                status_code=422,
            )
        else:
            code, message = "HTTP_ERROR", "The request could not be processed."
        return _error(
            code=code,
            message=message,
            status_code=exc.status_code,
            headers=getattr(exc, "headers", None),
        )

    @app.get("/health", tags=["service"])
    async def health() -> dict[str, str]:
        return {
            "status": "ok",
            "service": "shared-engineering-tool-gateway",
            "version": __version__,
        }

    @app.get("/v1/tools", tags=["discovery"])
    async def list_tools() -> dict[str, Any]:
        tools = [tool.metadata() for tool in tool_registry.list_tools()]
        return {"tools": tools, "count": len(tools)}

    @app.get("/v1/tools/{tool_name}", tags=["discovery"])
    async def get_tool(tool_name: str) -> Any:
        tool = tool_registry.get(tool_name)
        if tool is None:
            return _error(
                code="TOOL_NOT_FOUND",
                message=f"Tool '{tool_name}' is not registered.",
                status_code=404,
            )
        return tool.metadata()

    @app.post("/v1/invoke", tags=["invocation"])
    async def invoke(request: InvokeRequest) -> Any:
        outcome = await service.invoke(request.tool_name, request.input)
        return _outcome_response(outcome)

    return app
