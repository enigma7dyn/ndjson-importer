from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path


@dataclass(frozen=True)
class ReadItem:
    """Одна физическая строка NDJSON."""

    line_no: int
    byte_pos: int
    empty: bool = False
    source_text: str | None = None
    record: dict | None = None
    error: str | None = None


def iter_ndjson(path: Path, max_line_bytes: int = 32 * 1024 * 1024):
    """Читает файл построчно, не загружая его целиком в память."""
    with path.open("rb") as handle:
        for line_no, raw in enumerate(handle, start=1):
            byte_pos = handle.tell()
            if len(raw) > max_line_bytes:
                yield ReadItem(
                    line_no=line_no,
                    byte_pos=byte_pos,
                    error=f"Строка {line_no} длиннее {max_line_bytes} байт и пропущена.",
                )
                continue
            try:
                decoded = raw.decode("utf-8-sig" if line_no == 1 else "utf-8")
            except UnicodeDecodeError:
                yield ReadItem(
                    line_no=line_no,
                    byte_pos=byte_pos,
                    error=f"Строка {line_no} не в кодировке UTF-8.",
                )
                continue
            text = decoded.strip()
            if not text:
                yield ReadItem(line_no=line_no, byte_pos=byte_pos, empty=True)
                continue
            yield _parse_line(line_no, byte_pos, text)


def _parse_line(line_no: int, byte_pos: int, text: str) -> ReadItem:
    import json

    try:
        value = json.loads(text)
    except json.JSONDecodeError as exc:
        return ReadItem(
            line_no=line_no,
            byte_pos=byte_pos,
            error=(
                f"Строка {line_no}: некорректный JSON ({exc.msg}, столбец {exc.colno})."
            ),
        )
    if not isinstance(value, dict):
        return ReadItem(
            line_no=line_no,
            byte_pos=byte_pos,
            error=(
                f"Строка {line_no}: ожидался JSON-объект, получен {_type_name(value)}."
            ),
        )
    return ReadItem(line_no=line_no, byte_pos=byte_pos, source_text=text, record=value)


def _type_name(value: object) -> str:
    if isinstance(value, list):
        return "массив"
    if isinstance(value, str):
        return "строка"
    if isinstance(value, bool):
        return "логическое значение"
    if isinstance(value, (int, float)):
        return "число"
    if value is None:
        return "null"
    return type(value).__name__
