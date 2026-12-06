-- D1 database "yomira-a4k": one row per (source content, preset, max height).
CREATE TABLE IF NOT EXISTS jobs (
  id TEXT PRIMARY KEY,               -- first 32 hex chars of sha256(cache_key)
  cache_key TEXT NOT NULL UNIQUE,    -- preset:maxHeight:engine:sha256:<source sha256> (or url:<sha256 of the link>)
  preset TEXT NOT NULL,
  max_height INTEGER NOT NULL,
  source_type TEXT NOT NULL,         -- upload | url
  source_sha256 TEXT,
  source_size INTEGER,
  source_ext TEXT,
  source_url TEXT,
  source_headers TEXT,               -- JSON, erased when the job ends
  title TEXT,                        -- "Anime · Episode 3", for people reading the table
  status TEXT NOT NULL,              -- awaiting_upload | queued | processing | done | failed
  stage TEXT,                        -- dispatched | starting | downloading | processing | uploading
  progress REAL NOT NULL DEFAULT 0,
  eta_seconds INTEGER,
  fps REAL,
  error TEXT,
  attempts INTEGER NOT NULL DEFAULT 0,
  out_key TEXT,                      -- key in the yomira-a4k bucket
  out_size INTEGER,
  out_width INTEGER,
  out_height INTEGER,
  gpu_seconds REAL,
  gpu_info TEXT,
  origin TEXT,
  created_at INTEGER NOT NULL,
  updated_at INTEGER NOT NULL,
  heartbeat_at INTEGER,
  finished_at INTEGER
);
CREATE INDEX IF NOT EXISTS jobs_status ON jobs (status, created_at);
CREATE INDEX IF NOT EXISTS jobs_finished ON jobs (finished_at);
