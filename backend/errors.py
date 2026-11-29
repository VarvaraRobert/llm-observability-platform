"""Shared API error type and handlers rendering the error envelope.

Every handled error renders ``{"error": {"code", "message", ...}}`` (see
:func:`backend.schemas.error_envelope`) instead of FastAPI's default
``{"detail": ...}``. ``create_app`` calls :func:`register_error_handlers`.
"""

from __future__ import annotations

from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse

from backend.schemas import IngestValidationError, error_envelope

# Sent on every 401 so clients know which credential scheme is expected.
WWW_AUTHENTICATE_VALUE = "ApiKey"


class ApiError(Exception):
    """An HTTP error carrying the status code and error envelope fields."""

    def __init__(
        self,
        status_code: int,
        code: str,
        message: str,
        span_index: int | None = None,
        field: str | None = None,
    ) -> None:
        super().__init__(message)
        self.status_code = status_code
        self.code = code
        self.message = message
        self.span_index = span_index
        self.field = field


def _envelope_response(
    status_code: int,
    code: str,
    message: str,
    span_index: int | None,
    field: str | None,
) -> JSONResponse:
    headers = {"WWW-Authenticate": WWW_AUTHENTICATE_VALUE} if status_code == 401 else None
    return JSONResponse(
        status_code=status_code,
        content=error_envelope(code, message, span_index, field),
        headers=headers,
    )


async def _handle_api_error(request: Request, exc: ApiError) -> JSONResponse:
    return _envelope_response(
        exc.status_code, exc.code, exc.message, exc.span_index, exc.field
    )


async def _handle_ingest_validation_error(
    request: Request, exc: IngestValidationError
) -> JSONResponse:
    return _envelope_response(
        exc.status_code, exc.code, exc.message, exc.span_index, exc.field
    )


def register_error_handlers(app: FastAPI) -> None:
    app.add_exception_handler(ApiError, _handle_api_error)
    app.add_exception_handler(IngestValidationError, _handle_ingest_validation_error)
