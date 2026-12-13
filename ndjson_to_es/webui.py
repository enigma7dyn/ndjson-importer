from __future__ import annotations

import json
import secrets
import tempfile
import threading
import uuid
import webbrowser
from http import HTTPStatus
from http.cookies import CookieError, SimpleCookie
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlparse

from ndjson_to_es.client import Auth, ElasticsearchClient
from ndjson_to_es.importer import Progress, import_files
from ndjson_to_es.kibana_dashboards import create_dashboards
from ndjson_to_es.roads import road_index_name
from ndjson_to_es.settings_store import Settings, load_settings, save_settings
from ndjson_to_es.validation import resolve_data_view_pattern, validate_http_url, validate_index_name

WEB_DIR = Path(__file__).with_name("web")
CHUNK_LIMIT = 2 * 1024 * 1024
_JSON_LIMIT = 1024 * 1024


class ApplicationState:
	def __init__(self, staging_dir: Path):
		self.lock = threading.RLock()
		self.staging_dir = staging_dir
		self.settings = load_settings()
		if not self.settings.es_url:
			self.settings.es_url = "http://localhost:9200"
		if not self.settings.kibana_url:
			self.settings.kibana_url = "http://localhost:5601"
		self.files: dict[str, dict] = {}
		self.status = "Готово к работе"
		self.success = 0
		self.errors = 0
		self.bytes_done = 0
		self.bytes_total = 0
		self.current_file = ""
		self.busy = False
		self.can_cancel = False
		self.cancel_event: threading.Event | None = None
		self.worker: threading.Thread | None = None
		self.report_path: Path | None = None
		self.dashboard_links: list[dict[str, str]] = []
		self.last_message = ""

	def snapshot(self) -> dict:
		with self.lock:
			return {
				"settings": self.settings.to_dict(),
				"files": [
					{"id": file_id, "name": entry["name"], "size": entry["size"], "complete": entry["complete"]}
					for file_id, entry in self.files.items()
				],
				"status": self.status,
				"success": self.success,
				"errors": self.errors,
				"bytes_done": self.bytes_done,
				"bytes_total": self.bytes_total,
				"current_file": self.current_file,
				"busy": self.busy,
				"can_cancel": self.can_cancel,
				"report_available": bool(self.report_path and self.report_path.is_file()),
				"dashboard_links": list(self.dashboard_links),
				"last_message": self.last_message,
			}

	def save_preferences(self, raw: dict) -> None:
		current = self.settings
		try:
			batch_size = int(raw.get("batch_size", current.batch_size))
		except (TypeError, ValueError):
			raise ValueError("Размер пакета должен быть числом от 1 до 5000.") from None
		if not 1 <= batch_size <= 5000:
			raise ValueError("Размер пакета должен быть от 1 до 5000.")
		auth_mode = raw.get("auth_mode", current.auth_mode)
		if auth_mode not in {"none", "basic", "api_key"}:
			raise ValueError("Выбран неизвестный способ авторизации.")
		settings = Settings(
			es_url=str(raw.get("es_url", current.es_url)).strip(),
			index=str(raw.get("index", current.index)).strip(),
			auth_mode=auth_mode,
			verify_tls=raw.get("verify_tls", current.verify_tls) is True,
			kibana_url=str(raw.get("kibana_url", current.kibana_url)).strip(),
			batch_size=batch_size,
			data_view_pattern=str(raw.get("data_view_pattern", current.data_view_pattern)).strip(),
			last_dir=current.last_dir,
		)
		save_settings(settings)
		with self.lock:
			self.settings = settings

	def create_client(self, raw: dict, *, need_index: bool) -> ElasticsearchClient:
		url = validate_http_url(str(raw.get("es_url", self.settings.es_url)))
		index_value = str(raw.get("index", self.settings.index)).strip()
		index = validate_index_name(index_value) if need_index else index_value
		auth_mode = raw.get("auth_mode", self.settings.auth_mode)
		auth = Auth(
			auth_mode,
			username=str(raw.get("username", "")),
			password=str(raw.get("password", "")),
			api_key=str(raw.get("api_key", "")),
		)
		verify_tls = raw.get("verify_tls", self.settings.verify_tls) is True
		return ElasticsearchClient(url, auth, index=index, verify_tls=verify_tls)

	def begin(self, name: str, target, *, can_cancel: bool = False) -> None:
		with self.lock:
			if self.busy:
				raise ValueError("Другая операция ещё выполняется.")
			self.busy = True
			self.can_cancel = can_cancel
			self.status = name
			self.last_message = ""
			self.cancel_event = threading.Event()
			event = self.cancel_event

		def run() -> None:
			try:
				target(event)
			except Exception as exc:
				with self.lock:
					self.status = "Операция завершилась с ошибкой"
					self.last_message = str(exc)
			finally:
				with self.lock:
					self.busy = False
					self.can_cancel = False
					self.cancel_event = None
					self.worker = None

		worker = threading.Thread(target=run, name="ndjson-web-worker", daemon=True)
		with self.lock:
			self.worker = worker
		worker.start()

	def update_progress(self, progress: Progress) -> None:
		with self.lock:
			self.bytes_done = progress.bytes_done
			self.bytes_total = progress.bytes_total
			self.success = progress.success
			self.errors = progress.errors
			self.current_file = progress.current_file
			self.status = progress.status
			if progress.log:
				self.last_message = progress.log

	def stage_file(self, name: str) -> dict:
		safe_name = Path(name.replace("\\", "/")).name
		if not safe_name or Path(safe_name).suffix.lower() != ".ndjson":
			raise ValueError("Можно добавлять только файлы .ndjson.")
		file_id = uuid.uuid4().hex
		path = self.staging_dir / f"{file_id}.ndjson"
		path.touch(exist_ok=False)
		entry = {"name": safe_name, "path": path, "size": 0, "complete": False}
		with self.lock:
			self.files[file_id] = entry
		return {"id": file_id, "name": safe_name}

	def append_chunk(self, file_id: str, offset: int, data: bytes) -> dict:
		if not data or len(data) > CHUNK_LIMIT:
			raise ValueError("Размер части файла должен быть от 1 байта до 2 МБ.")
		with self.lock:
			entry = self.files.get(file_id)
			if entry is None or entry["complete"]:
				raise ValueError("Файл не найден или уже загружен.")
			if offset != entry["size"]:
				raise ValueError("Получена часть файла с неправильным смещением.")
			with entry["path"].open("ab") as handle:
				handle.write(data)
			entry["size"] += len(data)
			return {"size": entry["size"]}

	def finish_file(self, file_id: str) -> None:
		with self.lock:
			entry = self.files.get(file_id)
			if entry is None:
				raise ValueError("Файл не найден.")
			if entry["size"] == 0:
				raise ValueError("Файл пуст.")
			entry["complete"] = True

	def remove_files(self, file_ids: list[str] | None = None) -> None:
		with self.lock:
			if self.busy:
				raise ValueError("Нельзя изменять список во время импорта.")
			ids = list(self.files) if file_ids is None else file_ids
			for file_id in ids:
				entry = self.files.pop(file_id, None)
				if entry:
					entry["path"].unlink(missing_ok=True)


def create_server(host: str = "127.0.0.1", port: int = 0) -> tuple[ThreadingHTTPServer, ApplicationState, str]:
	staging = tempfile.TemporaryDirectory(prefix="ndjson-to-es-")
	state = ApplicationState(Path(staging.name))
	session_token = secrets.token_urlsafe(32)
	static_files = {
		"/": (WEB_DIR / "index.html", "text/html; charset=utf-8"),
		"/style.css": (WEB_DIR / "style.css", "text/css; charset=utf-8"),
		"/purple.css": (WEB_DIR / "purple.css", "text/css; charset=utf-8"),
		"/app.js": (WEB_DIR / "app.js", "text/javascript; charset=utf-8"),
	}

	class Handler(BaseHTTPRequestHandler):
		server_version = "NdjsonImporter/1.0"

		def log_message(self, _format: str, *args) -> None:
			return

		def _send(self, status: int, body: bytes, content_type: str = "application/json; charset=utf-8", extra: dict | None = None) -> None:
			self.send_response(status)
			self.send_header("Content-Type", content_type)
			self.send_header("Content-Length", str(len(body)))
			self.send_header("X-Content-Type-Options", "nosniff")
			self.send_header("Cache-Control", "no-store")
			self.send_header("Content-Security-Policy", "default-src 'self'; connect-src 'self'; style-src 'self'; script-src 'self'; img-src 'self' data:; frame-ancestors 'none'; base-uri 'none'; form-action 'self'")
			self.send_header("X-Frame-Options", "DENY")
			self.send_header("Referrer-Policy", "no-referrer")
			self.send_header("Cross-Origin-Resource-Policy", "same-origin")
			if extra:
				for key, value in extra.items():
					self.send_header(key, value)
			self.end_headers()
			self.wfile.write(body)

		def _json(self, status: int, payload: dict) -> None:
			self._send(status, json.dumps(payload, ensure_ascii=False).encode("utf-8"))

		def _read_json(self) -> dict:
			length = int(self.headers.get("Content-Length", "0"))
			if length < 1 or length > _JSON_LIMIT:
				raise ValueError("Некорректный размер запроса.")
			raw = self.rfile.read(length)
			payload = json.loads(raw.decode("utf-8"))
			if not isinstance(payload, dict):
				raise ValueError("Ожидался JSON-объект.")
			return payload

		def _has_session(self) -> bool:
			parsed_cookie = SimpleCookie()
			try:
				parsed_cookie.load(self.headers.get("Cookie", ""))
			except CookieError:
				return False
			session = parsed_cookie.get("ndjson_session")
			return session is not None and secrets.compare_digest(session.value, session_token)

		def _authorized(self) -> bool:
			origin = self.headers.get("Origin", "")
			expected = f"http://{self.server.server_address[0]}:{self.server.server_address[1]}"
			return origin == expected and self._has_session()

		def _require_write_auth(self) -> bool:
			if self._authorized():
				return True
			self._json(HTTPStatus.FORBIDDEN, {"error": "Запрос не прошёл проверку локальной сессии."})
			return False

		def do_GET(self) -> None:
			parsed = urlparse(self.path)
			if parsed.path in static_files:
				path, content_type = static_files[parsed.path]
				try:
					body = path.read_bytes()
				except OSError:
					self._json(HTTPStatus.INTERNAL_SERVER_ERROR, {"error": "Файлы интерфейса не найдены."})
					return
				extra = None
				if parsed.path == "/":
					extra = {"Set-Cookie": f"ndjson_session={session_token}; HttpOnly; SameSite=Strict; Path=/"}
				self._send(HTTPStatus.OK, body, content_type, extra)
				return
			if parsed.path in {"/api/state", "/api/report"} and not self._has_session():
				self._json(HTTPStatus.FORBIDDEN, {"error": "Локальная сессия отсутствует."})
				return
			if parsed.path == "/api/state":
				self._json(HTTPStatus.OK, state.snapshot())
				return
			if parsed.path == "/api/report":
				query = parse_qs(parsed.query)
				with state.lock:
					report = state.report_path
				if not report or not report.is_file():
					self._json(HTTPStatus.NOT_FOUND, {"error": "Отчёт ещё не создан."})
					return
				disposition = "attachment" if query.get("download") == ["1"] else "inline"
				try:
					length = report.stat().st_size
					handle = report.open("rb")
				except OSError:
					self._json(HTTPStatus.NOT_FOUND, {"error": "Отчёт больше недоступен."})
					return
				self.send_response(HTTPStatus.OK)
				self.send_header("Content-Type", "text/csv; charset=utf-8")
				self.send_header("Content-Length", str(length))
				self.send_header("Content-Disposition", f'{disposition}; filename="{report.name}"')
				self.send_header("X-Content-Type-Options", "nosniff")
				self.send_header("Cache-Control", "no-store")
				self.end_headers()
				with handle:
					while chunk := handle.read(64 * 1024):
						self.wfile.write(chunk)
				return
			self._json(HTTPStatus.NOT_FOUND, {"error": "Страница не найдена."})

		def do_POST(self) -> None:
			if not self._require_write_auth():
				return
			parsed = urlparse(self.path)
			try:
				if parsed.path == "/api/settings":
					state.save_preferences(self._read_json())
					self._json(HTTPStatus.OK, {"ok": True})
				elif parsed.path == "/api/check":
					raw = self._read_json()
					client = state.create_client(raw, need_index=False)

					def check(_cancel: threading.Event) -> None:
						message = client.check_connection()
						with state.lock:
							state.status = message
							state.last_message = message

					state.begin("Проверка подключения…", check)
					self._json(HTTPStatus.ACCEPTED, {"ok": True})
				elif parsed.path == "/api/import":
					raw = self._read_json()
					client = state.create_client(raw, need_index=True)
					batch_size = int(raw.get("batch_size", state.settings.batch_size))
					if not 1 <= batch_size <= 5000:
						raise ValueError("Размер пакета должен быть от 1 до 5000 документов.")
					with state.lock:
						selected_entries = [entry for entry in state.files.values() if entry["complete"]]
						selected = [entry["path"] for entry in selected_entries]
						source_names = {entry["path"]: entry["name"] for entry in selected_entries}
					if not selected:
						raise ValueError("Добавьте хотя бы один законченный .ndjson-файл.")
					state.save_preferences(raw)
					with state.lock:
						state.success = 0
						state.errors = 0
						state.bytes_done = 0
						state.bytes_total = 0
						state.report_path = None

					def upload(cancel: threading.Event) -> None:
						summary = import_files(
							selected,
							client,
							batch_size=batch_size,
							cancel_event=cancel,
							on_progress=state.update_progress,
							source_names=source_names,
						)
						with state.lock:
							state.report_path = Path(summary.report_path) if summary.report_path else None
							state.status = summary.message
							state.last_message = summary.message
							state.success = summary.success
							state.errors = summary.errors

					state.begin("Импорт запускается…", upload, can_cancel=True)
					self._json(HTTPStatus.ACCEPTED, {"ok": True})
				elif parsed.path == "/api/dashboards":
					raw = self._read_json()
					client = state.create_client(raw, need_index=True)
					kibana_url = validate_http_url(str(raw.get("kibana_url", state.settings.kibana_url)))
					roads_index = road_index_name(client.index)
					state.save_preferences(raw)

					def make_dashboards(_cancel: threading.Event) -> None:
						dashboards = create_dashboards(client, kibana_url, client.index, roads_index)
						message = "Созданы дашборды: " + "; ".join(
							f"{item['title']} — {item['url']}" for item in dashboards
						)
						with state.lock:
							state.dashboard_links = dashboards
							state.status = "Дашборды Kibana готовы"
							state.last_message = message

					state.begin("Создание двух дашбордов Kibana…", make_dashboards)
					self._json(HTTPStatus.ACCEPTED, {"ok": True})
				elif parsed.path == "/api/dataview":
					raw = self._read_json()
					client = state.create_client(raw, need_index=True)
					kibana_url = validate_http_url(str(raw.get("kibana_url", state.settings.kibana_url)))
					pattern = resolve_data_view_pattern(
						str(raw.get("index", state.settings.index)),
						str(raw.get("data_view_pattern", "")),
					)

					def create_view(_cancel: threading.Event) -> None:
						message = client.create_data_view(kibana_url, pattern)
						with state.lock:
							state.status = message
							state.last_message = message

					state.begin("Создание Data View…", create_view)
					self._json(HTTPStatus.ACCEPTED, {"ok": True})
				elif parsed.path == "/api/files/start":
					raw = self._read_json()
					file = state.stage_file(str(raw.get("name", "")))
					self._json(HTTPStatus.CREATED, file)
				elif parsed.path.startswith("/api/files/") and parsed.path.endswith("/finish"):
					file_id = parsed.path.removeprefix("/api/files/").removesuffix("/finish").strip("/")
					state.finish_file(file_id)
					self._json(HTTPStatus.OK, {"ok": True})
				elif parsed.path.startswith("/api/files/") and parsed.path.endswith("/chunk"):
					file_id = parsed.path.removeprefix("/api/files/").removesuffix("/chunk").strip("/")
					try:
						length = int(self.headers.get("Content-Length", "0"))
						offset = int(self.headers.get("X-File-Offset", "-1"))
					except ValueError:
						raise ValueError("Некорректный размер или смещение части файла.") from None
					if length < 1 or length > CHUNK_LIMIT:
						raise ValueError("Часть файла должна быть размером не более 2 МБ.")
					data = self.rfile.read(length)
					result = state.append_chunk(file_id, offset, data)
					self._json(HTTPStatus.OK, result)
				elif parsed.path == "/api/files/remove":
					raw = self._read_json()
					ids = raw.get("ids")
					if ids is not None and (not isinstance(ids, list) or not all(isinstance(item, str) for item in ids)):
						raise ValueError("Некорректный список файлов.")
					state.remove_files(ids)
					self._json(HTTPStatus.OK, {"ok": True})
				elif parsed.path == "/api/cancel":
					with state.lock:
						cancel = state.cancel_event if state.can_cancel else None
					if cancel:
						cancel.set()
						state.status = "Отмена запрошена; завершается текущий HTTP-запрос…"
					self._json(HTTPStatus.OK, {"ok": True})
				elif parsed.path == "/api/shutdown":
					state.save_preferences(self._read_json())
					with state.lock:
						if state.cancel_event:
							state.cancel_event.set()
					self._json(HTTPStatus.OK, {"ok": True})

					def stop_after_worker() -> None:
						with state.lock:
							worker = state.worker
						if worker and worker is not threading.current_thread():
							worker.join()
						self.server.shutdown()

					threading.Thread(target=stop_after_worker, daemon=True).start()
				else:
					self._json(HTTPStatus.NOT_FOUND, {"error": "Операция не найдена."})
			except (ValueError, json.JSONDecodeError, UnicodeDecodeError) as exc:
				self._json(HTTPStatus.BAD_REQUEST, {"error": str(exc)})
			except OSError as exc:
				self._json(HTTPStatus.INTERNAL_SERVER_ERROR, {"error": f"Ошибка доступа к файлу: {exc}"})
			except Exception as exc:
				self._json(HTTPStatus.INTERNAL_SERVER_ERROR, {"error": str(exc)})

		def log_error(self, _format: str, *args) -> None:
			return

	server = ThreadingHTTPServer((host, port), Handler)
	server.daemon_threads = True
	server.state = state
	server.staging = staging
	return server, state, session_token


def main() -> None:
	server, _state, _token = create_server()
	host, port = server.server_address
	url = f"http://{host}:{port}/"
	print(f"Импортёр NDJSON запущен: {url}")
	print("Откройте страницу в браузере. Для остановки закройте окно консоли или нажмите Ctrl+C.")
	webbrowser.open(url)
	try:
		server.serve_forever(poll_interval=0.25)
	except KeyboardInterrupt:
		pass
	finally:
		with server.state.lock:
			if server.state.cancel_event:
				server.state.cancel_event.set()
			worker = server.state.worker
		if worker and worker is not threading.current_thread():
			worker.join()
		server.server_close()
		server.staging.cleanup()


if __name__ == "__main__":
	main()
