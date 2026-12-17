-- A reserved internal slot, never shown as a numbered pair or given bell times.
CREATE TABLE IF NOT EXISTS max_schedule_day_events (
    on_date TEXT NOT NULL,
    group_name TEXT NOT NULL,
    pair INTEGER NOT NULL DEFAULT 0 CHECK (pair = 0),
    cancelled INTEGER NOT NULL DEFAULT 0 CHECK (cancelled IN (0, 1)),
    subject TEXT,
    teacher TEXT,
    room TEXT,
    sources TEXT NOT NULL,
    PRIMARY KEY (on_date, group_name, pair)
);
