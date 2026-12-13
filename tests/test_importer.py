from __future__ import annotations

import csv
import json
import tempfile
import unittest
from pathlib import Path

from ndjson_to_es.bulk import BulkItem, BulkResponse
from ndjson_to_es.importer import import_files
from ndjson_to_es.reader import iter_ndjson


class FakeClient:
	index = "traffic-data"

	def __init__(self, response: BulkResponse):
		self.response = response
		self.bodies: list[bytes] = []
		self.named_indices: list[str] = []
		self.refreshed_named_indices: list[str] = []

	def ensure_index(self) -> str:
		return "created"

	def bulk(self, body: bytes) -> BulkResponse:
		self.bodies.append(body)
		return self.response

	def ensure_named_index(self, index: str, body: dict) -> str:
		self.named_indices.append(index)
		return "created"

	def refresh_index(self) -> None:
		pass

	def refresh_named_index(self, index: str) -> None:
		self.refreshed_named_indices.append(index)


class NdjsonReaderTests(unittest.TestCase):
	def test_reads_records_and_skips_empty_lines(self) -> None:
		with tempfile.TemporaryDirectory() as directory:
			path = Path(directory) / "input.ndjson"
			path.write_text('\n{"zoom":12}\n  \n{"x":2}\n', encoding="utf-8")

			rows = list(iter_ndjson(path))

		self.assertEqual(len(rows), 4)
		self.assertTrue(rows[0].empty)
		self.assertEqual(rows[1].record, {"zoom": 12})
		self.assertTrue(rows[2].empty)
		self.assertEqual(rows[3].record, {"x": 2})

	def test_reports_invalid_json_with_line_number(self) -> None:
		with tempfile.TemporaryDirectory() as directory:
			path = Path(directory) / "input.ndjson"
			path.write_text('{"ok":true}\n{bad json}\n', encoding="utf-8")

			rows = list(iter_ndjson(path))

		self.assertEqual(rows[1].line_no, 2)
		self.assertIn("Строка 2", rows[1].error)
		self.assertIn("некорректный JSON", rows[1].error)


class BulkImportTests(unittest.TestCase):
	def test_forms_bulk_lines_with_terminal_newline_and_preserves_duplicates(self) -> None:
		with tempfile.TemporaryDirectory() as directory:
			path = Path(directory) / "input.ndjson"
			path.write_text('{"zoom":12}\n{"zoom":12}\n', encoding="utf-8")
			client = FakeClient(
				BulkResponse(
					status=200,
					items=(BulkItem(True, 201, "", False), BulkItem(True, 201, "", False)),
					message="",
					retry_after=None,
					retryable=False,
				)
			)

			result = import_files([path], client, batch_size=10, report_dir=Path(directory))

		self.assertEqual(result.success, 2)
		self.assertEqual(result.errors, 0)
		body = client.bodies[0]
		self.assertTrue(body.endswith(b"\n"))
		lines = body.decode("utf-8").splitlines()
		self.assertEqual(len(lines), 4)
		actions = [json.loads(lines[0]), json.loads(lines[2])]
		self.assertNotEqual(actions[0]["index"]["_id"], actions[1]["index"]["_id"])
		self.assertEqual(json.loads(lines[1]), {"zoom": 12})

	def test_imports_source_tile_and_decoded_road_segments(self) -> None:
		record = {
			"fetchedTime": "2026-12-13T00:00:00+06:00",
			"zoom": 12,
			"x": 2859,
			"y": 1366,
			"data": {
				"layers": [
					{
						"name": "Traffic flow",
						"extent": 4096,
						"keys": ["road_category", "relative_speed", "absolute_speed"],
						"values": [
							{"stringValue": "motorway"},
							{"doubleValue": 1},
							{"doubleValue": 20},
						],
						"features": [
							{
								"tags": [0, 0, 1, 1, 2, 2],
								"type": "LINESTRING",
								"geometry": [9, 8322, 3216, 18, 8, 34, 120, 420],
							}
						],
					}
				]
			},
		}
		with tempfile.TemporaryDirectory() as directory:
			path = Path(directory) / "traffic.ndjson"
			path.write_text(json.dumps(record) + "\n", encoding="utf-8")
			client = FakeClient(BulkResponse(200, (BulkItem(True, 201, "", False),), "", None, False))

			result = import_files([path], client, report_dir=Path(directory))

		self.assertEqual(result.success, 2)
		self.assertEqual(result.errors, 0)
		self.assertEqual(client.named_indices, ["traffic-data-roads"])
		self.assertEqual(client.refreshed_named_indices, ["traffic-data-roads"])
		indices = {
			json.loads(body.decode("utf-8").splitlines()[0])["index"]["_index"]
			for body in client.bodies
		}
		self.assertEqual(indices, {"traffic-data", "traffic-data-roads"})

	def test_handles_per_document_bulk_errors(self) -> None:
		with tempfile.TemporaryDirectory() as directory:
			path = Path(directory) / "input.ndjson"
			path.write_text('{"x":1}\n{"x":2}\n', encoding="utf-8")
			client = FakeClient(
				BulkResponse(
					status=200,
					items=(
						BulkItem(True, 201, "", False),
						BulkItem(False, 400, "mapper_parsing_exception", False),
					),
					message="",
					retry_after=None,
					retryable=False,
				)
			)

			result = import_files(
				[path],
				client,
				report_dir=Path(directory),
				source_names={path: "original traffic data.ndjson"},
			)

			self.assertEqual(result.success, 1)
			self.assertEqual(result.errors, 1)
			self.assertIsNotNone(result.report_path)
			report_path = Path(result.report_path)
			with report_path.open(encoding="utf-8-sig", newline="") as handle:
				rows = list(csv.reader(handle, delimiter=";"))
			self.assertEqual(rows[0], ["файл", "строка", "этап", "сообщение"])
			self.assertEqual(rows[1][0], "original traffic data.ndjson")
			self.assertEqual(rows[1][1], "2")
			self.assertIn("mapper_parsing_exception", rows[1][3])


if __name__ == "__main__":
	unittest.main()
