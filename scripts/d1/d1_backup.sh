#!/usr/bin/env bash
# ─────────────────────────────────────────────────────────────────────────────
# D1 정기 백업 표준 스크립트 (13개 저장소 공통)
#
#   사용:
#     scripts/d1/d1_backup.sh --db webapp-production
#     scripts/d1/d1_backup.sh --db nvc-db --out-dir backups/d1 --keep-days 30
#
#   옵션:
#     --db <name>        [필수] D1 database_name (wrangler.toml 과 일치)
#     --out-dir <dir>    백업 저장 위치 (기본 backups/d1, .gitignore 에 추가)
#     --keep-days <n>    보존 일수 (기본 30)
#     --persist          R2 백업 버킷에도 업로드 (BACKUP_R2_BUCKET 필요)
#     --local            원격 대신 로컬 D1 (--remote 생략)
#     --dry-run          실행할 명령만 출력
#
#   환경변수:
#     WRANGLER_CMD       기본 "npx wrangler"
#     CLOUDFLARE_ACCOUNT_ID / CLOUDFLARE_API_TOKEN  (CI/서버 실행 시)
#
#   산출물:
#     backups/d1/<db>-<UTC timestamp>.sql.gz   (gzip, sha256 별도 파일)
#     backups/d1/manifest.log                  (한 줄 JSON: db/file/bytes/sha256/at)
#
#   주의: 백업(.sql.gz)에는 개인정보가 들어 있다. 저장소 커밋 금지(.gitignore), 접근 제한.
# ─────────────────────────────────────────────────────────────────────────────
set -euo pipefail

DB=""
OUT_DIR="backups/d1"
KEEP_DAYS=30
PERSIST=0
LOCAL=0
DRY_RUN=0
WRANGLER_CMD="${WRANGLER_CMD:-npx wrangler}"

while [[ $# -gt 0 ]]; do
  case "$1" in
    --db) DB="${2:-}"; shift 2 ;;
    --out-dir) OUT_DIR="${2:-}"; shift 2 ;;
    --keep-days) KEEP_DAYS="${2:-}"; shift 2 ;;
    --persist) PERSIST=1; shift ;;
    --local) LOCAL=1; shift ;;
    --dry-run) DRY_RUN=1; shift ;;
    -h|--help) sed -n '2,30p' "$0"; exit 0 ;;
    *) echo "알 수 없는 옵션: $1" >&2; exit 2 ;;
  esac
done

if [[ -z "$DB" ]]; then
  echo "ERROR: --db <D1 database_name> 이 필요합니다." >&2
  exit 2
fi

REMOTE_FLAG="--remote"
[[ "$LOCAL" == "1" ]] && REMOTE_FLAG="--local"

RUN=()
run() {
  if [[ "$DRY_RUN" == "1" ]]; then
    echo "[dry-run] $*"
  else
    echo "+ $*"
    "$@"
  fi
}

if [[ "$DRY_RUN" != "1" ]]; then
  mkdir -p "$OUT_DIR"
fi

TS="$(date -u +%Y%m%d-%H%M%S)"
SQL_FILE="$OUT_DIR/${DB}-${TS}.sql"
GZ_FILE="${SQL_FILE}.gz"

echo "▶ D1 backup: db=${DB} mode=${REMOTE_FLAG#--} out=${OUT_DIR}"

# 1) 스키마 + 데이터 SQL 내보내기 (wrangler d1 export)
#    --no-schema / --no-data 로 나눌 수도 있다. 기본은 전체.
run $WRANGLER_CMD d1 export "$DB" "$REMOTE_FLAG" --output "$SQL_FILE"

# 2) 압축 + 체크섬 + 매니페스트
if [[ "$DRY_RUN" != "1" ]]; then
  gzip -f "$SQL_FILE"
  SHA="$(sha256sum "$GZ_FILE" | awk '{print $1}')"
  BYTES="$(wc -c < "$GZ_FILE" | tr -d ' ')"
  printf '%s\n' "$SHA" > "${GZ_FILE}.sha256"
  printf '{"db":"%s","file":"%s","bytes":%s,"sha256":"%s","at":"%s","mode":"%s"}\n' \
    "$DB" "$(basename "$GZ_FILE")" "$BYTES" "$SHA" "$(date -u +%Y-%m-%dT%H:%M:%SZ)" "${REMOTE_FLAG#--}" \
    >> "$OUT_DIR/manifest.log"
  echo "✅ 백업 완료: $GZ_FILE (${BYTES} bytes, sha256 ${SHA:0:12}…)"
fi

# 3) 선택: R2 버킷에도 업로드 (재해 복구 — 로컬/Render 휘발성 대비)
if [[ "$PERSIST" == "1" ]]; then
  BUCKET="${BACKUP_R2_BUCKET:-}"
  if [[ -z "$BUCKET" ]]; then
    echo "WARN: BACKUP_R2_BUCKET 미설정 — R2 업로드 건너뜀" >&2
  else
    run $WRANGLER_CMD r2 object put "${BUCKET}/d1/${DB}/$(basename "$GZ_FILE")" --file "$GZ_FILE" --remote
  fi
fi

# 4) 보존기간 지난 백업 삭제 (로컬)
if [[ "$DRY_RUN" != "1" ]]; then
  find "$OUT_DIR" -maxdepth 1 -type f \( -name "${DB}-*.sql.gz" -o -name "${DB}-*.sql.gz.sha256" \) \
    -mtime "+${KEEP_DAYS}" -print -delete || true
fi

echo "▶ 복구 예시:"
echo "   gunzip -c $GZ_FILE > restore.sql"
echo "   $WRANGLER_CMD d1 execute $DB $REMOTE_FLAG --file=restore.sql"
echo "   # 또는 Time Travel: $WRANGLER_CMD d1 time-travel restore $DB --timestamp=<ISO>"
