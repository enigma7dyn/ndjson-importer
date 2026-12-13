from __future__ import annotations

import csv
import tempfile
import threading
import time
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path

from ndjson_to_es.bulk import (
    BulkResponse,
    document_id,
    encode_bulk_body,
    encode_bulk_item,
    redact_text,
    retry_delay,
)
from ndjson_to_es.client import EsRequestError, TransportError
from ndjson_to_es.reader import iter_ndjson
from ndjson_to_es.roads import extract_road_segments, road_index_body, road_index_name
from ndjson_to_es.transform import prepare_document

MAX_RETRIES = 4
MAX_BATCH_BYTES = 8 * 1024 * 1024


class UploadCancelled(Exception):
    pass


class ImportStopped(Exception):
    """Дальнейшие пакеты отправлять нельзя, ошибка уже записана в отчёт."""


@dataclass(frozen=True)
class Progress:
    bytes_done: int
    bytes_total: int
    success: int
    errors: int
    current_file: str
    status: str
    log: str | None = None


@dataclass(frozen=True)
class UploadSummary:
    success: int
    errors: int
    skipped_empty: int
    cancelled: bool
    report_path: str | None
    message: str


@dataclass
class _Pending:
    path: str
    line_no: int
    payload: bytes


class ErrorReport:
    def __init__(self, directory: Path | None = None):
        folder = directory or Path(tempfile.gettempdir()) / "NdjsonToElasticsearch"
        folder.mkdir(parents=True, exist_ok=True)
        stamp = time.strftime("%Y%m%d-%H%M%S")
        self.path = folder / f"errors-{stamp}.csv"
        self.count = 0
        self._handle = self.path.open("w", encoding="utf-8-sig", newline="")
        self._writer = csv.writer(self._handle, delimiter=";")
        self._writer.writerow(["файл", "строка", "этап", "сообщение"])

    def add(self, file: str, line: int, stage: str, message: str) -> None:
        self.count += 1
        self._writer.writerow([file, line, stage, redact_text(message)])
        self._handle.flush()

    def close(self) -> Path | None:
        self._handle.close()
        if self.count == 0:
            self.path.unlink(missing_ok=True)
            return None
        return self.path


def import_files(
    paths: list[Path],
    client,
    *,
    batch_size: int = 200,
    max_batch_bytes: int = MAX_BATCH_BYTES,
    max_retries: int = MAX_RETRIES,
    cancel_event: threading.Event | None = None,
    on_progress=None,
    report_dir: Path | None = None,
    source_names: Mapping[Path, str] | None = None,
    pause=None,
) -> UploadSummary:
    if batch_size < 1:
        raise ValueError("Размер пакета должен быть больше нуля.")
    worker = _Importer(
        paths=paths,
        client=client,
        batch_size=batch_size,
        max_batch_bytes=max_batch_bytes,
        max_retries=max_retries,
        cancel_event=cancel_event or threading.Event(),
        on_progress=on_progress,
        report=ErrorReport(report_dir),
        source_names=source_names or {},
        pause=pause,
    )
    return worker.run()


class _Importer:
    def __init__(
        self,
        *,
        paths: list[Path],
        client,
        batch_size: int,
        max_batch_bytes: int,
        max_retries: int,
        cancel_event: threading.Event,
        on_progress,
        report: ErrorReport,
        source_names: Mapping[Path, str],
        pause,
    ):
        self.paths = paths
        self.client = client
        self.batch_size = batch_size
        self.max_batch_bytes = max_batch_bytes
        self.max_retries = max_retries
        self.cancel_event = cancel_event
        self.on_progress = on_progress
        self.report = report
        self.source_names = source_names
        self.pause = pause
        self.success = 0
        self.errors = 0
        self.skipped_empty = 0
        self.bytes_done = 0
        self.bytes_total = 0
        self.current_file = ""
        self.index_ready = False
        self.roads_index_ready = False
        self.roads_success = 0
        self.roads_index = road_index_name(client.index) if client.index else ""
        self.logged_error_limit = False
        self._last_emit = 0.0

    def run(self) -> UploadSummary:
        cancelled = False
        try:
            self._check_cancel()
            usable: list[Path] = []
            for path in self.paths:
                try:
                    self.bytes_total += path.stat().st_size
                    usable.append(path)
                except OSError as exc:
                    self._fail(self._source_name(path), 0, "чтение", f"Файл недоступен: {exc.strerror or exc}")
            self._emit(status="Чтение файлов", force=True)
            for path in usable:
                self._read_file(path)
            if self.success - self.roads_success:
                self._refresh()
            if self.roads_success:
                self._refresh_roads()
        except UploadCancelled:
            cancelled = True
        except ImportStopped as exc:
            self._emit(status=str(exc), log=str(exc), force=True)
        except EsRequestError as exc:
            self._fail(self.current_file or "", 0, "загрузка", str(exc))
            self._emit(status=str(exc), log=str(exc), force=True)
        report_path = self.report.close()
        if cancelled:
            message = (
                f"Загрузка отменена. Успешно отправлено документов: {self.success}. "
                f"Ошибок: {self.errors}. Уже принятые пакеты сохранены в Elasticsearch."
            )
        elif self.errors:
            message = f"Загрузка завершена. Успешно: {self.success}. Ошибок: {self.errors}."
        else:
            message = f"Загрузка завершена. Успешно: {self.success}. Ошибок нет."
        self._emit(status=message, log=message, force=True)
        return UploadSummary(
            success=self.success,
            errors=self.errors,
            skipped_empty=self.skipped_empty,
            cancelled=cancelled,
            report_path=str(report_path) if report_path else None,
            message=message,
        )

    def _read_file(self, path: Path) -> None:
        source_name = self._source_name(path)
        self.current_file = source_name
        self._check_cancel()
        done_before = self.bytes_done
        self._emit(status=f"Чтение {source_name}", log=f"Чтение {source_name}", force=True)
        try:
            stream = iter_ndjson(path)
        except OSError as exc:
            self._fail(source_name, 0, "чтение", f"Файл недоступен: {exc.strerror or exc}")
            return
        batch: list[_Pending] = []
        batch_bytes = 0
        roads_batch: list[_Pending] = []
        roads_batch_bytes = 0
        try:
            for item in stream:
                self._check_cancel()
                self.bytes_done = done_before + item.byte_pos
                if item.empty:
                    self.skipped_empty += 1
                    self._emit(status=f"{source_name}: пропуск пустых строк")
                    continue
                if item.error:
                    self._fail(source_name, item.line_no, "чтение", item.error)
                    continue
                try:
                    document = prepare_document(item.record or {})
                    stable_identity = (
                        f"{path.resolve()}\0{item.line_no}\0{item.source_text or ''}"
                    )
                    payload = encode_bulk_item(
                        self.client.index,
                        document_id(stable_identity),
                        document,
                    )
                except ValueError as exc:
                    self._fail(source_name, item.line_no, "проверка", f"Строка {item.line_no}: {exc}")
                    continue
                pending = _Pending(source_name, item.line_no, payload)
                segments, segment_errors = extract_road_segments(item.record or {}, self.client.index)
                for message in segment_errors:
                    self._fail(source_name, item.line_no, "дорожная геометрия", message)
                for segment_number, segment in enumerate(segments):
                    segment_payload = encode_bulk_item(
                        self.roads_index,
                        document_id(f"{stable_identity}\\0road\\0{segment_number}"),
                        segment,
                    )
                    if roads_batch and (
                        len(roads_batch) >= self.batch_size
                        or roads_batch_bytes + len(segment_payload) > self.max_batch_bytes
                    ):
                        self._flush_roads(roads_batch)
                        roads_batch = []
                        roads_batch_bytes = 0
                    roads_batch.append(_Pending(source_name, item.line_no, segment_payload))
                    roads_batch_bytes += len(segment_payload)
                if batch and (
                    len(batch) >= self.batch_size or batch_bytes + len(payload) > self.max_batch_bytes
                ):
                    self._flush(batch)
                    batch = []
                    batch_bytes = 0
                batch.append(pending)
                batch_bytes += len(payload)
                self._emit(status=f"{source_name}: подготовлено строк {item.line_no}")
        except OSError as exc:
            self._fail(source_name, 0, "чтение", f"Ошибка чтения: {exc.strerror or exc}")
        if batch:
            self._flush(batch)
        if roads_batch:
            self._flush_roads(roads_batch)
        try:
            self.bytes_done = done_before + path.stat().st_size
        except OSError:
            pass
        self._emit(status=f"{source_name}: файл прочитан", log=f"Файл {source_name} прочитан", force=True)

    def _source_name(self, path: Path) -> str:
        return self.source_names.get(path, path.name)

    def _flush(self, batch: list[_Pending]) -> None:
        self._ensure_index()
        self._send(batch)

    def _flush_roads(self, batch: list[_Pending]) -> None:
        if not self._ensure_roads_index(batch):
            return
        successes_before = self.success
        try:
            self._send(batch)
        except ImportStopped:
            return
        self.roads_success += self.success - successes_before

    def _ensure_roads_index(self, batch: list[_Pending]) -> bool:
        if self.roads_index_ready:
            return True
        attempt = 0
        while True:
            self._check_cancel()
            try:
                self.client.ensure_named_index(self.roads_index, road_index_body())
                self.roads_index_ready = True
                self._emit(
                    status="Индекс дорожных сегментов готов",
                    log=f"Декодированные линии Traffic flow загружаются в индекс {self.roads_index}.",
                    force=True,
                )
                return True
            except TransportError as exc:
                if exc.retryable and attempt < self.max_retries:
                    self._wait(attempt, None, str(exc))
                    attempt += 1
                    continue
                self._fail_many(batch, str(exc))
                return False
            except EsRequestError as exc:
                self._fail_many(batch, str(exc))
                return False

    def _ensure_index(self) -> None:
        if self.index_ready:
            return
        attempt = 0
        while True:
            self._check_cancel()
            try:
                state = self.client.ensure_index()
            except TransportError as exc:
                if not exc.retryable or attempt >= self.max_retries:
                    raise EsRequestError(str(exc)) from exc
                self._wait(attempt, None, str(exc))
                attempt += 1
                continue
            self.index_ready = True
            if state == "created":
                self._emit(
                    status="Индекс создан",
                    log="Создан индекс. Поле времени @timestamp сопоставлено с датой.",
                    force=True,
                )
            else:
                self._emit(
                    status="Индекс уже существует",
                    log="Индекс уже существует, сопоставление полей не изменялось.",
                    force=True,
                )
            return

    def _send(self, batch: list[_Pending]) -> None:
        self._send_pending(list(batch), 0)

    def _send_pending(self, pending: list[_Pending], attempt: int) -> None:
        while pending:
            self._check_cancel()
            body = encode_bulk_body([item.payload for item in pending])
            try:
                response = self.client.bulk(body)
            except EsRequestError as exc:
                self._fail_many(pending, str(exc))
                raise ImportStopped(str(exc)) from exc
            except TransportError as exc:
                if not exc.retryable or attempt >= self.max_retries:
                    self._fail_many(pending, str(exc))
                    return
                self._wait(attempt, None, str(exc))
                attempt += 1
                continue
            if not isinstance(response, BulkResponse):
                self._fail_many(pending, "Клиент вернул непонятный ответ Bulk API.")
                return
            if response.status == 413 and len(pending) > 1:
                middle = len(pending) // 2
                self._send(pending[:middle])
                self._send(pending[middle:])
                return
            if response.items is None:
                if response.retryable and attempt < self.max_retries:
                    self._wait(attempt, response.retry_after, response.message or f"HTTP {response.status}")
                    attempt += 1
                    continue
                self._fail_many(pending, response.message or f"HTTP {response.status}")
                return
            if len(response.items) != len(pending):
                self._fail_many(
                    pending,
                    "Число результатов в ответе Bulk API не совпало с числом документов. "
                    "Повтор не выполнен, чтобы не создать дубликаты.",
                )
                return
            again: list[_Pending] = []
            for doc, item in zip(pending, response.items):
                if item.ok:
                    self.success += 1
                    continue
                if item.retryable and attempt < self.max_retries:
                    again.append(doc)
                    continue
                self._fail(doc.path, doc.line_no, "загрузка", item.message or f"HTTP {item.status}")
            self._emit(
                status=f"Успешно {self.success}, ошибок {self.errors}",
                force=True,
            )
            if not again:
                return
            self._wait(attempt, response.retry_after, "часть документов временно отклонена")
            attempt += 1
            pending = again

    def _refresh(self) -> None:
        try:
            self.client.refresh_index()
        except (EsRequestError, TransportError) as exc:
            self._emit(status="Индекс обновится с обычной задержкой", log=str(exc), force=True)

    def _refresh_roads(self) -> None:
        try:
            self.client.refresh_named_index(self.roads_index)
        except (EsRequestError, TransportError) as exc:
            self._emit(
                status="Индекс дорожных сегментов обновится с обычной задержкой",
                log=str(exc),
                force=True,
            )

    def _wait(self, attempt: int, retry_after: float | None, reason: str) -> None:
        delay = retry_delay(attempt, retry_after)
        self._emit(
            status=f"Повтор через {delay:.1f} с",
            log=f"Временная ошибка ({reason}). Повтор {attempt + 1} из {self.max_retries} через {delay:.1f} с.",
            force=True,
        )
        self._check_cancel()
        if self.pause is not None:
            self.pause(delay)
        else:
            _interruptible_sleep(delay, self.cancel_event)
        self._check_cancel()

    def _fail(self, file: str, line: int, stage: str, message: str) -> None:
        self.errors += 1
        self.report.add(file, line, stage, message)
        log = None
        if self.errors <= 20:
            place = f"{file}:{line}" if line else file
            log = f"{place}: {message}" if place else message
        elif not self.logged_error_limit:
            self.logged_error_limit = True
            log = "Дальнейшие ошибки записаны только в отчёт."
        self._emit(status=f"Успешно {self.success}, ошибок {self.errors}", log=log, force=log is not None)

    def _fail_many(self, docs: list[_Pending], message: str) -> None:
        for doc in docs:
            self._fail(doc.path, doc.line_no, "загрузка", message)

    def _check_cancel(self) -> None:
        if self.cancel_event.is_set():
            raise UploadCancelled()

    def _emit(self, *, status: str, log: str | None = None, force: bool = False) -> None:
        now = time.monotonic()
        if not force and now - self._last_emit < 0.1:
            return
        self._last_emit = now
        if self.on_progress is None:
            return
        self.on_progress(
            Progress(
                bytes_done=self.bytes_done,
                bytes_total=self.bytes_total,
                success=self.success,
                errors=self.errors,
                current_file=self.current_file,
                status=status,
                log=log,
            )
        )


def _interruptible_sleep(seconds: float, cancel_event: threading.Event) -> None:
    deadline = time.monotonic() + seconds
    while True:
        if cancel_event.is_set():
            raise UploadCancelled()
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            return
        time.sleep(min(0.1, remaining))
