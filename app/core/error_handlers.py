"""Shared diagnostics for HTTP failures without logging payloads or SQL parameters."""
import traceback
from pathlib import Path
from uuid import uuid4

from fastapi import FastAPI, Request, HTTPException as FastAPIHTTPException
from fastapi.exception_handlers import http_exception_handler, request_validation_exception_handler
from fastapi.exceptions import RequestValidationError, ResponseValidationError
from pydantic import ValidationError
from starlette.exceptions import HTTPException
from starlette.responses import JSONResponse

from app.core.logger import logger


class DiagnosticHTTPException(FastAPIHTTPException):
    """Keep internal fields separate from the public response detail."""

    def __init__(self, status_code: int, detail: str, **diagnostic):
        super().__init__(status_code=status_code, detail=detail)
        self.diagnostic = diagnostic


def _diagnostics(exc: Exception) -> str:
    chain = []
    seen = set()
    error = exc
    while error is not None and id(error) not in seen:
        seen.add(id(error))
        frames = [
            f"{Path(frame.f_code.co_filename).name}:{line}:{frame.f_code.co_name}"
            for frame, line in traceback.walk_tb(error.__traceback__)
            if frame.f_globals.get("__name__", "").startswith("app.")
        ]
        info = type(error).__name__
        if isinstance(error, DiagnosticHTTPException):
            info += f" {error.diagnostic!r}"
        if isinstance(error, (RequestValidationError, ResponseValidationError, ValidationError)):
            info += f" model={getattr(error, 'title', '')}"
            for issue in error.errors()[:10]:
                if not isinstance(issue, dict):
                    continue
                info += f" field={issue.get('loc')!r} rule={issue.get('type')}"
        for key in ("sqlstate", "constraint_name", "table_name", "column_name", "errno"):
            value = getattr(error, key, None)
            if value is not None:
                info += f" {key}={value!r}"
        chain.append(f"{info} [{' > '.join(frames)}]")
        error = error.__cause__ or error.__context__
    return " caused_by=".join(chain)


def install_error_handlers(app: FastAPI) -> None:
    async def handle_error(request: Request, exc: Exception):
        if isinstance(exc, HTTPException):
            response = await http_exception_handler(request, exc)
        elif isinstance(exc, RequestValidationError):
            response = await request_validation_exception_handler(request, exc)
        else:
            response = JSONResponse({"detail": "Internal Server Error"}, status_code=500)

        error_id = uuid4().hex
        response.headers["X-Error-ID"] = error_id
        route = getattr(request.scope.get("route"), "path", "<unmatched>")
        log = logger.error if response.status_code >= 500 else logger.warning
        log(
            "error_id=%s method=%s route=%s status=%d %s",
            error_id, request.method, route, response.status_code, _diagnostics(exc),
        )
        return response

    app.add_exception_handler(HTTPException, handle_error)
    app.add_exception_handler(RequestValidationError, handle_error)
    app.add_exception_handler(Exception, handle_error)
