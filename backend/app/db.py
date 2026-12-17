import os
import sqlite3
from collections import Counter
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path

from app.catalog import canonicalize_lesson_teacher, canonicalize_room, room_names, teacher_names
from app.migrations import apply_migrations

# DDL живёт в app/migrations/versions/, не здесь.


def db_path() -> str:
    return os.environ.get("DATABASE_PATH", "data/schedule.db")


def connect(*, migrate: bool = True) -> sqlite3.Connection:
    path = db_path()
    Path(path).parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(path)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys=ON")
    if migrate:
        apply_migrations(conn)
    return conn


@contextmanager
def get_conn():
    conn = connect()
    try:
        baseline = conn.total_changes
        yield conn
        from app.audit import context
        actor = context.get()
        if actor and conn.total_changes > baseline:
            conn.execute('INSERT INTO audit_events(actor_id,actor_login,action,entity) VALUES(?,?,?,?)', actor)
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()


def init_db() -> None:
    with get_conn():
        pass


def replace_schedule(lessons, filename: str, title: str, mode: str = "replace", overrides_policy: str = "keep") -> dict:
    uploaded_at = datetime.now(timezone.utc).replace(microsecond=0).isoformat()
    rooms = room_names(item.room for item in lessons)
    teachers = teacher_names(item.teacher for item in lessons)
    with get_conn() as conn:
        conn.execute('BEGIN IMMEDIATE')
        from app.week import moscow_today
        today = moscow_today().isoformat()
        overrides_before = conn.execute('SELECT count(*) FROM lesson_overrides').fetchone()[0]
        if overrides_policy == 'all': conn.execute('DELETE FROM lesson_overrides')
        elif overrides_policy == 'future': conn.execute('DELETE FROM lesson_overrides WHERE on_date>=?', (today,))
        overrides_after = conn.execute('SELECT count(*) FROM lesson_overrides').fetchone()[0]
        existing = {row[0] for row in conn.execute('SELECT code FROM groups')}
        before = conn.execute('SELECT count(*) FROM lessons').fetchone()[0]
        incoming = {item.group_name for item in lessons}
        if mode == 'missing': lessons = [item for item in lessons if item.group_name not in existing]
        conn.executemany("INSERT OR IGNORE INTO groups(code) VALUES(?)", [(g,) for g in sorted({item.group_name for item in lessons})])
        if mode == "replace": conn.execute("DELETE FROM lessons")
        conn.executemany(
            """
            INSERT INTO lessons (group_name, day, pair, week, subject, teacher, room)
            VALUES (?, ?, ?, ?, ?, ?, ?)
            """,
            [
                (
                    item.group_name,
                    item.day,
                    item.pair,
                    item.week,
                    item.subject,
                    canonicalize_lesson_teacher(item.teacher),
                    canonicalize_room(item.room),
                )
                for item in lessons
            ],
        )
        # Imports merge catalogues; manual names survive.
        # Preserve catalogue identities referenced by accounts.
        conn.executemany("INSERT OR IGNORE INTO rooms(name) VALUES(?)", [(name,) for name in rooms])
        conn.executemany("INSERT OR IGNORE INTO teachers(name) VALUES(?)", [(name,) for name in teachers])
        for key, value in (
            ("filename", filename),
            ("uploaded_at", uploaded_at),
            ("title", title),
        ):
            conn.execute(
                """
                INSERT INTO meta(key, value) VALUES(?, ?)
                ON CONFLICT(key) DO UPDATE SET value = excluded.value
                """,
                (key, value),
            )

    return {"groups_created":len(incoming-existing), "lessons_created":len(lessons), "lessons_removed":before if mode=='replace' else 0, "mode":mode, "overrides_policy":overrides_policy, "overrides_before":overrides_before, "overrides_removed":overrides_before-overrides_after, "overrides_remaining":overrides_after}


def list_groups() -> list[str]:
    with get_conn() as conn:
        rows = conn.execute(
            "SELECT code AS group_name FROM groups WHERE active=1 ORDER BY code"
        ).fetchall()
    return [row["group_name"] for row in rows]


def get_schedule(group_name: str, week: str) -> list[sqlite3.Row]:
    with get_conn() as conn:
        return conn.execute(
            """
            SELECT day, pair, subject, teacher, room
            FROM lessons
            WHERE group_name = ? AND week = ?
            ORDER BY pair, id
            """,
            (group_name, week),
        ).fetchall()


def get_meta() -> dict[str, str]:
    with get_conn() as conn:
        rows = conn.execute("SELECT key, value FROM meta").fetchall()
    return {row["key"]: row["value"] for row in rows}


def list_rooms() -> list[str]:
    with get_conn() as conn:
        rows = conn.execute("SELECT name FROM rooms").fetchall()
    return sorted((row["name"] for row in rows), key=str.casefold)


def list_teachers() -> list[str]:
    with get_conn() as conn:
        rows = conn.execute("SELECT name FROM teachers").fetchall()
    return sorted((row["name"] for row in rows), key=str.casefold)


def _bell_pairs(rows) -> list[dict]:
    return [
        {"pair": row["pair"], "start": row["start_time"], "end": row["end_time"]}
        for row in rows
    ]


def get_regular_bells() -> list[dict]:
    with get_conn() as conn:
        rows = conn.execute(
            "SELECT pair, start_time, end_time FROM bell_regular ORDER BY pair"
        ).fetchall()
    return _bell_pairs(rows)


def replace_regular_bells(slots: list[tuple[int, str, str]]) -> None:
    with get_conn() as conn:
        conn.execute("DELETE FROM bell_regular")
        conn.executemany(
            "INSERT INTO bell_regular(pair, start_time, end_time) VALUES(?, ?, ?)",
            slots,
        )


def get_short_bells(on_date: str) -> list[dict] | None:
    with get_conn() as conn:
        marked = conn.execute(
            "SELECT 1 FROM bell_short_dates WHERE on_date = ?",
            (on_date,),
        ).fetchone()
        if marked is None:
            return None
        rows = conn.execute(
            """
            SELECT pair, start_time, end_time
            FROM bell_short_days
            WHERE on_date = ?
            ORDER BY pair
            """,
            (on_date,),
        ).fetchall()
    return _bell_pairs(rows)


def replace_short_bells(on_date: str, slots: list[tuple[int, str, str]]) -> None:
    with get_conn() as conn:
        conn.execute(
            "INSERT INTO bell_short_dates(on_date) VALUES(?) ON CONFLICT(on_date) DO NOTHING",
            (on_date,),
        )
        conn.execute("DELETE FROM bell_short_days WHERE on_date = ?", (on_date,))
        conn.executemany(
            """
            INSERT INTO bell_short_days(on_date, pair, start_time, end_time)
            VALUES(?, ?, ?, ?)
            """,
            [(on_date, pair, start, end) for pair, start, end in slots],
        )


def delete_short_bells(on_date: str) -> None:
    with get_conn() as conn:
        conn.execute("DELETE FROM bell_short_days WHERE on_date = ?", (on_date,))
        conn.execute("DELETE FROM bell_short_dates WHERE on_date = ?", (on_date,))


def resolve_day(group_name: str, day: str, week: str, on_date: str) -> tuple[list[dict], bool]:
    with get_conn() as conn:
        conn.execute("BEGIN")
        template = conn.execute(
            """
            SELECT pair, subject, teacher, room
            FROM lessons
            WHERE group_name = ? AND day = ? AND week = ?
            ORDER BY pair, id
            """,
            (group_name, day, week),
        ).fetchall()
        overrides = conn.execute(
            """
            SELECT pair, cancelled, subject, teacher, room
            FROM lesson_overrides
            WHERE group_name = ? AND on_date = ?
            ORDER BY pair
            """,
            (group_name, on_date),
        ).fetchall()
        max_overrides = conn.execute(
            """
            SELECT pair, cancelled, subject, teacher, room
            FROM max_schedule_overrides
            WHERE group_name = ? AND on_date = ?
            UNION ALL
            SELECT pair, cancelled, subject, teacher, room
            FROM max_schedule_day_events
            WHERE group_name = ? AND on_date = ?
            """,
            (group_name, on_date, group_name, on_date),
        ).fetchall()
    by_pair = {row["pair"]: row for row in overrides}
    template_counts = Counter(row["pair"] for row in template)
    max_by_pair = {
        row["pair"]: row for row in max_overrides
        if row["cancelled"] or template_counts[row["pair"]] == 1 or (
            not template_counts[row["pair"]] and row["subject"]
        )
    }

    def resolved_override(change):
        value = _pair_dict(change)
        originals = [_pair_dict(row) for row in template if row['pair'] == change['pair']]
        replaced = value not in originals
        return {**value, 'day_event': value['pair'] == 0, 'replaced': replaced,
                'original': originals[0] if replaced and originals else None}

    pairs: list[dict] = []
    applied: set[int] = set()
    for row in template:
        pair = row["pair"]
        change = max_by_pair.get(pair)
        if change is not None:
            if change["cancelled"]:
                continue
            row = {
                **dict(row),
                **{field: change[field] for field in ("subject", "teacher", "room")
                   if change[field] is not None},
            }
            pairs.append(resolved_override(row))
            continue
        if pair in by_pair:
            if pair in applied:
                continue
            applied.add(pair)
            change = by_pair[pair]
            if change["cancelled"]:
                continue
            pairs.append(resolved_override(change))
            continue
        pairs.append({**_pair_dict(row), "replaced": False, "original": None})
    for pair, change in by_pair.items():
        if pair in max_by_pair or pair in applied or change["cancelled"]:
            continue
        pairs.append(resolved_override(change))
    for pair, change in max_by_pair.items():
        if not template_counts[pair] and not change["cancelled"]:
            pairs.append(resolved_override({
                **dict(change), "teacher": change["teacher"] or "", "room": change["room"] or "",
            }))
    pairs.sort(key=lambda item: item["pair"])
    return pairs, bool(overrides or max_by_pair)


def template_pairs(group_name: str, day: str, week: str) -> list[int]:
    with get_conn() as conn:
        rows = conn.execute(
            """
            SELECT DISTINCT pair
            FROM lessons
            WHERE group_name = ? AND day = ? AND week = ?
            """,
            (group_name, day, week),
        ).fetchall()
    return [row["pair"] for row in rows]


def upsert_pair_override(
    group_name: str,
    on_date: str,
    pair: int,
    cancelled: bool,
    subject: str,
    teacher: str,
    room: str,
) -> None:
    with get_conn() as conn:
        conn.execute(
            """
            INSERT INTO lesson_overrides(on_date, group_name, pair, cancelled, subject, teacher, room)
            VALUES(?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(on_date, group_name, pair) DO UPDATE SET
                cancelled = excluded.cancelled,
                subject = excluded.subject,
                teacher = excluded.teacher,
                room = excluded.room
            """,
            (
                on_date,
                group_name,
                pair,
                int(cancelled),
                subject,
                canonicalize_lesson_teacher(teacher),
                canonicalize_room(room),
            ),
        )


def delete_pair_override(group_name: str, on_date: str, pair: int) -> None:
    with get_conn() as conn:
        conn.execute(
            """
            DELETE FROM lesson_overrides
            WHERE group_name = ? AND on_date = ? AND pair = ?
            """,
            (group_name, on_date, pair),
        )


def replace_day_overrides(
    group_name: str,
    on_date: str,
    pairs: list[dict],
    template: list[int],
) -> None:
    requested = {item["pair"] for item in pairs}
    with get_conn() as conn:
        conn.execute(
            "DELETE FROM lesson_overrides WHERE group_name = ? AND on_date = ?",
            (group_name, on_date),
        )
        conn.executemany(
            """
            INSERT INTO lesson_overrides(on_date, group_name, pair, cancelled, subject, teacher, room)
            VALUES(?, ?, ?, 0, ?, ?, ?)
            """,
            [
                (
                    on_date,
                    group_name,
                    item["pair"],
                    item["subject"],
                    canonicalize_lesson_teacher(item["teacher"]),
                    canonicalize_room(item["room"]),
                )
                for item in pairs
            ],
        )
        conn.executemany(
            """
            INSERT INTO lesson_overrides(on_date, group_name, pair, cancelled, subject, teacher, room)
            VALUES(?, ?, ?, 1, '', '', '')
            """,
            [(on_date, group_name, pair) for pair in template if pair not in requested],
        )


def delete_day_overrides(group_name: str, on_date: str) -> None:
    with get_conn() as conn:
        conn.execute(
            "DELETE FROM lesson_overrides WHERE group_name = ? AND on_date = ?",
            (group_name, on_date),
        )


def _pair_dict(row) -> dict:
    return {
        "pair": row["pair"],
        "subject": row["subject"],
        "teacher": canonicalize_lesson_teacher(row["teacher"]),
        "room": canonicalize_room(row["room"]),
    }
