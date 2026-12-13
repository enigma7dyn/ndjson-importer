from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path

from ndjson_to_es.settings_store import Settings, load_settings, save_settings
from ndjson_to_es.transform import new_index_body, prepare_document


class SettingsTests(unittest.TestCase):
	def test_persists_preferences_without_credentials(self) -> None:
		with tempfile.TemporaryDirectory() as directory:
			path = Path(directory) / "settings.json"
			save_settings(Settings(es_url="https://es.example", index="traffic-data"), path)
			saved = json.loads(path.read_text(encoding="utf-8"))
			loaded = load_settings(path)

		self.assertEqual(loaded.es_url, "https://es.example")
		self.assertEqual(loaded.index, "traffic-data")
		self.assertNotIn("password", saved)
		self.assertNotIn("api_key", saved)


class DocumentTransformTests(unittest.TestCase):
	def test_adds_timestamp_and_keeps_source_fields(self) -> None:
		record = {
			"fetchedTime": "2026-01-02T03:04:05.123456Z",
			"zoom": "12",
			"x": 2859,
			"y": 1366,
			"data": {"nested": {"value": True}},
		}

		document = prepare_document(record)
		mapping = new_index_body()["mappings"]
		mappings = mapping["properties"]

		self.assertEqual(document["@timestamp"], "2026-01-02T03:04:05.123Z")
		self.assertEqual(document["fetchedTime"], record["fetchedTime"])
		self.assertEqual(document["zoom"], 12)
		self.assertEqual(document["x"], 2859)
		self.assertEqual(document["y"], 1366)
		self.assertEqual(document["data"], record["data"])
		self.assertEqual(mappings["@timestamp"]["type"], "date")
		self.assertEqual(mappings["data"]["type"], "object")
		self.assertEqual(len(mapping["dynamic_templates"]), 2)
		for template in mapping["dynamic_templates"]:
			definition = next(iter(template.values()))
			self.assertEqual(definition["path_match"], "data.*")
			self.assertEqual(definition["mapping"]["type"], "double")

	def test_does_not_invent_optional_fields(self) -> None:
		self.assertEqual(prepare_document({"data": {"x": 1}}), {"data": {"x": 1}})


if __name__ == "__main__":
	unittest.main()
