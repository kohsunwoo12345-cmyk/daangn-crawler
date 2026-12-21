"""
server.py — 당근마켓 크롤러 Web UI 백엔드 (Flask)
  · 지역(시도→구군→동) + 카테고리 선택
  · 010 번호 우선 추출
  · 엑셀(xlsx) / CSV / JSON / 전화번호 TXT 다운로드

P1 보안·확장성 보완 (2026-12-22)
  · 작업 상태를 프로세스 메모리 dict → SQLite 공유 저장소로 이전 (gunicorn 2 workers 호환)
  · /api/* 인증 토큰 가드 (DAANGN_API_TOKEN, fail-closed) + 세션 쿠키 발급
  · CORS 허용 출처 제한 (ALLOWED_ORIGINS)
"""

import os, sys, json, time, threading, uuid, re, csv, io, hmac, sqlite3
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from flask import Flask, Response, request, jsonify, send_from_directory
from flask_cors import CORS
import openpyxl
from openpyxl.styles import Font, PatternFill, Alignment, Border, Side
from openpyxl.utils import get_column_letter

_DIR = os.path.dirname(os.path.abspath(__file__))
if _DIR not in sys.path:
    sys.path.insert(0, _DIR)

from crawler import DaangnCrawler, CATEGORIES, BusinessInfo
from regions import REGIONS, get_region_slug

app = Flask(__name__, static_folder=os.path.join(_DIR, "static"))

# ── 설정 ─────────────────────────────────────────────────
DATA_DIR = os.environ.get("DAANGN_DATA_DIR", os.path.join(_DIR, "data"))
JOB_DB_PATH = os.environ.get("DAANGN_JOB_DB", os.path.join(DATA_DIR, "jobs.sqlite3"))
JOB_RETENTION_HOURS = int(os.environ.get("JOB_RETENTION_HOURS", "24"))
MAX_ACTIVE_JOBS = int(os.environ.get("MAX_ACTIVE_JOBS", "3"))
COOKIE_NAME = "daangn_api_token"


def _allowed_origins():
    """CORS 허용 출처. ALLOWED_ORIGINS 환경변수(쉼표 구분) + 기본값."""
    raw = os.environ.get("ALLOWED_ORIGINS", "").strip()
    origins = [o.strip().rstrip("/") for o in raw.split(",") if o.strip()]
    if not origins:
        origins = [
            "https://daangn-crawler.pages.dev",
            "http://localhost:7979",
            "http://127.0.0.1:7979",
        ]
    return origins


CORS(
    app,
    resources={r"/api/*": {
        "origins": _allowed_origins(),
        "methods": ["GET", "POST", "DELETE", "OPTIONS"],
        "allow_headers": ["Content-Type", "Authorization", "X-API-Token"],
    }},
    supports_credentials=False,
)


# ── 작업 저장소 (SQLite 공유 저장소) ─────────────────────
# gunicorn --workers 2 로 띄워도 모든 워커가 같은 파일을 본다.
# WAL + busy_timeout 으로 동시 쓰기를 견딘다.
def _now():
    return datetime.now().isoformat(timespec="seconds")


@contextmanager
def _db():
    os.makedirs(os.path.dirname(JOB_DB_PATH) or ".", exist_ok=True)
    conn = sqlite3.connect(JOB_DB_PATH, timeout=15)
    conn.row_factory = sqlite3.Row
    try:
        conn.execute("PRAGMA busy_timeout = 15000")
        conn.execute("PRAGMA journal_mode = WAL")
        yield conn
        conn.commit()
    finally:
        conn.close()


_SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS jobs (
  id TEXT PRIMARY KEY,
  status TEXT NOT NULL DEFAULT 'running',
  config TEXT NOT NULL DEFAULT '{}',
  started_at TEXT,
  finished_at TEXT,
  created_at TEXT NOT NULL DEFAULT (datetime('now'))
);
CREATE TABLE IF NOT EXISTS job_logs (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  job_id TEXT NOT NULL,
  msg TEXT NOT NULL,
  created_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_job_logs_job ON job_logs(job_id, id);
CREATE TABLE IF NOT EXISTS job_results (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  job_id TEXT NOT NULL,
  data TEXT NOT NULL,
  created_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_job_results_job ON job_results(job_id, id);
"""


def init_store():
    with _db() as conn:
        conn.executescript(_SCHEMA_SQL)


init_store()

_last_cleanup = 0.0


def cleanup_old_jobs(force=False):
    """보존 기간이 지난 작업·로그·결과(개인정보 포함)를 지운다."""
    global _last_cleanup
    now = time.time()
    if not force and now - _last_cleanup < 600:
        return
    _last_cleanup = now
    cutoff = (datetime.now(timezone.utc) - timedelta(hours=JOB_RETENTION_HOURS)).strftime("%Y-%m-%d %H:%M:%S")
    with _db() as conn:
        old_ids = [r["id"] for r in conn.execute("SELECT id FROM jobs WHERE created_at < ?", (cutoff,)).fetchall()]
        for jid_ in old_ids:
            conn.execute("DELETE FROM job_logs WHERE job_id = ?", (jid_,))
            conn.execute("DELETE FROM job_results WHERE job_id = ?", (jid_,))
            conn.execute("DELETE FROM jobs WHERE id = ?", (jid_,))


def active_job_count():
    with _db() as conn:
        row = conn.execute("SELECT COUNT(*) AS c FROM jobs WHERE status = 'running'").fetchone()
        return int(row["c"] if row else 0)


def _job_exists(conn, jid):
    return conn.execute("SELECT 1 FROM jobs WHERE id = ?", (jid,)).fetchone() is not None


def new_job(jid, cfg):
    cleanup_old_jobs()
    with _db() as conn:
        conn.execute(
            "INSERT INTO jobs (id, status, config, started_at) VALUES (?, 'running', ?, ?)",
            (jid, json.dumps(cfg or {}, ensure_ascii=False), _now()),
        )


def push_log(jid, msg):
    with _db() as conn:
        if _job_exists(conn, jid):
            conn.execute(
                "INSERT INTO job_logs (job_id, msg, created_at) VALUES (?, ?, ?)",
                (jid, str(msg), _now()),
            )


def push_result(jid, info: BusinessInfo):
    data = {
        "name": info.name,
        "phone_010": info.phone_010,
        "phone": info.phone,
        "safe_number": info.safe_number,
        "display_phone": info.display_phone,
        "category": info.category,
        "address": info.address,
        "region": info.region,
        "description": info.description,
        "url": info.url,
    }
    with _db() as conn:
        if _job_exists(conn, jid):
            conn.execute(
                "INSERT INTO job_results (job_id, data, created_at) VALUES (?, ?, ?)",
                (jid, json.dumps(data, ensure_ascii=False), _now()),
            )


def finish_job(jid, status="done"):
    with _db() as conn:
        conn.execute(
            "UPDATE jobs SET status = ?, finished_at = ? WHERE id = ?",
            (status, _now(), jid),
        )


def get_job(jid, with_items=True):
    with _db() as conn:
        row = conn.execute("SELECT * FROM jobs WHERE id = ?", (jid,)).fetchone()
        if not row:
            return None
        try:
            cfg = json.loads(row["config"] or "{}")
        except Exception:
            cfg = {}
        job = {
            "id": row["id"],
            "status": row["status"],
            "config": cfg,
            "logs": [],
            "results": [],
            "started_at": row["started_at"],
            "finished_at": row["finished_at"],
        }
        if with_items:
            job["logs"] = [
                r["msg"] for r in conn.execute(
                    "SELECT msg FROM job_logs WHERE job_id = ? ORDER BY id", (jid,)
                ).fetchall()
            ]
            job["results"] = [
                json.loads(r["data"]) for r in conn.execute(
                    "SELECT data FROM job_results WHERE job_id = ? ORDER BY id", (jid,)
                ).fetchall()
            ]
        return job


# ── 인증 토큰 가드 ───────────────────────────────────────
def _configured_token():
    return os.environ.get("DAANGN_API_TOKEN", "").strip()


def _supplied_token():
    t = (request.headers.get("X-API-Token") or "").strip()
    if not t:
        auth = request.headers.get("Authorization") or ""
        if auth.lower().startswith("bearer "):
            t = auth[7:].strip()
    if not t:
        t = (request.cookies.get(COOKIE_NAME) or "").strip()
    return t


def _token_matches(supplied, expected):
    if not supplied or not expected:
        return False
    return hmac.compare_digest(supplied.encode("utf-8"), expected.encode("utf-8"))


@app.before_request
def _guard_api():
    """모든 /api/* 는 DAANGN_API_TOKEN 인증을 요구한다 (health·auth 제외).
    토큰이 설정되지 않으면 fail-closed: 503 으로 API 를 잠근다."""
    path = request.path or ""
    if not path.startswith("/api/"):
        return None
    if request.method == "OPTIONS":
        return None
    if path == "/api/health":
        return None
    expected = _configured_token()
    if not expected:
        return jsonify({
            "error": "server_not_configured",
            "message": "DAANGN_API_TOKEN 환경변수가 설정되지 않아 API가 잠겨 있습니다.",
        }), 503
    if path == "/api/auth":
        return None
    if not _token_matches(_supplied_token(), expected):
        return jsonify({"error": "unauthorized", "message": "API 토큰이 필요합니다."}), 401
    return None


@app.route("/api/health")
def api_health():
    return jsonify({"ok": True, "auth_configured": bool(_configured_token()), "storage": "sqlite"})


@app.route("/api/auth", methods=["GET", "POST", "DELETE"])
def api_auth():
    expected = _configured_token()
    if request.method == "GET":
        return jsonify({
            "authenticated": _token_matches(_supplied_token(), expected),
            "auth_configured": bool(expected),
        })
    if request.method == "DELETE":
        resp = jsonify({"ok": True})
        resp.delete_cookie(COOKIE_NAME, path="/")
        return resp
    body = request.get_json(silent=True) or {}
    supplied = str(body.get("token") or "").strip()
    if not _token_matches(supplied, expected):
        return jsonify({"error": "unauthorized", "message": "토큰이 올바르지 않습니다."}), 401
    resp = jsonify({"ok": True})
    secure = request.is_secure or (request.headers.get("X-Forwarded-Proto", "").lower() == "https")
    resp.set_cookie(
        COOKIE_NAME, supplied, max_age=12 * 3600, httponly=True,
        samesite="Lax", secure=secure, path="/",
    )
    return resp


# ── 로그 핸들러 ─────────────────────────────────────────
import logging


class JobLogHandler(logging.Handler):
    def __init__(self, jid):
        super().__init__()
        self.jid = jid

    def emit(self, record):
        msg = self.format(record)
        if any(x in msg for x in ["werkzeug", "HTTP/1", "GET /", "POST /"]):
            return
        try:
            push_log(self.jid, msg)
        except Exception:
            pass


# ── 크롤링 스레드 ───────────────────────────────────────
def run_crawl(jid, cfg):
    logger = logging.getLogger("daangn_crawler")
    h = JobLogHandler(jid)
    h.setFormatter(logging.Formatter("%(asctime)s %(message)s", "%H:%M:%S"))
    logger.addHandler(h)
    try:
        region_slug = cfg.get("region_slug", "")
        category_code = cfg.get("category_code", "")
        keywords = cfg.get("keywords") or None
        use_proxy = cfg.get("use_proxy", False)
        max_n = int(cfg.get("max_n", 50))
        workers = int(cfg.get("workers", 4))
        only_010 = cfg.get("only_010", True)

        sido = cfg.get("sido", "")
        sigungu = cfg.get("sigungu", "")
        dong = cfg.get("dong", "")
        cat_name = cfg.get("category_name", "")

        push_log(jid, f"[시작] {sido} {sigungu} {dong} | 카테고리: {cat_name} | 010전용: {only_010}")

        crawler = DaangnCrawler(
            use_proxy=use_proxy, max_workers=workers,
            delay_min=1.0, delay_max=2.5,
            timeout=15, retry=3, only_010=only_010,
        )

        # 결과 실시간 push 훅
        _orig = crawler._fetch_detail

        def _hook(url):
            info = _orig(url)
            if info:
                push_result(jid, info)
            return info

        crawler._fetch_detail = _hook

        results = crawler.run(
            region_slug=region_slug,
            category_code=category_code,
            keywords=keywords,
            max_per_query=max_n,
            max_workers=workers,
        )
        push_log(jid, f"[완료] {len(results)}개 수집 완료")
        finish_job(jid, "done")
    except Exception as e:
        push_log(jid, f"[오류] {e}")
        finish_job(jid, "error")
    finally:
        logger.removeHandler(h)


# ── API ─────────────────────────────────────────────────

@app.route("/api/regions")
def api_regions():
    """시도 → 구군 → 동네 트리 반환"""
    result = {}
    for sido, gungu_map in REGIONS.items():
        result[sido] = {}
        for sigungu, dongs in gungu_map.items():
            result[sido][sigungu] = [{"name": n, "id": i, "slug": get_region_slug(n, i)} for n, i in dongs]
    return jsonify(result)


@app.route("/api/categories")
def api_categories():
    return jsonify([{"name": k, "code": v} for k, v in CATEGORIES.items()])


@app.route("/api/crawl", methods=["POST"])
def api_crawl():
    if active_job_count() >= MAX_ACTIVE_JOBS:
        return jsonify({
            "error": "too_many_jobs",
            "message": f"동시에 실행할 수 있는 크롤링 작업은 {MAX_ACTIVE_JOBS}개까지입니다. 잠시 후 다시 시도하세요.",
        }), 429
    data = request.get_json(silent=True) or {}
    # 입력 상한 — 과도한 수집 요청 제한
    try:
        data["max_n"] = max(1, min(int(data.get("max_n", 50)), 300))
    except (TypeError, ValueError):
        data["max_n"] = 50
    try:
        data["workers"] = max(1, min(int(data.get("workers", 4)), 8))
    except (TypeError, ValueError):
        data["workers"] = 4
    jid = str(uuid.uuid4())[:8]
    new_job(jid, data)
    threading.Thread(target=run_crawl, args=(jid, data), daemon=True).start()
    return jsonify({"job_id": jid})


@app.route("/api/job/<jid>")
def api_job(jid):
    job = get_job(jid)
    if not job:
        return jsonify({"error": "not found"}), 404
    return jsonify(job)


@app.route("/api/stream/<jid>")
def api_stream(jid):
    if not get_job(jid, with_items=False):
        return jsonify({"error": "not found"}), 404

    def generate():
        last_log_id, last_result_id = 0, 0
        while True:
            with _db() as conn:
                job_row = conn.execute("SELECT status FROM jobs WHERE id = ?", (jid,)).fetchone()
                if not job_row:
                    yield 'data: {"error":"not found"}\n\n'
                    break
                logs = conn.execute(
                    "SELECT id, msg FROM job_logs WHERE job_id = ? AND id > ? ORDER BY id",
                    (jid, last_log_id),
                ).fetchall()
                results = conn.execute(
                    "SELECT id, data FROM job_results WHERE job_id = ? AND id > ? ORDER BY id",
                    (jid, last_result_id),
                ).fetchall()
            for row in logs:
                last_log_id = row["id"]
                yield f'data: {json.dumps({"type": "log", "msg": row["msg"]}, ensure_ascii=False)}\n\n'
            for row in results:
                last_result_id = row["id"]
                yield f'data: {json.dumps({"type": "result", "data": json.loads(row["data"])}, ensure_ascii=False)}\n\n'
            status = job_row["status"]
            if status in ("done", "error"):
                # 종료 직전에 쓰인 로그·결과가 남아 있을 수 있어 한 번 더 비운다
                with _db() as conn:
                    tail_logs = conn.execute(
                        "SELECT id, msg FROM job_logs WHERE job_id = ? AND id > ? ORDER BY id",
                        (jid, last_log_id),
                    ).fetchall()
                    tail_results = conn.execute(
                        "SELECT id, data FROM job_results WHERE job_id = ? AND id > ? ORDER BY id",
                        (jid, last_result_id),
                    ).fetchall()
                for row in tail_logs:
                    last_log_id = row["id"]
                    yield f'data: {json.dumps({"type": "log", "msg": row["msg"]}, ensure_ascii=False)}\n\n'
                for row in tail_results:
                    last_result_id = row["id"]
                    yield f'data: {json.dumps({"type": "result", "data": json.loads(row["data"])}, ensure_ascii=False)}\n\n'
                with _db() as conn:
                    total_cnt = conn.execute(
                        "SELECT COUNT(*) AS c FROM job_results WHERE job_id = ?", (jid,)
                    ).fetchone()["c"]
                yield f'data: {json.dumps({"type": "done", "status": status, "total": total_cnt}, ensure_ascii=False)}\n\n'
                break
            time.sleep(0.4)

    return Response(generate(), mimetype="text/event-stream",
                    headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"})


# ── 엑셀 다운로드 ────────────────────────────────────────
@app.route("/api/download/<jid>/xlsx")
def download_xlsx(jid):
    job = get_job(jid)
    if not job:
        return "not found", 404

    wb = openpyxl.Workbook()
    ws = wb.active
    ws.title = "당근마켓 동네업체"

    # 헤더 스타일
    orange = "FFFF6F0F"
    white = "FFFFFFFF"
    gray_bg = "FFF5F5F5"
    hdr_font = Font(name="맑은 고딕", bold=True, color=white, size=11)
    hdr_fill = PatternFill("solid", fgColor=orange)
    hdr_align = Alignment(horizontal="center", vertical="center")

    thin = Side(style="thin", color="FFDDDDDD")
    cell_border = Border(left=thin, right=thin, top=thin, bottom=thin)

    headers = ["No", "업체명", "010번호", "전화번호(전체)", "안심번호", "카테고리", "지역", "주소", "당근마켓 URL"]
    col_widths = [5, 22, 16, 18, 18, 14, 20, 40, 50]

    ws.row_dimensions[1].height = 28
    for ci, (h, w) in enumerate(zip(headers, col_widths), 1):
        cell = ws.cell(row=1, column=ci, value=h)
        cell.font = hdr_font
        cell.fill = hdr_fill
        cell.alignment = hdr_align
        cell.border = cell_border
        ws.column_dimensions[get_column_letter(ci)].width = w

    # 데이터 행
    data_font = Font(name="맑은 고딕", size=10)
    phone_font = Font(name="Courier New", size=10, bold=True, color="FFE55C00")
    center_align = Alignment(horizontal="center", vertical="center")
    left_align = Alignment(horizontal="left", vertical="center", wrap_text=True)

    for ri, r in enumerate(job["results"], 2):
        ws.row_dimensions[ri].height = 20
        row_fill = PatternFill("solid", fgColor=gray_bg) if ri % 2 == 0 else PatternFill("solid", fgColor="FFFFFFFF")

        values = [
            ri - 1,
            r.get("name", ""),
            r.get("phone_010", ""),
            r.get("phone", ""),
            r.get("safe_number", ""),
            r.get("category", ""),
            r.get("region", ""),
            r.get("address", ""),
            r.get("url", ""),
        ]
        for ci, val in enumerate(values, 1):
            cell = ws.cell(row=ri, column=ci, value=val)
            cell.fill = row_fill
            cell.border = cell_border
            if ci in (3, 4, 5):   # 번호 열
                cell.font = phone_font
                cell.alignment = center_align
            elif ci == 1:
                cell.font = Font(name="맑은 고딕", size=10, color="FF999999")
                cell.alignment = center_align
            else:
                cell.font = data_font
                cell.alignment = left_align

    # 자동 필터
    ws.auto_filter.ref = f"A1:{get_column_letter(len(headers))}1"
    ws.freeze_panes = "A2"

    out = io.BytesIO()
    wb.save(out)
    out.seek(0)
    ts = datetime.now().strftime("%Y%m%d_%H%M%S")
    return Response(out.read(),
                    mimetype="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
                    headers={"Content-Disposition": f"attachment; filename=daangn_{ts}.xlsx"})


# CSV
@app.route("/api/download/<jid>/csv")
def download_csv(jid):
    job = get_job(jid)
    if not job:
        return "not found", 404
    si = io.StringIO()
    si.write("\ufeff")
    w = csv.DictWriter(si, fieldnames=["업체명", "010번호", "전화번호", "안심번호", "카테고리", "지역", "주소", "URL"])
    w.writeheader()
    for r in job["results"]:
        w.writerow({
            "업체명": r.get("name", ""), "010번호": r.get("phone_010", ""), "전화번호": r.get("phone", ""),
            "안심번호": r.get("safe_number", ""), "카테고리": r.get("category", ""),
            "지역": r.get("region", ""), "주소": r.get("address", ""), "URL": r.get("url", ""),
        })
    ts = datetime.now().strftime("%Y%m%d_%H%M%S")
    return Response(si.getvalue(), mimetype="text/csv; charset=utf-8-sig",
                    headers={"Content-Disposition": f"attachment; filename=daangn_{ts}.csv"})


# 전화번호 TXT
@app.route("/api/download/<jid>/phones")
def download_phones(jid):
    job = get_job(jid)
    if not job:
        return "not found", 404
    phones = sorted({r.get("phone_010", "") for r in job["results"] if r.get("phone_010")})
    ts = datetime.now().strftime("%Y%m%d_%H%M%S")
    return Response("\n".join(phones), mimetype="text/plain; charset=utf-8",
                    headers={"Content-Disposition": f"attachment; filename=daangn_010_{ts}.txt"})


# SPA
@app.route("/", defaults={"path": ""})
@app.route("/<path:path>")
def serve(path):
    sd = os.path.join(_DIR, "static")
    if path and os.path.exists(os.path.join(sd, path)):
        return send_from_directory(sd, path)
    return send_from_directory(sd, "index.html")


if __name__ == "__main__":
    port = int(os.environ.get("PORT", 7979))
    print("\n" + "=" * 52)
    print("  🥕 당근마켓 동네업체 크롤러 - Web UI")
    print(f"  http://0.0.0.0:{port}")
    print("=" * 52 + "\n")
    app.run(host="0.0.0.0", port=port, debug=False, threaded=True)
