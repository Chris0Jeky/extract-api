"""Error taxonomy: every non-200 carries exactly one ErrorCode.

This module is import-safe: it imports no provider SDK and no heavy logic, so the
schema layer can map onto it freely.
"""

from __future__ import annotations

import logging
import traceback
from enum import StrEnum

from fastapi import FastAPI, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from starlette.exceptions import HTTPException as StarletteHTTPException

from api.observability import REQUEST_ID_HEADER, SCOPE_KEY, note
from schemas.registry import UnknownSchema

logger = logging.getLogger("extract.api")


class ErrorCode(StrEnum):
    validation_failed = "validation_failed"
    low_confidence = "low_confidence"
    unsupported_doc_type = "unsupported_doc_type"
    provider_error = "provider_error"
    provider_timeout = "provider_timeout"
    budget_exceeded = "budget_exceeded"
    idempotency_conflict = "idempotency_conflict"
    # Catch-all for any otherwise-unmapped exception, so every non-200 still carries
    # exactly one code (the only 500 in the taxonomy). Added in T05.
    internal_error = "internal_error"
    # Framework routing errors render through the taxonomy too (issue #28), so no non-200
    # escapes with a code-less body.
    not_found = "not_found"
    method_not_allowed = "method_not_allowed"
    # Caller authentication on /v1/extract. Approved by the owner: decision
    # extract-api-caller-auth, answered (a) on 2026-10-10 (agent-hq PR 356).
    unauthorized = "unauthorized"


# Exactly one HTTP status per taxonomy member.
STATUS_BY_CODE: dict[ErrorCode, int] = {
    ErrorCode.validation_failed: 422,
    ErrorCode.low_confidence: 422,
    ErrorCode.unsupported_doc_type: 422,
    ErrorCode.provider_error: 502,
    ErrorCode.provider_timeout: 504,
    ErrorCode.budget_exceeded: 402,
    ErrorCode.idempotency_conflict: 409,
    ErrorCode.internal_error: 500,
    ErrorCode.not_found: 404,
    ErrorCode.method_not_allowed: 405,
    ErrorCode.unauthorized: 401,
}

# Raised HTTPException statuses we render with their own taxonomy code, so a client error
# keeps its client status (issue #32). Any status without a code degrades to internal_error.
_CODE_BY_HTTP_STATUS: dict[int, ErrorCode] = {
    401: ErrorCode.unauthorized,
    404: ErrorCode.not_found,
    405: ErrorCode.method_not_allowed,
}


class ExtractError(Exception):
    """Domain error carrying one taxonomy code plus an optional structured body."""

    def __init__(
        self,
        code: ErrorCode,
        *,
        detail: str = "",
        extra: dict[str, object] | None = None,
    ) -> None:
        super().__init__(detail or code.value)
        self.code = code
        self.detail = detail
        self.extra = extra or {}

    def to_body(self) -> dict[str, object]:
        # `extra` is supplementary context only. The taxonomy code (and detail) are
        # authoritative and must always win, so strip any reserved keys from extra
        # before stamping them: every non-200 carries exactly one correct ErrorCode.
        body: dict[str, object] = {
            k: v for k, v in self.extra.items() if k not in {"error", "detail"}
        }
        body["error"] = self.code.value
        if self.detail:
            body["detail"] = self.detail
        return body


def error_response(
    code: ErrorCode, body: dict[str, object], *, headers: dict[str, str] | None = None
) -> JSONResponse:
    note(result=code.value)  # the access line's `result` for every non-200
    return JSONResponse(status_code=STATUS_BY_CODE[code], content=body, headers=headers)


def _refused_by_json(exc: BaseException | None) -> bool:
    """Whether json.loads refused the bytes, as opposed to the body read itself failing."""
    return isinstance(exc, (ValueError, RecursionError)) and any(
        frame.f_globals.get("__name__") in ("json", "json.decoder")
        for frame, _ in traceback.walk_tb(exc.__traceback__)
    )


def install_error_handlers(app: FastAPI) -> None:
    """Register taxonomy-aware handlers so every error body has one ErrorCode."""

    @app.exception_handler(ExtractError)
    async def _handle_extract_error(_: Request, exc: ExtractError) -> JSONResponse:
        return error_response(exc.code, exc.to_body())

    @app.exception_handler(UnknownSchema)
    async def _handle_unknown_schema(_: Request, exc: UnknownSchema) -> JSONResponse:
        return error_response(
            ErrorCode.unsupported_doc_type,
            {"error": ErrorCode.unsupported_doc_type.value, "detail": str(exc)},
        )

    @app.exception_handler(RequestValidationError)
    async def _handle_request_validation(_: Request, exc: RequestValidationError) -> JSONResponse:
        # Render request-shape errors through the taxonomy instead of FastAPI's default
        # 422 body (closes #5). Only a genuinely out-of-Literal doc_type VALUE is
        # unsupported_doc_type; a missing/empty/otherwise-malformed body (including an
        # omitted doc_type) is validation_failed. Gate on the literal-mismatch kind so a
        # forgotten doc_type is not mislabeled as "unsupported", and anchor on the field
        # position so only an error ON doc_type qualifies. doc_type classification wins
        # over any coexisting field error.
        code = ErrorCode.validation_failed
        for err in exc.errors():
            # Defensive: pydantic always emits loc as a tuple, but guard the subscript so a
            # malformed/None loc cannot raise inside the handler.
            loc = err.get("loc")
            if (
                loc
                and isinstance(loc, (tuple, list))
                and loc[-1] == "doc_type"
                and err.get("type") == "literal_error"
            ):
                code = ErrorCode.unsupported_doc_type
                break
        detail = (
            "unsupported doc_type"
            if code is ErrorCode.unsupported_doc_type
            else "request validation failed"
        )
        return error_response(code, {"error": code.value, "detail": detail})

    @app.exception_handler(StarletteHTTPException)
    async def _handle_http_exception(_: Request, exc: StarletteHTTPException) -> JSONResponse:
        # Framework routing errors (404 unknown route, 405 wrong method) carry a taxonomy
        # code too (issue #28), so every non-200 has exactly one code. A raised 401 keeps
        # its status as `unauthorized` (issue #32) instead of degrading to a 500.
        if exc.status_code == 400 and _refused_by_json(exc.__cause__):
            # FastAPI wraps whatever reading the body raised, bar a JSON syntax error, in a
            # 400. These causes are json.loads refusing the caller's bytes: undecodable text,
            # an integer past the digit limit, nesting past the recursion limit. So this is a
            # malformed request and renders like one. Any other cause (a disconnect, a fault
            # here) is not the caller's bytes and takes the logged fallback below. Log the
            # cause's class name only: a decode error's text quotes the body.
            logger.warning("unreadable request body: %s", type(exc.__cause__).__name__)
            return error_response(
                ErrorCode.validation_failed,
                {
                    "error": ErrorCode.validation_failed.value,
                    "detail": "request validation failed",
                },
            )
        code = _CODE_BY_HTTP_STATUS.get(exc.status_code)
        if code is None:
            # Reached today only by a body read that failed for another reason (above); a wrong
            # Content-Type is a 422 RequestValidationError, not a 415. If a future path
            # raises a status with no taxonomy code (403, for one), log it and degrade to a
            # sanitized internal_error rather than leaking exc.detail or inventing a code.
            # A new code needs owner approval; add it here when one is approved (issue #32).
            logger.exception("unmapped HTTPException status %s", exc.status_code)
            return error_response(
                ErrorCode.internal_error,
                {"error": ErrorCode.internal_error.value, "detail": "internal error"},
            )
        # Forward the original headers so a 405's RFC-required Allow header survives. Pass
        # exc.detail through (not str()) so a structured detail keeps its JSON shape; the
        # reachable 404/405 details are plain strings. A 401's WWW-Authenticate survives too.
        return error_response(
            code,
            {"error": code.value, "detail": exc.detail},
            headers=getattr(exc, "headers", None),
        )

    @app.exception_handler(Exception)
    async def _handle_unexpected(request: Request, exc: Exception) -> JSONResponse:
        # Any otherwise-unmapped exception still carries exactly one ErrorCode. The full
        # error is logged server-side; the client gets a generic detail (no internal leak).
        logger.exception("unhandled exception during request: %s", type(exc).__name__)
        # This handler runs in ServerErrorMiddleware, outside the request-id middleware, so
        # echo the id from the scope here.
        rid = request.scope.get(SCOPE_KEY)
        return error_response(
            ErrorCode.internal_error,
            {"error": ErrorCode.internal_error.value, "detail": "internal error"},
            headers={REQUEST_ID_HEADER: rid} if rid else None,
        )
