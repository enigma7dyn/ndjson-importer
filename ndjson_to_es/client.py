from __future__ import annotations

import base64
import json
import socket
import ssl
import urllib.error
import urllib.parse
import urllib.request
from collections.abc import Mapping
from dataclasses import dataclass

import http.client

from ndjson_to_es.bulk import BULK_CONTENT_TYPE, BulkResponse, parse_bulk_http, redact_text
from ndjson_to_es.messages import MANUAL_DATA_VIEW
from ndjson_to_es.transform import new_index_body
from ndjson_to_es.validation import validate_http_url, validate_index_name

USER_AGENT = "ndjson-to-elasticsearch/1.0"


class TransportError(Exception):
    def __init__(self, message: str, retryable: bool = True):
        super().__init__(message)
        self.retryable = retryable


class EsRequestError(Exception):
    def __init__(self, message: str, status: int | None = None):
        super().__init__(message)
        self.status = status


@dataclass(frozen=True)
class HttpResponse:
    status: int
    headers: dict[str, str]
    body: bytes


class Auth:
    """Учётные данные только в памяти процесса. В repr секрет не попадает."""

    def __init__(self, mode: str = "none", username: str = "", password: str = "", api_key: str = ""):
        if mode not in {"none", "basic", "api_key"}:
            raise ValueError("Неизвестный способ авторизации.")
        self.mode = mode
        self.username = _reject_header_breaks(username, "Логин")
        self.password = _reject_header_breaks(password, "Пароль")
        self.api_key = _reject_header_breaks(api_key, "API key")
        if mode == "basic" and not self.username.strip():
            raise ValueError("Укажите логин.")
        if mode == "api_key" and not self.api_key.strip():
            raise ValueError("Укажите API key.")

    def __repr__(self) -> str:
        return f"Auth(mode={self.mode!r})"

    def header_dict(self) -> dict[str, str]:
        if self.mode == "none":
            return {}
        if self.mode == "basic":
            token = base64.b64encode(f"{self.username}:{self.password}".encode("utf-8")).decode("ascii")
            return {"Authorization": f"Basic {token}"}
        return {"Authorization": api_key_authorization(self.api_key)}


def api_key_authorization(value: str) -> str:
    key = value.strip()
    if key.lower().startswith("apikey "):
        key = key[7:].strip()
    if ":" in key:
        key = base64.b64encode(key.encode("utf-8")).decode("ascii")
    if not key or any(character.isspace() for character in key):
        raise ValueError("API key пустой или содержит пробелы. Вставьте encoded-ключ из Elasticsearch.")
    if len(key) > 4096:
        raise ValueError("API key слишком длинный.")
    return f"ApiKey {key}"


def build_ssl_context(verify_tls: bool) -> ssl.SSLContext:
    if verify_tls:
        return ssl.create_default_context()
    return ssl._create_unverified_context()


class UrllibTransport:
    def send(
        self,
        method: str,
        url: str,
        headers: Mapping[str, str],
        body: bytes | None,
        timeout: float,
        verify_tls: bool,
    ) -> HttpResponse:
        request = urllib.request.Request(url, data=body, headers=dict(headers), method=method)
        opener = urllib.request.build_opener(
            _NoRedirect(),
            urllib.request.HTTPHandler(),
            urllib.request.HTTPSHandler(context=build_ssl_context(verify_tls)),
        )
        try:
            with opener.open(request, timeout=timeout) as response:
                payload = response.read()
                status = int(getattr(response, "status", 0) or response.getcode() or 0)
                header_map = {key.lower(): value for key, value in response.headers.items()}
        except urllib.error.HTTPError as exc:
            # Запасной путь, если обработчик перенаправлений всё же превратил ответ в ошибку.
            payload = exc.read()
            status = int(exc.code)
            header_map = {key.lower(): value for key, value in exc.headers.items()}
        return HttpResponse(status, header_map, payload)


class _NoRedirect(urllib.request.HTTPErrorProcessor):
    """Не следует по перенаправлениям и не прячет код ответа Bulk API."""

    def http_response(self, request, response):
        return response

    https_response = http_response


class ElasticsearchClient:
    def __init__(
        self,
        base_url: str,
        auth: Auth,
        *,
        index: str = "",
        verify_tls: bool = True,
        timeout: float = 120,
        transport: object | None = None,
    ):
        self.base_url = validate_http_url(base_url)
        self.auth = auth
        self.index = validate_index_name(index) if index else ""
        self.verify_tls = verify_tls
        self.timeout = timeout
        self.transport = transport or UrllibTransport()

    def check_connection(self) -> str:
        response = self._request("GET", self.base_url + "/", timeout=20)
        self._raise_for_auth(response)
        if response.status != 200:
            raise EsRequestError(
                f"Сервер ответил HTTP {response.status}. { _message_from_response(response) }".strip(),
                response.status,
            )
        try:
            payload = json.loads(response.body.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError) as exc:
            raise EsRequestError("Сервер ответил, но тело ответа не JSON.") from exc
        if not isinstance(payload, dict):
            raise EsRequestError("Сервер ответил, но тело ответа не JSON-объект.")
        version = payload.get("version", {})
        number = version.get("number", "неизвестна") if isinstance(version, dict) else "неизвестна"
        cluster = payload.get("cluster_name", "неизвестен")
        return f"Подключение успешно. Кластер «{cluster}», Elasticsearch {number}."

    def ensure_index(self) -> str:
        if not self.index:
            raise ValueError("Укажите имя индекса.")
        return self.ensure_named_index(self.index, new_index_body())

    def ensure_named_index(self, index: str, body: dict) -> str:
        index = validate_index_name(index)
        target = f"{self.base_url}/{urllib.parse.quote(index, safe='')}"
        existing = self._request("HEAD", target, timeout=20)
        self._raise_for_auth(existing)
        if existing.status == 200:
            return "exists"
        if existing.status not in {404, 400}:
            raise EsRequestError(
                f"Не удалось проверить индекс {index} (HTTP {existing.status}). "
                f"{_message_from_response(existing)}".strip(),
                existing.status,
            )
        created = self._request(
            "PUT",
            target,
            body=json.dumps(body, ensure_ascii=False).encode("utf-8"),
            content_type="application/json",
            timeout=30,
        )
        self._raise_for_auth(created)
        if created.status in {200, 201}:
            return "created"
        message = _message_from_response(created)
        if created.status == 400 and "resource_already_exists_exception" in message:
            return "exists"
        raise EsRequestError(
            f"Не удалось создать индекс {index} (HTTP {created.status}). {message}".strip(),
            created.status,
        )

    def bulk(self, body: bytes) -> BulkResponse:
        if not self.index:
            raise ValueError("Укажите имя индекса.")
        response = self._request(
            "POST",
            f"{self.base_url}/_bulk",
            body=body,
            content_type=BULK_CONTENT_TYPE,
        )
        if response.status in {401, 403}:
            self._raise_for_auth(response)
        return parse_bulk_http(response.status, response.body, response.headers)

    def refresh_index(self) -> None:
        if not self.index:
            raise ValueError("Укажите имя индекса.")
        response = self._request(
            "POST",
            f"{self.base_url}/{urllib.parse.quote(self.index, safe='')}/_refresh",
            timeout=30,
        )
        if response.status in {200, 201}:
            return
        raise EsRequestError(
            "Не удалось сразу обновить индекс. Документы уже отправлены и появятся "
            f"после обычного обновления Elasticsearch (HTTP {response.status}).",
            response.status,
        )

    def refresh_named_index(self, index: str) -> None:
        index = validate_index_name(index)
        response = self._request(
            "POST",
            f"{self.base_url}/{urllib.parse.quote(index, safe='')}/_refresh",
            timeout=30,
        )
        if response.status in {200, 201}:
            return
        raise EsRequestError(
            f"Не удалось обновить индекс {index} (HTTP {response.status}). "
            f"{_message_from_response(response)}".strip(),
            response.status,
        )

    def create_data_view(self, kibana_url: str, pattern: str) -> str:
        base = validate_http_url(kibana_url)
        found = self._find_data_view(base, pattern)
        if found:
            return (
                f"Data View «{pattern}» уже есть (id {found}). "
                "Откройте Discover и выберите его. Временное поле — @timestamp."
            )
        status, message = self._post_data_view(base, pattern, allow_no_index=True)
        if status == 400:
            status, message = self._post_data_view(base, pattern, allow_no_index=False)
        if status in {200, 201}:
            return (
                f"Data View «{pattern}» создан. В Kibana откройте Discover и выберите его. "
                "Временное поле — @timestamp."
            )
        if status == 409:
            return (
                f"Data View «{pattern}» уже существует. "
                "Откройте Discover и выберите его. Временное поле — @timestamp."
            )
        if status == 404:
            status, message = self._post_legacy_pattern(base, pattern)
            if status in {200, 201, 409}:
                return (
                    f"Шаблон индекса «{pattern}» создан через API Kibana 7. "
                    "Откройте Discover и выберите его. Временное поле — @timestamp."
                )
        self._raise_for_status(status, message)
        raise EsRequestError(f"Kibana ответила HTTP {status}. {message} {MANUAL_DATA_VIEW}".strip(), status)

    def _find_data_view(self, base: str, pattern: str) -> str | None:
        query = urllib.parse.urlencode(
            {
                "type": "index-pattern",
                "per_page": "100",
                "search_fields": "title",
                "search": pattern,
            }
        )
        try:
            response = self._request(
                "GET",
                f"{base}/api/saved_objects/_find?{query}",
                extra_headers={"kbn-xsrf": "true"},
                timeout=30,
            )
        except TransportError:
            return None
        if response.status in {401, 403}:
            self._raise_for_auth(response)
        if response.status != 200:
            return None
        try:
            payload = json.loads(response.body.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError):
            return None
        saved = payload.get("saved_objects") if isinstance(payload, dict) else None
        if not isinstance(saved, list):
            return None
        for item in saved:
            if not isinstance(item, dict):
                continue
            attributes = item.get("attributes")
            if isinstance(attributes, dict) and attributes.get("title") == pattern:
                identifier = item.get("id")
                return str(identifier) if identifier else pattern
        return None

    def _post_data_view(self, base: str, pattern: str, *, allow_no_index: bool) -> tuple[int, str]:
        data_view: dict[str, object] = {
            "title": pattern,
            "name": pattern[:-1] if pattern.endswith("*") and len(pattern) > 1 else pattern,
            "timeFieldName": "@timestamp",
        }
        if allow_no_index:
            data_view["allowNoIndex"] = True
        return self._post_json(f"{base}/api/data_views/data_view", {"data_view": data_view})

    def _post_legacy_pattern(self, base: str, pattern: str) -> tuple[int, str]:
        return self._post_json(
            f"{base}/api/saved_objects/index-pattern",
            {"attributes": {"title": pattern, "timeFieldName": "@timestamp"}},
        )

    def _post_json(self, url: str, payload: dict) -> tuple[int, str]:
        response = self._request(
            "POST",
            url,
            body=json.dumps(payload, ensure_ascii=False).encode("utf-8"),
            content_type="application/json",
            extra_headers={"kbn-xsrf": "true"},
            timeout=30,
        )
        return response.status, _message_from_response(response)

    def _request(
        self,
        method: str,
        url: str,
        *,
        body: bytes | None = None,
        content_type: str | None = None,
        extra_headers: Mapping[str, str] | None = None,
        timeout: float | None = None,
    ) -> HttpResponse:
        headers = {"Accept": "application/json", "User-Agent": USER_AGENT}
        headers.update(self.auth.header_dict())
        if content_type:
            headers["Content-Type"] = content_type
        if extra_headers:
            headers.update(extra_headers)
        try:
            response = self.transport.send(
                method,
                url,
                headers,
                body,
                timeout if timeout is not None else self.timeout,
                self.verify_tls,
            )
        except (urllib.error.URLError, TimeoutError, socket.timeout, ssl.SSLError, ConnectionError, http.client.HTTPException) as exc:
            raise _translate_network_error(exc, url) from None
        if not isinstance(response, HttpResponse):
            raise TransportError("Транспорт вернул непонятный ответ.", retryable=False)
        return response

    @staticmethod
    def _raise_for_auth(response: HttpResponse) -> None:
        if response.status == 401:
            raise EsRequestError("Сервер отклонил авторизацию (HTTP 401).", 401)
        if response.status == 403:
            raise EsRequestError("Недостаточно прав для этого запроса (HTTP 403).", 403)

    @staticmethod
    def _raise_for_status(status: int, message: str) -> None:
        if status == 401:
            raise EsRequestError("Сервер отклонил авторизацию (HTTP 401).", 401)
        if status == 403:
            raise EsRequestError("Недостаточно прав для этого запроса (HTTP 403).", 403)
        if status >= 400:
            raise EsRequestError(f"HTTP {status}. {message} {MANUAL_DATA_VIEW}".strip(), status)


def _message_from_response(response: HttpResponse) -> str:
    parsed = parse_bulk_http(response.status, response.body, response.headers)
    if parsed.message:
        return parsed.message
    if not response.body.strip():
        return ""
    return redact_text(response.body.decode("utf-8", errors="replace"))


def _translate_network_error(exc: Exception, url: str) -> TransportError:
    reason: object = exc
    if isinstance(exc, urllib.error.URLError) and exc.reason is not None:
        reason = exc.reason
    if isinstance(reason, ssl.SSLCertVerificationError) or isinstance(exc, ssl.SSLCertVerificationError):
        return TransportError(
            "Проверка TLS-сертификата не пройдена. Исправьте сертификат сервера "
            "или явно снимите флажок проверки в окне программы.",
            retryable=False,
        )
    host = urllib.parse.urlparse(url).netloc or "сервер"
    if isinstance(reason, (TimeoutError, socket.timeout)) or isinstance(exc, (TimeoutError, socket.timeout)):
        return TransportError(f"Истекло время ожидания ответа {host}.", retryable=True)
    detail = redact_text(str(reason))
    return TransportError(f"Не удалось подключиться к {host}: {detail}", retryable=True)


def _reject_header_breaks(value: str, label: str) -> str:
    if "\r" in value or "\n" in value:
        raise ValueError(f"{label} содержит недопустимый перевод строки.")
    return value
