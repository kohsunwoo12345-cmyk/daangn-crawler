-- D1 마이그레이션 원장 (13개 저장소 공통 표준)
-- 한 번만 적용해도 안전(멱등): CREATE TABLE IF NOT EXISTS.
CREATE TABLE IF NOT EXISTS schema_migrations (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  version TEXT NOT NULL UNIQUE,          -- 파일명(확장자 제외) 예: 0040_add_consulting_programs
  name TEXT NOT NULL,                    -- 파일명 예: 0040_add_consulting_programs.sql
  checksum TEXT NOT NULL,                -- sha256 hex (파일 내용)
  applied_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
  applied_by TEXT,                       -- 실행자(CI/사람)
  execution_ms INTEGER                   -- 실행 소요(ms)
);
CREATE INDEX IF NOT EXISTS idx_schema_migrations_applied_at ON schema_migrations(applied_at);
