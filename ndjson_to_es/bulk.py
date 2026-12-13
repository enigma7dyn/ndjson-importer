from __future__ import annotations

import hashlib
import json
import math
import re
from collections.abc import Mapping
from dataclasses import dataclass

BULK_CONTENT_TYPE = "application/x-ndjson"
RETRYABLE_STATUSES = frozenset({408, 429, 500, 502, 503, 504})
_SECRET_RE = re.compile(
    r"(?i)(authorization\s*[:=]\s*\S+|apikey\s+\S+|basic\s+[A-Za-z0-9+/=]+|bearer\s+\S+)"
)


@dataclass(frozen=True)
class BulkItem:
    ok: bool
    status: int
    message: str
    retryable: bool


@dataclass(frozen=True)
class BulkResponse:
    status: int
    items: tuple[BulkItem, ...] | None
    message: str
    retry_after: float | None
    retryable: bool


def document_id(source_text: str) -> str:
    """Стабильный _id по исходной строке, чтобы повтор и ретрай не плодили копии."""
    return hashlib.sha256(source_text.encode("utf-8")).hexdigest()


def encode_bulk_item(index: str, doc_id: str, document: Mapping) -> bytes:
    action = json.dumps(
        {"index": {"_index": index, "_id": doc_id}},
        ensure_ascii=False,
        separators=(",", ":"),
    )
    body = json.dumps(
        document,
        ensure_ascii=False,
        separators=(",", ":"),
        allow_nan=False,
    )
    return f"{action}\n{body}\n".encode("utf-8")


def encode_bulk_body(items: list[bytes]) -> bytes:
    return b"".join(items)


def redact_text(text: str, limit: int = 1000) -> str:
    cleaned = _SECRET_RE.sub("[скрыто]", text).replace("\r", " ").replace("\n", " ")
    if len(cleaned) > limit:
        return cleaned[:limit] + "…"
    return cleaned


def parse_retry_after(value: str | None) -> float | None:
    if value is None:
        return None
    try:
        seconds = float(str(value).strip())
    except ValueError:
        return None
    if seconds < 0 or not math.isfinite(seconds):
        return None
    return seconds


def retry_delay(attempt: int, retry_after: float | None) -> float:
    if retry_after is not None:
        return min(max(retry_after, 0.0), 120.0)
    return min(0.5 * (2**attempt), 30.0)


def parse_bulk_http(status: int, body: bytes, headers: Mapping[str, str]) -> BulkResponse:
    lowered = {str(key).lower(): value for key, value in headers.items()}
    retry_after = parse_retry_after(lowered.get("retry-after"))
    payload = _decode_json(body)
    if isinstance(payload, dict) and isinstance(payload.get("items"), list):
        items = tuple(_parse_item(raw) for raw in payload["items"])
        return BulkResponse(
            status=status,
            items=items,
            message="",
            retry_after=retry_after,
            retryable=False,
        )
    return BulkResponse(
        status=status,
        items=None,
        message=_top_error(payload, status, body),
        retry_after=retry_after,
        retryable=status in RETRYABLE_STATUSES,
    )


def _decode_json(body: bytes) -> object | None:
    if not body or not body.strip():
        return None
    try:
        return json.loads(body.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError):
        return None


def _parse_item(raw: object) -> BulkItem:
    if not isinstance(raw, dict) or not raw:
        return BulkItem(False, 0, "Пустой элемент ответа Bulk API.", False)
    info = next(iter(raw.values()))
    if not isinstance(info, dict):
        return BulkItem(False, 0, "Непонятный элемент ответа Bulk API.", False)
    status = info.get("status")
    if not isinstance(status, int):
        return BulkItem(False, 0, "В ответе Bulk API нет статуса документа.", False)
    ok = 200 <= status < 300
    message = "" if ok else redact_text(_item_message(info))
    return BulkItem(ok, status, message, (not ok) and status in RETRYABLE_STATUSES)


def _item_message(info: dict) -> str:
    error = info.get("error")
    if isinstance(error, str) and error.strip():
        return error.strip()
    if isinstance(error, dict):
        parts: list[str] = []
        if error.get("type"):
            parts.append(str(error["type"]))
        if error.get("reason"):
            parts.append(str(error["reason"]))
        caused = error.get("caused_by")
        if isinstance(caused, dict) and caused.get("reason"):
            parts.append(str(caused["reason"]))
        if parts:
            return ": ".join(parts)
    status = info.get("status")
    return f"HTTP {status}"


def _top_error(payload: object, status: int, body: bytes) -> str:
    if isinstance(payload, dict):
        message = _error_object_message(payload.get("error"))
        if message:
            return redact_text(message)
    if not body or not body.strip():
        return f"HTTP {status}"
    snippet = body.decode("utf-8", errors="replace").strip()
    return redact_text(f"HTTP {status}: {snippet}")


def _error_object_message(error: object) -> str:
    if isinstance(error, str):
        return error.strip()
    if not isinstance(error, dict):
        return ""
    parts: list[str] = []
    if error.get("type"):
        parts.append(str(error["type"]))
    if error.get("reason"):
        parts.append(str(error["reason"]))
    caused = error.get("caused_by")
    if isinstance(caused, dict) and caused.get("reason"):
        parts.append(str(caused["reason"]))
    return ": ".join(parts)
