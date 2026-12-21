"""P1 검증 — daangn-crawler server.py
실행: python3 -m unittest discover -s tests -v
검증 범위:
  1) /api/* 인증 토큰 가드 (401 / 503 fail-closed / 헤더·Bearer·쿠키)
  2) /api/auth 세션 쿠키 발급·로그아웃
  3) CORS 허용 출처 제한
  4) SQLite 작업 저장소 — 다른 프로세스(워커)에서도 작업 조회·스트림·다운로드 가능
  5) 동시 작업 상한 · 입력 상한
  6) 보존기간 지난 작업 자동 삭제
"""
import io
import json
import os
import subprocess
import sys
import tempfile
import time
import unittest
from unittest import mock

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
TMP = tempfile.mkdtemp(prefix="daangn-p1-")
os.environ["DAANGN_DATA_DIR"] = TMP
os.environ["DAANGN_JOB_DB"] = os.path.join(TMP, "jobs.sqlite3")
os.environ["DAANGN_API_TOKEN"] = "test-token-0123456789abcdef"
os.environ["ALLOWED_ORIGINS"] = "https://daangn-crawler.pages.dev"
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)

import server  # noqa: E402
from crawler import BusinessInfo  # noqa: E402

TOKEN = os.environ["DAANGN_API_TOKEN"]
AUTH = {"X-API-Token": TOKEN}


class P1ServerTests(unittest.TestCase):
    def setUp(self):
        self.client = server.app.test_client()
        server.init_store()
        with server._db() as conn:
            conn.execute("DELETE FROM job_logs")
            conn.execute("DELETE FROM job_results")
            conn.execute("DELETE FROM jobs")
        server._last_cleanup = 0.0

    # ── 1. 인증 토큰 가드 ───────────────────────────────
    def test_health_is_public_and_hides_secret(self):
        r = self.client.get("/api/health")
        self.assertEqual(r.status_code, 200)
        body = r.get_json()
        self.assertTrue(body["ok"])
        self.assertTrue(body["auth_configured"])
        self.assertNotIn(TOKEN, json.dumps(body))

    def test_api_requires_token(self):
        for path in ("/api/regions", "/api/categories", "/api/job/abc", "/api/auth-does-not-exist"):
            r = self.client.get(path)
            self.assertEqual(r.status_code, 401, path)
        r = self.client.post("/api/crawl", json={"sido": "서울"})
        self.assertEqual(r.status_code, 401)

    def test_token_header_and_bearer(self):
        r = self.client.get("/api/regions", headers={"X-API-Token": TOKEN})
        self.assertEqual(r.status_code, 200)
        r = self.client.get("/api/regions", headers={"Authorization": f"Bearer {TOKEN}"})
        self.assertEqual(r.status_code, 200)
        r = self.client.get("/api/regions", headers={"X-API-Token": "wrong"})
        self.assertEqual(r.status_code, 401)

    def test_fail_closed_when_token_not_configured(self):
        with mock.patch.dict(os.environ, {"DAANGN_API_TOKEN": ""}):
            r = self.client.get("/api/regions", headers=AUTH)
            self.assertEqual(r.status_code, 503)
            r = self.client.get("/api/health")
            self.assertEqual(r.status_code, 200)
            self.assertFalse(r.get_json()["auth_configured"])

    # ── 2. /api/auth 쿠키 세션 ───────────────────────────
    def test_auth_cookie_flow(self):
        r = self.client.get("/api/auth")
        self.assertFalse(r.get_json()["authenticated"])

        r = self.client.post("/api/auth", json={"token": "bad"})
        self.assertEqual(r.status_code, 401)
        r = self.client.post("/api/auth", json={"token": TOKEN})
        self.assertEqual(r.status_code, 200)
        set_cookie = r.headers.get("Set-Cookie", "")
        self.assertIn("daangn_api_token=", set_cookie)
        self.assertIn("HttpOnly", set_cookie)
        self.assertIn("SameSite=Lax", set_cookie)

        # 쿠키만으로 API 통과 (같은 출처 UI 흐름)
        r = self.client.get("/api/regions")
        self.assertEqual(r.status_code, 200)
        r = self.client.get("/api/auth")
        self.assertTrue(r.get_json()["authenticated"])

        r = self.client.delete("/api/auth")
        self.assertEqual(r.status_code, 200)
        r = self.client.get("/api/regions")
        self.assertEqual(r.status_code, 401)

    # ── 3. CORS 제한 ────────────────────────────────────
    def test_cors_only_allows_configured_origin(self):
        r = self.client.get("/api/regions", headers={**AUTH, "Origin": "https://daangn-crawler.pages.dev"})
        self.assertEqual(r.headers.get("Access-Control-Allow-Origin"), "https://daangn-crawler.pages.dev")
        r = self.client.get("/api/regions", headers={**AUTH, "Origin": "https://evil.example"})
        self.assertNotEqual(r.headers.get("Access-Control-Allow-Origin"), "https://evil.example")
        self.assertIsNone(r.headers.get("Access-Control-Allow-Origin"))

    # ── 4. SQLite 공유 작업 저장소 (2 workers) ──────────
    def _seed_job(self, jid="job1", status="done"):
        server.new_job(jid, {"sido": "서울", "max_n": 10})
        server.push_log(jid, "[시작] 테스트")
        info = BusinessInfo(
            name="테스트 업체", phone="010-1111-2222",
            safe_number="", address="서울 어딘가", region="서울",
            category="음식점", description="", url="https://example.com/1",
        )
        server.push_result(jid, info)
        if status:
            server.finish_job(jid, status)

    def test_job_visible_from_another_process(self):
        self._seed_job("shared1", "done")
        code = (
            "import sys, json; sys.path.insert(0, %r); import os; "
            "os.environ['DAANGN_JOB_DB']=%r; import server; "
            "print(json.dumps(server.get_job('shared1'), ensure_ascii=False))"
        ) % (ROOT, os.environ["DAANGN_JOB_DB"])
        out = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True, check=True)
        job = json.loads(out.stdout.strip())
        self.assertEqual(job["status"], "done")
        self.assertEqual(job["logs"], ["[시작] 테스트"])
        self.assertEqual(job["results"][0]["name"], "테스트 업체")
        self.assertEqual(job["results"][0]["phone_010"], "010-1111-2222")

    def test_job_api_and_sse_and_downloads(self):
        self._seed_job("job2", "done")
        r = self.client.get("/api/job/job2", headers=AUTH)
        self.assertEqual(r.status_code, 200)
        self.assertEqual(r.get_json()["results"][0]["name"], "테스트 업체")

        r = self.client.get("/api/stream/job2", headers=AUTH, buffered=True)
        self.assertEqual(r.status_code, 200)
        text = r.get_data(as_text=True)
        self.assertIn('"type": "log"', text)
        self.assertIn('"type": "result"', text)
        self.assertIn('"type": "done"', text)
        self.assertIn('"total": 1', text)

        r = self.client.get("/api/download/job2/xlsx", headers=AUTH)
        self.assertEqual(r.status_code, 200)
        self.assertIn("spreadsheetml", r.headers["Content-Type"])
        self.assertGreater(len(r.data), 1000)

        r = self.client.get("/api/download/job2/csv", headers=AUTH)
        self.assertEqual(r.status_code, 200)
        self.assertIn("테스트 업체", r.get_data(as_text=True))

        r = self.client.get("/api/download/job2/phones", headers=AUTH)
        self.assertEqual(r.status_code, 200)
        self.assertEqual(r.get_data(as_text=True).strip(), "010-1111-2222")

    def test_job_not_found(self):
        r = self.client.get("/api/job/missing", headers=AUTH)
        self.assertEqual(r.status_code, 404)
        r = self.client.get("/api/stream/missing", headers=AUTH)
        self.assertEqual(r.status_code, 404)
        r = self.client.get("/api/download/missing/csv", headers=AUTH)
        self.assertEqual(r.status_code, 404)

    # ── 5. 상한 ────────────────────────────────────────
    def test_active_job_cap(self):
        for i in range(server.MAX_ACTIVE_JOBS):
            server.new_job(f"run{i}", {"sido": "서울"})
        r = self.client.post("/api/crawl", headers=AUTH, json={"sido": "서울"})
        self.assertEqual(r.status_code, 429)
        self.assertEqual(r.get_json()["error"], "too_many_jobs")

    def test_crawl_input_caps(self):
        with mock.patch.object(server.threading, "Thread") as th:
            r = self.client.post("/api/crawl", headers=AUTH, json={"max_n": 99999, "workers": 999})
            self.assertEqual(r.status_code, 200)
            jid = r.get_json()["job_id"]
            job = server.get_job(jid)
            self.assertEqual(job["config"]["max_n"], 300)
            self.assertEqual(job["config"]["workers"], 8)
            th.assert_called_once()

    # ── 6. 보존기간 자동 삭제 ────────────────────────────
    def test_old_jobs_cleanup(self):
        self._seed_job("old1", "done")
        with server._db() as conn:
            conn.execute("UPDATE jobs SET created_at = datetime('now', '-48 hours') WHERE id = 'old1'")
        server.cleanup_old_jobs(force=True)
        self.assertIsNone(server.get_job("old1"))
        with server._db() as conn:
            self.assertEqual(conn.execute("SELECT COUNT(*) FROM job_logs WHERE job_id='old1'").fetchone()[0], 0)
            self.assertEqual(conn.execute("SELECT COUNT(*) FROM job_results WHERE job_id='old1'").fetchone()[0], 0)


if __name__ == "__main__":
    unittest.main(verbosity=2)
