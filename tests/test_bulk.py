from __future__ import annotations

import json
import unittest

from ndjson_to_es.bulk import parse_bulk_http


class BulkResponseTests(unittest.TestCase):
	def test_reads_status_and_error_for_each_document(self) -> None:
		body = json.dumps(
			{
				"errors": True,
				"items": [
					{"index": {"status": 201}},
					{
						"index": {
							"status": 429,
							"error": {"type": "es_rejected_execution_exception", "reason": "busy"},
						}
					},
				],
			}
		).encode("utf-8")

		response = parse_bulk_http(200, body, {"Retry-After": "2"})

		self.assertEqual(len(response.items), 2)
		self.assertTrue(response.items[0].ok)
		self.assertFalse(response.items[0].retryable)
		self.assertFalse(response.items[1].ok)
		self.assertTrue(response.items[1].retryable)
		self.assertEqual(response.items[1].status, 429)
		self.assertEqual(response.retry_after, 2.0)


if __name__ == "__main__":
	unittest.main()
