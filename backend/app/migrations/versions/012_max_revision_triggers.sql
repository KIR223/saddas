-- MAX writes must invalidate the public snapshot the same way manual overrides do.
CREATE TRIGGER IF NOT EXISTS revision_max_schedule_overrides_insert
AFTER INSERT ON max_schedule_overrides
BEGIN
  INSERT INTO meta(key, value) VALUES ('revision', lower(hex(randomblob(16))))
  ON CONFLICT(key) DO UPDATE SET value = excluded.value;
END;

CREATE TRIGGER IF NOT EXISTS revision_max_schedule_overrides_update
AFTER UPDATE ON max_schedule_overrides
BEGIN
  INSERT INTO meta(key, value) VALUES ('revision', lower(hex(randomblob(16))))
  ON CONFLICT(key) DO UPDATE SET value = excluded.value;
END;

CREATE TRIGGER IF NOT EXISTS revision_max_schedule_overrides_delete
AFTER DELETE ON max_schedule_overrides
BEGIN
  INSERT INTO meta(key, value) VALUES ('revision', lower(hex(randomblob(16))))
  ON CONFLICT(key) DO UPDATE SET value = excluded.value;
END;
