"""Shared diagnostics for HTTP failures without logging payloads or SQL parameters."""
import traceback
from pathlib import Path
from uuid import uuid4

from fastapi import FastAPI, Request
from fastapi.exception_handlers import http_exception_handler
from fastapi.utils import is_body_allowed_for_status_code
from fastapi.exceptions import RequestValidationError, ResponseValidationError
from pydantic import ValidationError
from starlette.exceptions import HTTPException
from starlette.responses import JSONResponse

from app.core.error_rules import Rule, RuleError
from app.core.logger import logger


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
        if isinstance(error, RuleError):
            info += f" {error.rule.name} {error.diagnostic!r}"
        if isinstance(error, (RequestValidationError, ResponseValidationError, ValidationError)):
            info += f" model={getattr(error, 'title', '')}"
            for issue in error.errors()[:10]:
                if not isinstance(issue, dict):
                    continue
                info += f" field={issue.get('loc')!r} rule={issue.get('type')}"
        for key in ("sqlstate", "constraint_name", "table_name", "column_name", "errno", "upstream_status"):
            value = getattr(error, key, None)
            if value is not None:
                info += f" {key}={value!r}"
        chain.append(f"{info} [{' > '.join(frames)}]")
        error = error.__cause__ or error.__context__
    return " caused_by=".join(chain)


def _validation_details(exc: RequestValidationError) -> list[dict]:
    # Do not echo raw input, credentials or Pydantic exception objects.
    messages = {
        "missing": "Campo obligatorio.",
        "int_parsing": "Ingresa un número entero.",
        "float_parsing": "Ingresa un número válido.",
        "date_parsing": "Ingresa una fecha válida.",
        "greater_than": "Debe ser mayor que {gt}.",
        "greater_than_equal": "Debe ser mayor o igual a {ge}.",
        "less_than": "Debe ser menor que {lt}.",
        "less_than_equal": "Debe ser menor o igual a {le}.",
        "string_too_long": "Usa hasta {max_length} caracteres.",
        "string_too_short": "Usa al menos {min_length} caracteres.",
    }
    details = []
    for issue in exc.errors():
        kind = issue.get("type", "invalid")
        msg = messages.get(kind, "Valor no válido.")
        for key in ("gt", "ge", "lt", "le", "max_length", "min_length"):
            limit = (issue.get("ctx") or {}).get(key)
            if isinstance(limit, (int, float)):
                msg = msg.replace("{" + key + "}", str(limit))
        details.append({"type": kind, "loc": issue.get("loc", ()), "msg": msg})
    return details


def install_error_handlers(app: FastAPI) -> None:
    async def handle_error(request: Request, exc: Exception):
        headers = {}
        if isinstance(exc, HTTPException):
            status = exc.status_code
            headers = dict(exc.headers or {})
            rule = {
                401: Rule.AUTH_INVALID, 404: Rule.ROUTE_NOT_FOUND, 405: Rule.METHOD_NOT_ALLOWED,
            }.get(status, Rule.INTERNAL_ERROR if status >= 500 else Rule.REQUEST_REJECTED)
            if isinstance(exc, RuleError):
                rule = exc.rule
            # Legacy bank ValueErrors may contain internal validation details.
            detail = exc.detail
            if rule is Rule.BANK_INVALID or (status >= 500 and not isinstance(exc, RuleError)):
                detail = rule.value
        elif isinstance(exc, RequestValidationError):
            status, rule, detail = 422, Rule.REQUEST_INVALID, _validation_details(exc)
        else:
            status, rule, detail = 500, Rule.INTERNAL_ERROR, Rule.INTERNAL_ERROR.value

        error_id = uuid4().hex
        headers["X-Error-ID"] = error_id
        route = getattr(request.scope.get("route"), "path", "<unmatched>")
        log = logger.error if status >= 500 else logger.warning
        log(
            "error_id=%s method=%s route=%s status=%d code=%s %s",
            error_id, request.method, route, status, rule.name, _diagnostics(exc),
        )
        if isinstance(exc, HTTPException) and not is_body_allowed_for_status_code(status):
            response = await http_exception_handler(request, exc)
            response.headers["X-Error-ID"] = error_id
            return response

        message = rule.value
        if rule in (Rule.SALE_STOCK, Rule.SALE_BELOW_COST):
            message = detail
        elif isinstance(exc, RuleError) and "item" in exc.diagnostic:
            message = f"Producto #{exc.diagnostic['item']}. {message}"
        elif isinstance(exc, RuleError) and "max_mb" in exc.diagnostic:
            message = f"El archivo supera el límite de {exc.diagnostic['max_mb']} MB."
        return JSONResponse(
            {"detail": detail, "code": rule.name, "message": message, "error_id": error_id},
            status_code=status, headers=headers,
        )

    app.add_exception_handler(HTTPException, handle_error)
    app.add_exception_handler(RequestValidationError, handle_error)
    app.add_exception_handler(Exception, handle_error)
