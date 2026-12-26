"""Request and response models for POST /v1/extract.

These are the API boundary (not the strict extraction schemas). They forbid
unknown request keys but otherwise use FastAPI's normal body parsing.
"""

from __future__ import annotations

from typing import Annotated, Any, Literal

from pydantic import AfterValidator, BaseModel, ConfigDict


def _encodable(value: str) -> str:
    """Refuse a lone UTF-16 surrogate, which JSON can spell (`"\\ud800"`) but UTF-8 cannot.

    Such text cannot be hashed for the idempotency key or sent to a provider, so it would
    surface later as an unhandled encode error (a 500) instead of a malformed request.
    """
    try:
        value.encode("utf-8")
    except UnicodeEncodeError as exc:
        raise ValueError("must be valid Unicode text") from exc
    return value


_Text = Annotated[str, AfterValidator(_encodable)]


class ExtractRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    doc_type: Literal["invoice", "uk_job_posting"]
    schema_version: _Text = "v1"
    content: _Text
    # "text": content is the document text. "pdf_base64": content is a base64-encoded PDF
    # whose embedded text is extracted server-side (PyMuPDF, no OCR). Defaults to text, so
    # existing callers are unaffected.
    content_format: Literal["text", "pdf_base64"] = "text"
    provider: Literal["openai", "anthropic", "default"] = "default"


class ExtractMeta(BaseModel):
    provider: str
    model: str
    schema_version: str
    attempts: int
    replayed: bool = False
    # field_confidence is a presence-only HEURISTIC (1.0 for a present value, 0.0 for an
    # explicit null), not a calibrated probability. See _field_confidence in api/main.py.
    field_confidence: dict[str, float]
    cost_usd: float
    latency_ms: float


class ExtractResponse(BaseModel):
    data: dict[str, Any]
    meta: ExtractMeta
