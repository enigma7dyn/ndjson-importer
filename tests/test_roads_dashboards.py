from __future__ import annotations

import json
import unittest

from ndjson_to_es.client import EsRequestError, HttpResponse
from ndjson_to_es.kibana_dashboards import create_dashboards, dashboard_definitions
from ndjson_to_es.roads import extract_road_segments, road_index_body


class RoadDecoderTests(unittest.TestCase):
	def test_decodes_tags_and_vector_tile_line_to_geo_shape(self) -> None:
		record = {
			"fetchedTime": "2026-12-13T00:00:00.3683615+06:00",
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

		segments, errors = extract_road_segments(record, "traffic-data")

		self.assertEqual(errors, [])
		self.assertEqual(len(segments), 1)
		segment = segments[0]
		self.assertEqual(segment["road_category"], "motorway")
		self.assertEqual(segment["relative_speed"], 1.0)
		self.assertEqual(segment["absolute_speed"], 20.0)
		self.assertEqual(segment["tile_index"], "traffic-data")
		self.assertTrue(segment["@timestamp"].endswith("+06:00"))
		self.assertEqual(segment["geometry"]["type"], "LineString")
		self.assertEqual(len(segment["geometry"]["coordinates"]), 3)
		longitude, latitude = segment["geometry"]["coordinates"][0]
		self.assertAlmostEqual(longitude, 71.368582, places=5)
		self.assertAlmostEqual(latitude, 51.267823, places=5)

	def test_reports_invalid_feature_without_discarding_other_features(self) -> None:
		record = {
			"zoom": 2,
			"x": 1,
			"y": 1,
			"data": {
				"layers": [
					{
						"name": "Traffic flow",
						"keys": [],
						"values": [],
						"features": [
							{"type": "LINESTRING", "tags": [], "geometry": [9, 2]},
							{"type": "LINESTRING", "tags": [], "geometry": [9, 0, 0, 10, 2, 2]},
						],
					}
				]
			},
		}

		segments, errors = extract_road_segments(record, "traffic-data")

		self.assertEqual(len(segments), 1)
		self.assertEqual(len(errors), 1)
		self.assertIn("линия 0", errors[0])

	def test_new_road_index_maps_geometry_and_speed(self) -> None:
		properties = road_index_body()["mappings"]["properties"]
		self.assertEqual(properties["geometry"]["type"], "geo_shape")
		self.assertEqual(properties["absolute_speed"]["type"], "double")
		self.assertEqual(properties["relative_speed"]["type"], "double")


class FakeKibanaClient:
	index = "traffic-data"

	def __init__(self) -> None:
		self.requests: list[tuple[str, str, bytes | None]] = []

	def _request(self, method: str, url: str, **kwargs) -> HttpResponse:
		body = kwargs.get("body")
		self.requests.append((method, url, body))
		if method == "PUT":
			return HttpResponse(404, {}, b'{"message":"not found"}')
		objects = json.loads(body.decode("utf-8")) if body else []
		return HttpResponse(
			200,
			{},
			json.dumps({"saved_objects": [{"id": item["id"]} for item in objects]}).encode("utf-8"),
		)

	def create_data_view(self, kibana_url: str, pattern: str) -> str:
		return f"Data View {pattern} created"

	def _find_data_view(self, kibana_url: str, pattern: str) -> str:
		return f"view-{pattern}"


class DashboardDefinitionTests(unittest.TestCase):
	def test_builds_two_distinct_dashboards_for_tile_and_road_indices(self) -> None:
		dashboards = dashboard_definitions("traffic-data", "traffic-data-roads")

		self.assertEqual(len(dashboards), 2)
		self.assertNotEqual(dashboards[0]["id"], dashboards[1]["id"])
		self.assertIn("overview", dashboards[0]["id"])
		self.assertIn("speed", dashboards[1]["id"])
		queries = [
			panel["config"]["data_source"]["query"]
			for dashboard in dashboards
			for panel in dashboard["panels"]
			if panel["config"].get("type") == "metric"
		]
		self.assertTrue(any("FROM `traffic-data`" in query for query in queries))
		self.assertTrue(any("FROM `traffic-data-roads`" in query for query in queries))
		self.assertTrue(any("AVG(absolute_speed)" in query for query in queries))

	def test_uses_saved_object_fallback_when_modern_dashboard_api_is_missing(self) -> None:
		client = FakeKibanaClient()

		dashboards = create_dashboards(client, "http://localhost:5601", "traffic-data", "traffic-data-roads")

		self.assertEqual(len(dashboards), 2)
		self.assertIn("/app/dashboards#/view/", dashboards[0]["url"])
		legacy_request = client.requests[-1]
		self.assertEqual(legacy_request[0], "POST")
		objects = json.loads(legacy_request[2].decode("utf-8"))
		self.assertEqual(sum(item["type"] == "dashboard" for item in objects), 2)
		visualizations = [item for item in objects if item["type"] == "visualization"]
		self.assertEqual(len(visualizations), 9)
		self.assertEqual(
			{json.loads(item["attributes"]["visState"])["type"] for item in visualizations},
			{"line", "horizontal_bar", "histogram"},
		)
		self.assertTrue(any("zoom" in item["attributes"]["title"] for item in visualizations))
		self.assertTrue(any("absolute_speed" in item["attributes"]["title"] for item in visualizations))
		histograms = [
			item for item in visualizations
			if json.loads(item["attributes"]["visState"])["aggs"][1]["type"] == "histogram"
		]
		self.assertEqual(len(histograms), 2)
		aggs_by_field = {
			item["attributes"]["title"].split(" по ")[-1]: json.loads(item["attributes"]["visState"])["aggs"]
			for item in visualizations
			if "Распределение" in item["attributes"]["title"]
		}
		self.assertEqual(aggs_by_field["absolute_speed"][1]["params"]["interval"], 10)
		self.assertEqual(aggs_by_field["relative_speed"][1]["params"]["interval"], 0.1)
		percentile_charts = [
			json.loads(item["attributes"]["visState"])
			for item in visualizations
			if "перцентиль" in item["attributes"]["title"] or "Медианная" in item["attributes"]["title"]
		]
		self.assertEqual(len(percentile_charts), 2)
		self.assertEqual(
			{state["aggs"][0]["params"]["percents"][0] for state in percentile_charts},
			{50, 90},
		)
		for item in objects:
			if item["type"] == "dashboard":
				self.assertEqual(item["attributes"]["refreshInterval"], {"pause": True, "value": 0})
				panels = json.loads(item["attributes"]["panelsJSON"])
				panel_references = {panel["panelRefName"] for panel in panels}
				object_references = {reference["name"] for reference in item["references"]}
				self.assertEqual(panel_references, object_references)
				self.assertTrue(all("id" not in panel and "type" not in panel for panel in panels))

	def test_reports_kibana_error_for_specific_saved_object(self) -> None:
		class RejectingClient(FakeKibanaClient):
			def _request(self, method: str, url: str, **kwargs) -> HttpResponse:
				body = kwargs.get("body")
				self.requests.append((method, url, body))
				if method == "PUT":
					return HttpResponse(404, {}, b'{"message":"not found"}')
				objects = json.loads(body.decode("utf-8")) if body else []
				saved = [{"id": item["id"]} for item in objects]
				saved[-1] = {
					"id": objects[-1]["id"],
					"error": {"statusCode": 400, "message": "invalid panelsJSON"},
				}
				return HttpResponse(200, {}, json.dumps({"saved_objects": saved}).encode("utf-8"))

		with self.assertRaisesRegex(EsRequestError, r"dashboard/.*HTTP 400: invalid panelsJSON"):
			create_dashboards(RejectingClient(), "http://localhost:5601", "traffic-data", "traffic-data-roads")


if __name__ == "__main__":
	unittest.main()
