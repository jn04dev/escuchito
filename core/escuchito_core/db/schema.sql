-- Escuchito V2 core schema (plan task 11), version 1.
-- Authoritative source: the session-segment fork report (adversarially reviewed).
-- Invariants enforced by partial unique indexes: at most one open session, at most
-- one recording segment. The DB is the source of truth; publish/rename/retry/export
-- are idempotent projections over it. Migrations are forward-only and additive within
-- a MINOR series (see migrations.py, ruling R14). PRAGMA user_version carries the
-- schema version; WAL is set by the connection opener, not here.
--
-- Every CREATE uses IF NOT EXISTS so this script is idempotent: the migration
-- runner applies it in autocommit mode (each statement self-commits), so a crash
-- after some tables exist but before user_version is stamped must self-heal on the
-- next open (re-run creates only what is missing, then stamps), never error on
-- "table already exists" (which would permanently brick the store).
--
-- FREEZE: this base schema is version 1 and is UNRELEASED until this branch first
-- merges to main. Edit it in place ONLY while unreleased. Once merged/shipped, any
-- change here MUST instead bump SCHEMA_VERSION and land a v2 migration in
-- migrations.py (see the FREEZE CONTRACT note there); an in-place edit would then
-- silently diverge from every store already created at v1.

CREATE TABLE IF NOT EXISTS sessions (
    id            INTEGER PRIMARY KEY AUTOINCREMENT,
    uuid          TEXT NOT NULL UNIQUE,        -- staging names + idempotency; not shown to users
    kind          TEXT NOT NULL CHECK (kind IN ('live','offline','ingest')),
    status        TEXT NOT NULL CHECK (status IN ('open','ended','published','void','failed')),
    live_state    TEXT CHECK (live_state IN ('capturing','muted','waiting_source')), -- only while status='open'
    started_at    TEXT NOT NULL,               -- wall-clock ISO, local tz
    ended_at      TEXT,
    user_title    TEXT,
    title_source  TEXT CHECK (title_source IN ('user_start','user_prompt','heuristic','filename','rename')),
    language      TEXT,                        -- dominant, from ASR
    model         TEXT,
    transcript_path TEXT,
    partial       INTEGER NOT NULL DEFAULT 0,  -- published with >=1 failed segment span
    naming_prompt TEXT NOT NULL DEFAULT 'off' CHECK (naming_prompt IN ('off','pending','answered','skipped')),
    idle_close_at TEXT,                        -- scheduled auto-end while open with no recording segment
    mute_end_at   TEXT,                        -- deliberate-stop resume window; past it, next start = new session
    error         TEXT,
    created_at    TEXT NOT NULL,
    updated_at    TEXT NOT NULL
);
CREATE UNIQUE INDEX IF NOT EXISTS one_open_session ON sessions(status) WHERE status = 'open';

CREATE TABLE IF NOT EXISTS segments (
    id            INTEGER PRIMARY KEY AUTOINCREMENT,
    session_id    INTEGER NOT NULL REFERENCES sessions(id),
    seq           INTEGER NOT NULL,
    source        TEXT NOT NULL CHECK (source IN ('omi','mic','file','omi_offline')),
    source_detail TEXT,
    status        TEXT NOT NULL CHECK (status IN
                  ('recording','captured','transcribing','transcribed','failed','discarded','gated')),
    started_at    TEXT NOT NULL,
    ended_at      TEXT,
    duration_s    REAL,                        -- authoritative audio duration (decoder stats)
    frame_count   INTEGER NOT NULL DEFAULT 0,
    media_path    TEXT,
    media_format  TEXT,
    start_reason  TEXT NOT NULL,               -- voice|user_start|device_tap|failover_accept|user_switch|reconnect|recovery|rotation|ingest|offline_drain
    end_reason    TEXT,                        -- silence_gap|disconnect|user_stop|device_tap|user_switch|session_end|rotation|source_failed|crash
    rms_score     REAL,
    asr_language  TEXT,
    asr_segments  TEXT,                        -- JSON [[start_s,end_s,"text","lang"],...]; per-line language tag
    error         TEXT,
    incomplete_reason TEXT,                    -- FR-60: audio known short of what was recorded; NULL = complete
    withheld_reason TEXT,                      -- FR-61: why this audio is not in the transcript; NULL = it is
    UNIQUE (session_id, seq),
    UNIQUE (session_id, id)                    -- parent key for markers' composite FK (below)
);
CREATE UNIQUE INDEX IF NOT EXISTS one_recording ON segments(status) WHERE status = 'recording';
CREATE INDEX IF NOT EXISTS idx_segments_claim ON segments(status, ended_at);

CREATE TABLE IF NOT EXISTS markers (
    id              INTEGER PRIMARY KEY AUTOINCREMENT,
    session_id      INTEGER NOT NULL REFERENCES sessions(id),
    segment_id      INTEGER NOT NULL,
    wall_clock      TEXT NOT NULL,   -- ISO local; DISPLAY basis (frozen contract)
    audio_offset_s  REAL NOT NULL,   -- PLACEMENT basis: cumulative decoded-audio duration within the segment
    mono_offset_s   REAL,            -- monotonic delta from segment start; diagnostic only
    created_at      TEXT NOT NULL,
    -- Composite FK: the referenced segment MUST belong to the marker's session.
    -- Independent (session_id)->sessions and (segment_id)->segments FKs would let a
    -- marker point at a segment from a DIFFERENT session while foreign_key_check
    -- still passed; this binds the two so the DB rejects that cross-session marker.
    FOREIGN KEY (session_id, segment_id) REFERENCES segments(session_id, id)
);

CREATE TABLE IF NOT EXISTS ingest_files (
    id            INTEGER PRIMARY KEY AUTOINCREMENT,
    sha256        TEXT NOT NULL,
    attempt       INTEGER NOT NULL DEFAULT 1,  -- explicit re-transcribe increments
    size_bytes    INTEGER NOT NULL,
    original_path TEXT NOT NULL,
    original_name TEXT NOT NULL,
    source_kind   TEXT NOT NULL CHECK (source_kind IN ('watch','dragdrop')),
    first_seen_at TEXT NOT NULL,
    session_id    INTEGER REFERENCES sessions(id),
    status        TEXT NOT NULL CHECK (status IN ('queued','copied','processed','duplicate','error')),
    UNIQUE (sha256, attempt)
);

CREATE TABLE IF NOT EXISTS commands (
    id         INTEGER PRIMARY KEY AUTOINCREMENT,
    kind       TEXT NOT NULL,    -- start_capture|stop_capture|end_session|switch_source|accept_failover|
                                 -- decline_failover|set_title|rename_session|retry_segment|retry_session|
                                 -- ingest_paths|reingest_file|sync_now|sync_cancel|shutdown_for_update
    payload    TEXT,
    created_at TEXT NOT NULL,
    taken_at   TEXT,             -- single-take: UPDATE ... WHERE id=? AND taken_at IS NULL
    taken_by   TEXT,             -- audit: role:pid of the claiming consumer (see commands.take_next)
    done_at    TEXT,
    result     TEXT
);

CREATE TABLE IF NOT EXISTS events (
    id         INTEGER PRIMARY KEY AUTOINCREMENT,
    kind       TEXT NOT NULL,    -- failover_offer|switch_available|naming_prompt|duplicate_ingest|
                                 -- publish_done|segment_failed|quarantine_warning|reingest_needs_file
    payload    TEXT,
    created_at TEXT NOT NULL,
    seen_at    TEXT
);

CREATE TABLE IF NOT EXISTS meta (key TEXT PRIMARY KEY, value TEXT NOT NULL);
