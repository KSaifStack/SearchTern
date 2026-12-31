"""Rate-limit response and Data API header checks."""
import os
import sys
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).parent))
os.environ.setdefault("API_KEY", "test-only")

from fastapi.testclient import TestClient

import api


class _FakeRepo:
    def job(self, job_id):
        if job_id == 42:
            return {"id": 42, "company": "Acme", "role": "SWE Intern", "location": "NYC"}
        return None


class DataApiLimitsTests(unittest.TestCase):
    def setUp(self):
        self.client = TestClient(api.app)

    def test_job_detail_sets_data_api_header(self):
        with patch.object(api.limiter, "enabled", False), patch.object(
            api.catalog_repo, "repo", return_value=_FakeRepo()
        ):
            res = self.client.get("/jobs/42")
        self.assertEqual(res.status_code, 200)
        self.assertEqual(res.headers.get("X-Data-API"), "https://searchtern.net/api")

    def test_rate_limit_handler_points_to_data_api(self):
        resp = api._rate_limit_handler(None, SimpleNamespace())
        self.assertEqual(resp.status_code, 429)
        self.assertEqual(resp.headers.get("Retry-After"), "60")
        self.assertEqual(resp.headers.get("X-Data-API"), "https://searchtern.net/api")
        self.assertIn(b"https://searchtern.net/api", resp.body)
        self.assertIn(b"support@searchtern.net", resp.body)


if __name__ == "__main__":
    unittest.main()
