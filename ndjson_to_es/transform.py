from __future__ import annotations

import math
import re
from datetime import datetime

_FETCHED_RE = re.compile(
    r"^(?P<date>\d{4}-\d{2}-\d{2})T(?P<time>\d{2}:\d{2}:\d{2})"
    r"(?:\.(?P<frac>\d{1,9}))?(?P<tz>Z|[+-]\d{2}:\d{2})?$",
    re.IGNORECASE,
)
_INTEGER_RE = re.compile(r"[+-]?\d+")
_NUMERIC_FIELDS = ("zoom", "x", "y")


def prepare_document(record: dict) -> dict:
    """Сохраняет исходные поля и добавляет @timestamp для Kibana.

    fetchedTime в данных может содержать больше трёх знаков после точки.
    Обычное поле date в Elasticsearch принимает миллисекунды, поэтому
    @timestamp обрезается до миллисекунд. Полная исходная строка остаётся
    в fetchedTime. Отсутствующие поля не добавляются.
    """
    if not isinstance(record, dict):
        raise ValueError("Ожидался JSON-объект.")

    result: dict = {}
    for key, value in record.items():
        if key == "@timestamp":
            continue
        if key in _NUMERIC_FIELDS:
            if value is None:
                result[key] = None
            else:
                result[key] = coerce_number(value, key)
            continue
        if key == "data":
            if value is not None and not isinstance(value, dict):
                raise ValueError("Поле data должно быть JSON-объектом.")
            result[key] = value
            continue
        result[key] = value

    if "fetchedTime" in record:
        result["@timestamp"] = timestamp_from_fetched(record["fetchedTime"])
    elif "@timestamp" in record:
        result["@timestamp"] = record["@timestamp"]
    return result


def timestamp_from_fetched(value: object) -> str:
    if not isinstance(value, str):
        raise ValueError("Поле fetchedTime должно быть строкой с датой и временем.")
    text = value.strip()
    match = _FETCHED_RE.fullmatch(text)
    if match is None:
        shown = text if len(text) <= 80 else text[:80] + "…"
        raise ValueError(f"Не удалось разобрать fetchedTime ({shown}).")
    fraction = match.group("frac") or "0"
    fraction6 = (fraction + "000000")[:6]
    tz = match.group("tz") or ""
    zulu = tz.upper() == "Z"
    tz_for_check = "+00:00" if zulu else tz
    try:
        datetime.fromisoformat(
            f"{match.group('date')}T{match.group('time')}.{fraction6}{tz_for_check}"
        )
    except ValueError as exc:
        shown = text if len(text) <= 80 else text[:80] + "…"
        raise ValueError(f"Не удалось разобрать fetchedTime ({shown}).") from exc
    milliseconds = int((fraction + "000")[:3])
    stamp = f"{match.group('date')}T{match.group('time')}.{milliseconds:03d}"
    if zulu:
        return stamp + "Z"
    if tz:
        return stamp + tz
    return stamp


def coerce_number(value: object, field: str) -> int | float:
    if isinstance(value, bool) or value is None:
        raise ValueError(f"Поле {field} должно быть числом.")
    if isinstance(value, int):
        return value
    if isinstance(value, float):
        return _finite_number(value, field)
    if isinstance(value, str):
        text = value.strip()
        if _INTEGER_RE.fullmatch(text):
            return int(text)
        try:
            number = float(text)
        except ValueError as exc:
            raise ValueError(f"Поле {field} должно быть числом.") from exc
        return _finite_number(number, field)
    raise ValueError(f"Поле {field} должно быть числом.")


def _finite_number(number: float, field: str) -> int | float:
    if not math.isfinite(number):
        raise ValueError(f"Поле {field} должно быть конечным числом.")
    if number.is_integer() and abs(number) < 2**53:
        return int(number)
    return number


def new_index_body() -> dict:
    """Сопоставление полей нового индекса.

    fetchedTime хранится как keyword: в исходных файлах бывает больше
    трёх знаков дробной части, и поле date может отклонить такую строку.
    Для времени в Kibana используется @timestamp. Числа под data.* всегда
    сопоставляются как double, чтобы целые и дробные значения одного поля
    не конфликтовали при динамическом определении mapping.
    """
    return {
        "mappings": {
            "dynamic_templates": [
                {
                    "data_long_values_as_double": {
                        "path_match": "data.*",
                        "match_mapping_type": "long",
                        "mapping": {"type": "double"},
                    }
                },
                {
                    "data_double_values_as_double": {
                        "path_match": "data.*",
                        "match_mapping_type": "double",
                        "mapping": {"type": "double"},
                    }
                },
            ],
            "properties": {
                "@timestamp": {"type": "date"},
                "fetchedTime": {"type": "keyword"},
                "zoom": {"type": "double"},
                "x": {"type": "double"},
                "y": {"type": "double"},
                "data": {"type": "object", "dynamic": True},
            }
        }
    }
