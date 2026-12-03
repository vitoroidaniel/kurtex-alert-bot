"""Historical SQLite schema for offline migration and recovery tests."""
_SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS meta (
    key   TEXT PRIMARY KEY,
    value TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS cases (
    id                   TEXT PRIMARY KEY,
    status               TEXT NOT NULL DEFAULT 'open',
    agent_id             INTEGER,
    opened_at            TEXT NOT NULL DEFAULT '',
    assigned_at          TEXT,
    reported_at          TEXT,
    closed_at            TEXT,
    updated_at           TEXT,
    report_msg_id        INTEGER,
    unit_number          TEXT NOT NULL DEFAULT '',
    driver_name          TEXT NOT NULL DEFAULT '',
    group_name           TEXT NOT NULL DEFAULT '',
    source               TEXT NOT NULL DEFAULT 'telegram',
    workspace_request_id TEXT,
    created_by_id        TEXT,
    data_json            TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_cases_agent_status ON cases(agent_id, status, opened_at DESC);
CREATE INDEX IF NOT EXISTS idx_cases_status_opened ON cases(status, opened_at DESC);
CREATE INDEX IF NOT EXISTS idx_cases_opened ON cases(opened_at DESC);
CREATE INDEX IF NOT EXISTS idx_cases_reported ON cases(status, reported_at DESC);
CREATE INDEX IF NOT EXISTS idx_cases_req ON cases(workspace_request_id, created_by_id);

CREATE TABLE IF NOT EXISTS users (
    id         INTEGER PRIMARY KEY,
    name       TEXT NOT NULL,
    username   TEXT NOT NULL DEFAULT '',
    role       TEXT NOT NULL DEFAULT 'agent',
    extra_json TEXT NOT NULL DEFAULT '{}',
    updated_at TEXT NOT NULL DEFAULT ''
);

CREATE TABLE IF NOT EXISTS shifts (
    id         TEXT PRIMARY KEY,
    name       TEXT NOT NULL,
    start_time TEXT NOT NULL,
    end_time   TEXT NOT NULL,
    days_json  TEXT NOT NULL,
    timezone   TEXT NOT NULL DEFAULT 'America/Chicago',
    enabled    INTEGER NOT NULL DEFAULT 1,
    created_at TEXT NOT NULL DEFAULT '',
    updated_at TEXT NOT NULL DEFAULT ''
);

CREATE TABLE IF NOT EXISTS user_shifts (
    user_id  INTEGER NOT NULL,
    shift_id TEXT NOT NULL,
    PRIMARY KEY (user_id, shift_id),
    FOREIGN KEY (shift_id) REFERENCES shifts(id) ON DELETE CASCADE
);
CREATE INDEX IF NOT EXISTS idx_user_shifts_shift ON user_shifts(shift_id);

CREATE TABLE IF NOT EXISTS active_alerts (
    alert_id    TEXT PRIMARY KEY,
    created_at  TEXT NOT NULL DEFAULT '',
    taken_by_id INTEGER,
    data_json   TEXT NOT NULL,
    updated_at  TEXT NOT NULL DEFAULT ''
);

CREATE TABLE IF NOT EXISTS preferences (
    user_id    TEXT PRIMARY KEY,
    data_json  TEXT NOT NULL,
    updated_at TEXT NOT NULL DEFAULT ''
);

CREATE TABLE IF NOT EXISTS role_permissions (
    role       TEXT PRIMARY KEY,
    pages_json TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS notifications (
    id         TEXT PRIMARY KEY,
    user_key   TEXT NOT NULL,
    created_at TEXT NOT NULL DEFAULT '',
    seen       INTEGER NOT NULL DEFAULT 0,
    data_json  TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_notifications_user ON notifications(user_key, created_at DESC);

CREATE TABLE IF NOT EXISTS kv_state (
    key       TEXT PRIMARY KEY,
    version   INTEGER NOT NULL DEFAULT 0,
    data_json TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS bot_feedback (
    id          TEXT PRIMARY KEY,
    user_id     INTEGER NOT NULL,
    user_name   TEXT NOT NULL DEFAULT '',
    username    TEXT NOT NULL DEFAULT '',
    user_role   TEXT NOT NULL DEFAULT 'agent',
    category    TEXT NOT NULL DEFAULT 'bug',
    message     TEXT NOT NULL,
    status      TEXT NOT NULL DEFAULT 'open',
    admin_note  TEXT NOT NULL DEFAULT '',
    internal_note TEXT NOT NULL DEFAULT '',
    resolution_reason TEXT NOT NULL DEFAULT '',
    resolved_by TEXT NOT NULL DEFAULT '',
    created_at  TEXT NOT NULL,
    updated_at  TEXT NOT NULL,
    diagnostics TEXT NOT NULL DEFAULT '{}',
    assigned_to TEXT NOT NULL DEFAULT '',
    resolved_at TEXT NOT NULL DEFAULT ''
);
CREATE INDEX IF NOT EXISTS idx_bot_feedback_status ON bot_feedback(status, created_at DESC);
"""
