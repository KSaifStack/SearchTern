"""Rate-limit, real-IP, and anti-scraping guard checks."""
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

    def dataset(self):
        return {
            "raw": b'{"fields":["id"],"rows":[[42]],"count":1}',
            "gzip": b"",
            "etag": '"abc"',
            "version": "abc",
            "count": 1,
            "generation": "gen-1",
        }

    def by_company(self, name):
        return [{"id": 42, "company": name}]


class DataApiLimitsTests(unittest.TestCase):
    def setUp(self):
        self.client = TestClient(api.app)

    def test_job_detail_sets_data_api_header(self):
        with patch.object(api.limiter, "enabled", False), patch.object(
            api.catalog_repo, "repo", return_value=_FakeRepo()
        ):
            res = self.client.get("/jobs/42", headers={"Origin": "https://searchtern.net"})
        self.assertEqual(res.status_code, 200)
        self.assertEqual(res.headers.get("X-Data-API"), "https://searchtern.net/api")

    def test_blocks_direct_dataset_without_browser_origin(self):
        with patch.object(api.limiter, "enabled", False), patch.object(
            api.catalog_repo, "repo", return_value=_FakeRepo()
        ):
            res = self.client.get(
                "/dataset",
                headers={"User-Agent": "Mozilla/5.0 Chrome/159.0.0.0", "Accept-Language": "en-US"},
            )
        self.assertEqual(res.status_code, 403)
        self.assertEqual(res.headers.get("X-Data-API"), "https://searchtern.net/api")
        self.assertEqual(res.headers.get("Cache-Control"), "no-store")
        self.assertIn("https://searchtern.net/api", res.json()["detail"])

    def test_blocks_spoofed_api_key_and_evil_origin(self):
        with patch.object(api.limiter, "enabled", False), patch.object(
            api.catalog_repo, "repo", return_value=_FakeRepo()
        ):
            res = self.client.get(
                "/dataset",
                headers={
                    "User-Agent": "Mozilla/5.0 Chrome/159.0.0.0",
                    "Accept-Language": "en-US",
                    "Origin": "https://evil.example",
                    "X-API-Key": "bogus-key",
                },
            )
        self.assertEqual(res.status_code, 403)

    def test_blocks_zh_cn_and_headless_ua(self):
        with patch.object(api.limiter, "enabled", False), patch.object(
            api.catalog_repo, "repo", return_value=_FakeRepo()
        ):
            r_zh_direct = self.client.get(
                "/jobs/42",
                headers={
                    "Accept-Language": "zh-CN,zh;q=0.9",
                    "User-Agent": "Mozilla/5.0 Chrome/159.0.0.0",
                },
            )
            r_zh_site = self.client.get(
                "/jobs/42",
                headers={
                    "Origin": "https://searchtern.net",
                    "Accept-Language": "zh-CN,zh;q=0.9",
                    "User-Agent": "Mozilla/5.0 Chrome/159.0.0.0",
                },
            )
            r_hl = self.client.get(
                "/company?name=Acme",
                headers={
                    "Origin": "https://searchtern.net",
                    "Accept-Language": "en-US",
                    "User-Agent": "Mozilla/5.0 HeadlessChrome/157.0.0.0",
                },
            )
        self.assertEqual(r_zh_direct.status_code, 403)
        # Real zh-CN visitors on the site keep working.
        self.assertEqual(r_zh_site.status_code, 200)
        self.assertEqual(r_hl.status_code, 403)

    def test_allows_same_site_browser_and_server_data_api_key(self):
        with patch.object(api.limiter, "enabled", False), patch.object(
            api.catalog_repo, "repo", return_value=_FakeRepo()
        ), patch.object(api, "DATA_API_KEYS", frozenset({"paid-data-key-1"})):
            r_sfs = self.client.get(
                "/dataset",
                headers={
                    "Sec-Fetch-Site": "same-site",
                    "Accept-Language": "en-IN,en;q=0.9",
                    "User-Agent": "Mozilla/5.0 Chrome/159.0.0.0",
                },
            )
            r_public_key = self.client.get(
                "/dataset",
                headers={"X-API-Key": api.API_KEY, "User-Agent": "curl/8.5.0"},
            )
            r_data_key = self.client.get(
                "/dataset",
                headers={"X-API-Key": "paid-data-key-1", "User-Agent": "curl/8.5.0"},
            )
        self.assertEqual(r_sfs.status_code, 200)
        # Public bundle VITE_API_KEY must NEVER bypass anti-scraping guards.
        self.assertEqual(r_public_key.status_code, 403)
        self.assertEqual(r_data_key.status_code, 200)

    def test_data_token_binding_and_enforcement(self):
        headers = {
            "Origin": "https://searchtern.net",
            "User-Agent": "Mozilla/5.0 Chrome/159.0.0.0",
            "Accept-Language": "en-US",
            "CF-Connecting-IP": "198.51.100.10",
        }
        with patch.object(api.limiter, "enabled", False), patch.object(
            api.catalog_repo, "repo", return_value=_FakeRepo()
        ), patch.object(api, "REQUIRE_DATA_TOKEN", True):
            r_tok = self.client.get("/data-token", headers=headers)
            self.assertEqual(r_tok.status_code, 200)
            tok = r_tok.json()["token"]

            self.assertEqual(self.client.get("/dataset", headers=headers).status_code, 403)
            self.assertEqual(
                self.client.get("/dataset", headers={**headers, "X-Data-Token": tok}).status_code, 200
            )
            self.assertEqual(
                self.client.get("/dataset", headers={**headers, "X-Data-Token": tok + "x"}).status_code, 403
            )
            self.assertEqual(
                self.client.get(
                    "/dataset",
                    headers={**headers, "CF-Connecting-IP": "203.0.113.99", "X-Data-Token": tok},
                ).status_code,
                403,
            )
            self.assertEqual(
                self.client.get(
                    "/dataset",
                    headers={**headers, "User-Agent": "Mozilla/5.0 Firefox/160.0", "X-Data-Token": tok},
                ).status_code,
                403,
            )

    def test_allows_og_proxy_secret_when_configured(self):
        with patch.object(api.limiter, "enabled", False), patch.object(
            api.catalog_repo, "repo", return_value=_FakeRepo()
        ), patch.object(api, "OG_PROXY_SECRET", "og-secret-123"):
            r_no_sec = self.client.get("/jobs/42", headers={"User-Agent": "Vercel Edge Functions"})
            r_sec = self.client.get(
                "/jobs/42",
                headers={"User-Agent": "Vercel Edge Functions", "X-OG-Secret": "og-secret-123"},
            )
        self.assertEqual(r_no_sec.status_code, 403)
        self.assertEqual(r_sec.status_code, 200)

    def test_client_ip_prefers_valid_cf_connecting_ip(self):
        req = SimpleNamespace(
            headers={"CF-Connecting-IP": "198.51.100.42", "X-Forwarded-For": "203.0.113.9, 10.0.0.1"},
            client=SimpleNamespace(host="10.0.0.1"),
        )
        self.assertEqual(api._client_ip(req), "198.51.100.42")
        bad = SimpleNamespace(
            headers={"CF-Connecting-IP": "not-an-ip", "X-Forwarded-For": "203.0.113.9, 10.0.0.1"},
            client=SimpleNamespace(host="10.0.0.1"),
        )
        self.assertEqual(api._client_ip(bad), "203.0.113.9")

    def test_rate_limit_handler_points_to_data_api(self):
        resp = api._rate_limit_handler(None, SimpleNamespace())
        self.assertEqual(resp.status_code, 429)
        self.assertEqual(resp.headers.get("Retry-After"), "60")
        self.assertEqual(resp.headers.get("X-Data-API"), "https://searchtern.net/api")
        self.assertIn(b"https://searchtern.net/api", resp.body)
        self.assertIn(b"support@searchtern.net", resp.body)


if __name__ == "__main__":
    unittest.main()
