from __future__ import annotations

import re
from urllib.parse import urlparse

_INDEX_RE = re.compile(r"^[a-z0-9][a-z0-9._+\-]*$")
_PATTERN_RE = re.compile(r"^[a-z0-9*][a-z0-9._+\-*]*$")


def validate_http_url(url: str) -> str:
    """Проверяет адрес HTTP(S) без логина и пароля внутри URL."""
    text = url.strip()
    if not text:
        raise ValueError("Укажите адрес сервера.")
    parsed = urlparse(text)
    if parsed.scheme not in {"http", "https"} or not parsed.netloc:
        raise ValueError("Адрес должен начинаться с http:// или https:// и содержать имя сервера.")
    if parsed.username or parsed.password:
        raise ValueError(
            "Не указывайте логин и пароль в адресе. Введите их в поля авторизации."
        )
    return text.rstrip("/")


def validate_index_name(name: str) -> str:
    text = name.strip()
    if not text:
        raise ValueError("Укажите имя индекса.")
    if text != text.lower():
        raise ValueError("Имя индекса Elasticsearch должно быть в нижнем регистре.")
    if len(text) > 255:
        raise ValueError("Имя индекса длиннее 255 символов.")
    if text.startswith(("-", "_", "+", ".")):
        raise ValueError("Имя индекса не должно начинаться с -, _, + или точки.")
    if ".." in text or not _INDEX_RE.fullmatch(text):
        raise ValueError(
            "Имя индекса может содержать только строчные латинские буквы, цифры и символы . _ + -."
        )
    return text


def validate_data_view_pattern(pattern: str) -> str:
    text = pattern.strip()
    if not text:
        raise ValueError("Укажите шаблон Data View.")
    if text != text.lower():
        raise ValueError("Шаблон Data View должен быть в нижнем регистре.")
    if len(text) > 255 or not _PATTERN_RE.fullmatch(text):
        raise ValueError(
            "Шаблон Data View может содержать строчные буквы, цифры, точку, _, +, - и *."
        )
    return text


def resolve_data_view_pattern(index: str, pattern: str) -> str:
    custom = pattern.strip()
    if custom:
        return validate_data_view_pattern(custom)
    validated = validate_index_name(index)
    return validate_data_view_pattern(f"{validated}*")
