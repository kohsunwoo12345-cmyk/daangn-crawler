#!/usr/bin/env python3
"""D1 마이그레이션 원장(schema_migrations) 표준 러너 — 13개 저장소 공통

  사용 (저장소 루트):
    python3 scripts/d1/d1_migrate.py --db webapp-production --migrations-dir migrations            # 계획(dry-run)
    python3 scripts/d1/d1_migrate.py --db webapp-production --migrations-dir migrations --apply     # 적용 + 원장 기록
    python3 scripts/d1/d1_migrate.py --db webapp-production --migrations-dir migrations --status    # 현황
    python3 scripts/d1/d1_migrate.py --db webapp-production --migrations-dir migrations --baseline  # 기존 DB 원장 등록만

  옵션:
    --db <name>            D1 database_name (필수)
    --migrations-dir <dir> 기본 migrations
    --pattern <glob>       기본 *.sql
    --apply                실제 적용 (없으면 dry-run 계획만)
    --local                로컬 D1 (--remote 대신)
    --status               원장 현황만 출력
    --baseline             SQL 을 실행하지 않고 모든 마이그레이션을 적용된 것으로 원장에 기록
                           (이미 운영 DB 에 스키마가 있는 저장소에 원장을 처음 도입할 때)
    --allow-destructive    DROP TABLE / DELETE FROM (WHERE 없는) 포함 파일 허용
    --allow-modified       이미 적용된 파일 내용 변경(checksum 불일치) 허용
    --wrangler-cmd <cmd>   기본 "npx wrangler"

  원장 테이블 DDL: schema_migrations.sql (d1_backup.sh 와 같은 폴더)
"""
import argparse
import hashlib
import json
import os
import re
import shlex
import subprocess
import sys
import tempfile
import time
from pathlib import Path

LEDGER_DDL = """CREATE TABLE IF NOT EXISTS schema_migrations (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  version TEXT NOT NULL UNIQUE,
  name TEXT NOT NULL,
  checksum TEXT NOT NULL,
  applied_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
  applied_by TEXT,
  execution_ms INTEGER
);
CREATE INDEX IF NOT EXISTS idx_schema_migrations_applied_at ON schema_migrations(applied_at);
"""

DESTRUCTIVE_RE = re.compile(r"\bDROP\s+TABLE\b", re.I)
DELETE_NO_WHERE_RE = re.compile(r"\bDELETE\s+FROM\s+[\w\"`.]+\s*;", re.I)


def sha256_file(p: Path) -> str:
    return hashlib.sha256(p.read_bytes()).hexdigest()


def sql_lit(v: str) -> str:
    return "'" + str(v).replace("'", "''") + "'"


class Wrangler:
    def __init__(self, cmd: str, db: str, local: bool):
        self.base = shlex.split(cmd)
        self.db = db
        self.flag = "--local" if local else "--remote"

    def run(self, extra, capture=True):
        argv = self.base + extra
        return subprocess.run(argv, capture_output=capture, text=True)

    def query_json(self, sql: str):
        with tempfile.NamedTemporaryFile("w", suffix=".sql", delete=False, encoding="utf-8") as f:
            f.write(sql)
            tmp = f.name
        try:
            r = self.run(["d1", "execute", self.db, self.flag, "--json", f"--file={tmp}"])
            if r.returncode != 0:
                raise RuntimeError((r.stderr or r.stdout).strip()[:800])
            out = r.stdout.strip()
            # wrangler 는 JSON 앞에 안내문을 섞어 출력할 수 있다 → 첫 '[' 부터 파싱
            i = out.find("[")
            data = json.loads(out[i:]) if i >= 0 else []
            if isinstance(data, list) and data and isinstance(data[0], dict):
                return data[0].get("results", [])
            return []
        finally:
            os.unlink(tmp)

    def execute_sql(self, sql: str, label="sql"):
        with tempfile.NamedTemporaryFile("w", suffix=".sql", delete=False, encoding="utf-8") as f:
            f.write(sql)
            tmp = f.name
        try:
            r = self.run(["d1", "execute", self.db, self.flag, f"--file={tmp}"])
            if r.returncode != 0:
                raise RuntimeError(f"[{label}] {(r.stderr or r.stdout).strip()[:1200]}")
            return r.stdout
        finally:
            os.unlink(tmp)

    def execute_file(self, path: Path):
        r = self.run(["d1", "execute", self.db, self.flag, f"--file={str(path)}"])
        if r.returncode != 0:
            raise RuntimeError(f"[{path.name}] {(r.stderr or r.stdout).strip()[:1200]}")
        return r.stdout


def ensure_ledger(w: Wrangler):
    w.execute_sql(LEDGER_DDL, "schema_migrations DDL")


def read_ledger(w: Wrangler):
    try:
        rows = w.query_json("SELECT version, name, checksum, applied_at, applied_by, execution_ms FROM schema_migrations ORDER BY version;")
        return {r["version"]: r for r in rows}
    except Exception as e:  # noqa: BLE001
        if "no such table" in str(e).lower():
            return {}
        raise


def sort_key(p: Path):
    m = re.match(r"^(\d+)", p.stem)
    return (0, int(m.group(1)), p.name) if m else (1, 0, p.name)


def list_migrations(d: Path, pattern: str):
    files = sorted([p for p in d.glob(pattern) if p.is_file()], key=sort_key)
    return files


def print_plan(files, ledger):
    print(f"{'version':48} {'상태':10} {'sha256':12} destructive")
    print("-" * 90)
    for p in files:
        ck = sha256_file(p)
        row = ledger.get(p.stem)
        if not row:
            st = "PENDING"
        else:
            st = "applied" if row.get("checksum") == ck else "MODIFIED"
        txt = p.read_text(encoding="utf-8", errors="ignore")
        flags = []
        if DESTRUCTIVE_RE.search(txt):
            flags.append("DROP_TABLE")
        if DELETE_NO_WHERE_RE.search(txt):
            flags.append("DELETE_NO_WHERE")
        print(f"{p.stem:48} {st:10} {ck[:12]:12} {' '.join(flags)}")


def main():
    ap = argparse.ArgumentParser(description="D1 마이그레이션 원장 표준 러너")
    ap.add_argument("--db", required=True)
    ap.add_argument("--migrations-dir", default="migrations")
    ap.add_argument("--pattern", default="*.sql")
    ap.add_argument("--apply", action="store_true")
    ap.add_argument("--local", action="store_true")
    ap.add_argument("--status", action="store_true")
    ap.add_argument("--baseline", action="store_true")
    ap.add_argument("--allow-destructive", action="store_true")
    ap.add_argument("--allow-modified", action="store_true")
    ap.add_argument("--wrangler-cmd", default=os.environ.get("WRANGLER_CMD", "npx wrangler"))
    args = ap.parse_args()

    mdir = Path(args.migrations_dir)
    if not mdir.is_dir():
        print(f"ERROR: migrations 디렉터리가 없습니다: {mdir}")
        return 2
    files = list_migrations(mdir, args.pattern)
    if not files:
        print(f"ERROR: {mdir}/{args.pattern} 파일이 없습니다.")
        return 2

    w = Wrangler(args.wrangler_cmd, args.db, args.local)
    mode = "local" if args.local else "remote"
    print(f"▶ D1 마이그레이션 [{mode}] db={args.db} dir={mdir} files={len(files)}")

    ledger = read_ledger(w)
    if args.status:
        print_plan(files, ledger)
        pending = sum(1 for p in files if p.stem not in ledger)
        print(f"\n원장 기록 {len(ledger)}건 · 대기(pending) {pending}건")
        return 0

    # 원장에 없는데 ago... 그냥 print plan
    print_plan(files, ledger)
    pending = [p for p in files if p.stem not in ledger]
    modified = [p for p in files if p.stem in ledger and ledger[p.stem].get("checksum") != sha256_file(p)]

    if modified and not args.allow_modified:
        print("\nERROR: 이미 적용된 마이그레이션 파일이 변경되었습니다(checksum 불일치):")
        for p in modified:
            print(f"  - {p}  (ledger {ledger[p.stem].get('checksum','')[:12]}… ≠ now {sha256_file(p)[:12]}…)")
        print("  → 파일을 되돌리거나 --allow-modified 로 명시 허용하세요(운영 DB 와 파일이 다를 수 있음).")
        return 1

    if args.baseline:
        ensure_ledger(w)
        who = os.environ.get("USER") or os.environ.get("GITHUB_ACTOR") or "baseline"
        for p in files:
            if p.stem in ledger:
                continue
            ck = sha256_file(p)
            w.execute_sql(
                "INSERT OR IGNORE INTO schema_migrations (version, name, checksum, applied_at, applied_by, execution_ms) "
                f"VALUES ({sql_lit(p.stem)}, {sql_lit(p.name)}, {sql_lit(ck)}, CURRENT_TIMESTAMP, {sql_lit('baseline:'+who)}, NULL);",
                f"baseline {p.name}",
            )
        print(f"\n✅ baseline 완료 — {len(files)}개 마이그레이션을 실행 없이 원장에 등록했습니다.")
        return 0

    if not args.apply:
        print(f"\n(dry-run) 대기 {len(pending)}건. 적용하려면 --apply 를 붙이세요.")
        return 0

    if not pending:
        print("\n✅ 적용할 대기 마이그레이션이 없습니다.")
        return 0

    ensure_ledger(w)
    who = os.environ.get("USER") or os.environ.get("GITHUB_ACTOR") or "cli"
    failures = 0
    for p in pending:
        txt = p.read_text(encoding="utf-8", errors="ignore")
        if (DESTRUCTIVE_RE.search(txt) or DELETE_NO_WHERE_RE.search(txt)) and not args.allow_destructive:
            print(f"\n⛔ 중단: {p.name} 에 DROP TABLE / 조건 없는 DELETE 가 있습니다. --allow-destructive 로만 실행하세요.")
            failures += 1
            break
        print(f"\n▶ 적용: {p.name}")
        t0 = time.time()
        try:
            w.execute_file(p)
            ms = int((time.time() - t0) * 1000)
            ck = sha256_file(p)
            w.execute_sql(
                "INSERT INTO schema_migrations (version, name, checksum, applied_at, applied_by, execution_ms) "
                f"VALUES ({sql_lit(p.stem)}, {sql_lit(p.name)}, {sql_lit(ck)}, CURRENT_TIMESTAMP, {sql_lit(who)}, {ms});",
                f"ledger {p.name}",
            )
            print(f"  ✅ 완료 ({ms}ms) — 원장 기록")
        except Exception as e:  # noqa: BLE001
            failures += 1
            print(f"  ❌ 실패: {e}")
            print("  → 이 파일은 원장에 기록되지 않았습니다. 원인을 고친 뒤 같은 명령을 다시 실행하세요.")
            break
    return 1 if failures else 0


if __name__ == "__main__":
    sys.exit(main())
