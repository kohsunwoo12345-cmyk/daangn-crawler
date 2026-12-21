# D1 백업 표준 안내 (daangn-crawler — D1 미사용)

이 저장소에는 Cloudflare D1 이 없다(Flask + SQLite 작업 저장소 `data/jobs.sqlite3`).
13개 저장소 공통 표준(`/workspace/d1-backup-and-migration-standard.md`)의 스크립트를
다른 저장소와 같은 위치에 두어 표준을 공유한다.

- 작업 저장소: `DAANGN_DATA_DIR`(기본 `./data`) 아래 `jobs.sqlite3` (WAL). `JOB_RETENTION_HOURS`(기본 24h) 지나면 자동 삭제.
- 수집 결과(010 번호)는 개인정보이므로 24시간 보존 후 파기한다. 별도 보존이 필요하면 아래처럼 파일 백업:
  ```bash
  python3 - <<'PY'
  import sqlite3
  src = sqlite3.connect("data/jobs.sqlite3"); dst = sqlite3.connect("backups/jobs-backup.sqlite3")
  src.backup(dst); dst.close(); src.close()
  PY
  ```
- `backups/` 는 `.gitignore` 처리됨. Render 무료 플랜은 파일 시스템이 휘발성 — 유지가 필요하면 Persistent Disk(`DAANGN_DATA_DIR=/var/data`)를 붙인다.
