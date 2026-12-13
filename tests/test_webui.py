from __future__ import annotations

import json
import threading
import unittest
import urllib.error
import urllib.request
from unittest.mock import patch

from ndjson_to_es.settings_store import Settings
from ndjson_to_es.webui import create_server


class LocalWebUiTests(unittest.TestCase):
	def setUp(self) -> None:
		with patch("ndjson_to_es.webui.load_settings", return_value=Settings()):
			self.server, self.state, self.token = create_server()
		self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
		self.thread.start()
		host, port = self.server.server_address
		self.base_url = f"http://{host}:{port}"
		self.origin = self.base_url
		self.cookie = f"ndjson_session={self.token}"

	def tearDown(self) -> None:
		self.server.shutdown()
		self.thread.join(timeout=3)
		self.server.server_close()
		self.server.staging.cleanup()

	def request(self, path: str, *, method: str = "GET", body: bytes | None = None, authorized: bool = True, headers: dict | None = None):
		request_headers = dict(headers or {})
		if authorized:
			request_headers["Cookie"] = self.cookie
			request_headers["Origin"] = self.origin
		request = urllib.request.Request(
			f"{self.base_url}{path}", data=body, headers=request_headers, method=method
		)
		return urllib.request.urlopen(request, timeout=3)

	def post_json(self, path: str, payload: dict, *, authorized: bool = True):
		return self.request(
			path,
			method="POST",
			body=json.dumps(payload).encode("utf-8"),
			authorized=authorized,
			headers={"Content-Type": "application/json"},
		)

	def test_serves_html_frontend_and_sets_session_cookie(self) -> None:
		with self.request("/") as response:
			page = response.read().decode("utf-8")
			cookie = response.headers.get("Set-Cookie", "")

		self.assertIn("text/html", response.headers.get("Content-Type", ""))
		self.assertIn("NDJSON", page)
		self.assertIn("BIG DATA компаниясы", page)
		self.assertNotIn("DataBridge", page)
		self.assertNotIn("application/x-ndjson</span>", page)
		self.assertNotIn("Закрыть программу", page)
		self.assertIn("HttpOnly", cookie)
		with self.request("/style.css") as stylesheet:
			self.assertIn(b"--accent", stylesheet.read())
		with self.request("/purple.css") as stylesheet:
			self.assertIn(b"#100b1a", stylesheet.read())

	def test_local_defaults_and_private_session(self) -> None:
		with self.assertRaises(urllib.error.HTTPError) as denied:
			self.request("/api/state", authorized=False)
		self.assertEqual(denied.exception.code, 403)
		denied.exception.close()

		with self.request("/api/state") as response:
			state = json.loads(response.read().decode("utf-8"))

		self.assertEqual(state["settings"]["es_url"], "http://localhost:9200")
		self.assertEqual(state["settings"]["kibana_url"], "http://localhost:5601")
		self.assertNotIn("password", state)
		self.assertNotIn("api_key", state)

	def test_dashboard_creation_endpoint_is_registered(self) -> None:
		with (
			patch.object(self.state, "create_client", return_value=type("Client", (), {"index": "traffic-data"})()),
			patch.object(self.state, "save_preferences"),
			patch("ndjson_to_es.webui.create_dashboards", return_value=[]),
		):
			with self.post_json(
				"/api/dashboards",
				{
					"es_url": "http://localhost:9200",
					"index": "traffic-data",
					"kibana_url": "http://localhost:5601",
				},
			) as response:
				self.assertEqual(response.status, 202)

	def test_browser_can_stage_file_in_bounded_chunks(self) -> None:
		with self.post_json("/api/files/start", {"name": "traffic.ndjson"}) as response:
			file_id = json.loads(response.read().decode("utf-8"))["id"]

		content = b'{"zoom":12}\n'
		with self.request(
			f"/api/files/{file_id}/chunk",
			method="POST",
			body=content,
			headers={"Content-Type": "application/octet-stream", "X-File-Offset": "0"},
		) as response:
			self.assertEqual(json.loads(response.read().decode("utf-8"))["size"], len(content))
		with self.post_json(f"/api/files/{file_id}/finish", {}) as response:
			self.assertEqual(response.status, 200)

		self.assertEqual(len(self.state.files), 1)
		staged = next(iter(self.state.files.values()))
		self.assertTrue(staged["complete"])
		self.assertEqual(staged["path"].read_bytes(), content)

	def test_rejects_non_ndjson_and_out_of_order_chunks(self) -> None:
		with self.assertRaises(urllib.error.HTTPError) as rejected:
			self.post_json("/api/files/start", {"name": "records.json"})
		self.assertEqual(rejected.exception.code, 400)
		rejected.exception.close()

		with self.post_json("/api/files/start", {"name": "records.ndjson"}) as response:
			file_id = json.loads(response.read().decode("utf-8"))["id"]
		with self.assertRaises(urllib.error.HTTPError) as offset_error:
			self.request(
				f"/api/files/{file_id}/chunk",
				method="POST",
				body=b'{}\n',
				headers={"Content-Type": "application/octet-stream", "X-File-Offset": "10"},
			)
		self.assertEqual(offset_error.exception.code, 400)
		offset_error.exception.close()


if __name__ == "__main__":
	unittest.main()
