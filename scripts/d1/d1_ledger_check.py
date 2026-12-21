#!/usr/bin/env python3
"""D1 마이그레이션 원장 정합성 검사 (읽기 전용) — 13개 저장소 공통

  python3 scripts/d1/d1_ledger_check.py --db webapp-production --migrations-dir migrations
  python3 scripts/d1/d1_ledger_check.py --migrations-dir migrations --ledger-json ledger.json

검사 항목:
  1) 원장 대비 미적용(pending) 마이그레이션
  2) 이미 적용된 파일의 checksum 불일치(적용 후 파일 변경)
  3) 같은 숫자 접두 버전 중복 (예: 0001_a.sql, 0001_b.sql)
  4) DROP TABLE / 조건 없는 DELETE 포함(위험 파일) 표시
종료코드: 0 정상 · 1 문제 있음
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
from pathlib import Path

DESTRUCTIVE_RE = re.compile(r"\bDROP\s+TABLE\b", re.I)
DELETE_NO_WHERE_RE = re.compile(r"\bDELETE\s+FROM\s+[\w\"`.]+\s*;", re.I)


def sha256_file(p: Path) -> str:
    return hashlib.sha256(p.read_bytes()).hexdigest()


def read_ledger_wrangler(wrangler_cmd: str, db: str, local: bool):
    sql = "SELECT version, name, checksum, applied_at FROM schema_migrations ORDER BY version;"
    with tempfile.NamedTemporaryFile("w", suffix=".sql", delete=False, encoding="utf-8") as f:
        f.write(sql)
        tmp = f.name
    try:
        argv = shlex.split(wrangler_cmd) + ["d1", "execute", db, "--local" if local else "--remote", "--json", f"--file={tmp}"]
        r = subprocess.run(argv, capture_output=True, text=True)
        if r.returncode != 0:
            return None, (r.stderr or r.stdout).strip()[:500]
        out = r.stdout
        i = out.find("[")
        data = json.loads(out[i:]) if i >= 0 else []
        rows = data[0].get("results", []) if data else []
        return rows, None
    except Exception as e:  # noqa: BLE001
        return None, str(e)
    finally:
        os.unlink(tmp)


def main():
    ap = argparse.ArgumentParser(description="D1 마이그레이션 원장 정합성 검사")
    ap.add_argument("--db", default=None)
    ap.add_argument("--migrations-dir", default="migrations")
    ap.add_argument("--pattern", default="*.sql")
    ap.add_argument("--ledger-json", default=None, help="원장 행 JSON 파일(오프라인 검사)")
    ap.add_argument("--local", action="store_true")
    ap.add_argument("--wrangler-cmd", default=os.environ.get("WRANGLER_CMD", "npx wrangler"))
    ap.add_argument("--allow-pending", action="store_true")
    args = ap.parse_args()

    mdir = Path(args.migrations_dir)
    files = sorted(p for p in mdir.glob(args.pattern) if p.is_file())
    if args.ledger_json:
        ledger_rows = json.loads(Path(args.ledger_json).read_text(encoding="utf-8"))
    else:
        if not args.db:
            print("ERROR: --db 또는 --ledger-json 이 필요합니다.")
            return 2
        ledger_rows, err = read_ledger_wrangler(args.wrangler_cmd, args.db, args.local)
        if ledger_rows is None:
            print("원장을 읽지 못했습니다(테이블 없음 또는 wrangler 오류):", err)
            return 1
    ledger = {r["version"]: r for r in ledger_rows}

    problems = []
    pending = []
    modified = []
    destructive = []

    # 중복 숫자 접두
    by_num = {}
    for p in files:
        m = re.match(r"^(\d+)", p.stem)
        if m:
            by_num.setdefault(m.group(1), []).append(p.name)
    for num, names in sorted(by_num.items()):
        if len(names) > 1:
            problems.append(f"중복 번호 {num}: {', '.join(names)}")

    for p in files:
        ck = sha256_file(p)
        row = ledger.get(p.stem)
        if not row:
            pending.append(p.name)
        elif row.get("checksum") and row["checksum"] != ck:
            modified.append(f"{p.name} (ledger {row['checksum'][:10]}… ≠ now {ck[:10]}…)")
        txt = p.read_text(encoding="utf-8", errors="ignore")
        if DESTRUCTIVE_RE.search(txt) or DELETE_NO_WHERE_RE.search(txt):
            destructive.append(p.name)

    print(f"원장 {len(ledger)}건 · 파일 {len(files)}개 · 대기 {len(pending)} · 변경 {len(modified)} · 위험파일 {len(destructive)}")
    if pending:
        print("\n[PENDING] 원장에 없는 마이그레이션:")
        for n in pending:
            print("  -", n)
        if not args.allow_pending:
            problems.append(f"미적용(pending) {len(pending)}건")
    if modified:
        print("\n[MODIFIED] 적용 후 내용이 바뀐 마이그레이션:")
        for n in modified:
            print("  -", n)
        problems.append(f"checksum 불일치 {len(modified)}건")
    if destructive:
        print("\n[DESTRUCTIVE] DROP TABLE / 조건 없는 DELETE 포함:")
        for n in destructive:
            print("  -", n)

    if problems:
        print("\n❌ 문제:")
        for p in problems:
            print("  -", p)
        return 1
    print("\n✅ 원장 정합성 정상")
    return 0


if __name__ == "__main__":
    sys.exit(main())
