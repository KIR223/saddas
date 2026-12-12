CREATE TABLE IF NOT EXISTS max_schedule_posts (
    source_id TEXT PRIMARY KEY,
    fingerprint TEXT NOT NULL,
    payload TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS max_schedule_overrides (
    on_date TEXT NOT NULL,
    group_name TEXT NOT NULL,
    pair INTEGER NOT NULL CHECK (pair BETWEEN 1 AND 12),
    cancelled INTEGER NOT NULL CHECK (cancelled IN (0, 1)),
    subject TEXT,
    teacher TEXT,
    room TEXT,
    sources TEXT NOT NULL,
    PRIMARY KEY (on_date, group_name, pair)
);
