import argparse
import json
import os
import sqlite3
import sys
import tempfile
from collections import Counter, defaultdict
from contextlib import closing
from datetime import date, datetime
from pathlib import Path

from extract import candidate, extract, fingerprint, read_attachments
from plan import build_plan, published_at

PARSER_VERSION = "2026-12-17-row-series-v1"

HERE = Path(__file__).resolve().parent
BACKEND = HERE.parent / "backend"
sys.path.insert(0, str(BACKEND))
from app.migrations import apply_migrations


def dumps(data):
    return json.dumps(data, ensure_ascii=False, sort_keys=True)


def open_database(path, apply):
    uri = path.resolve().as_uri() + ("?mode=rw" if apply else "?mode=ro")
    return sqlite3.connect(uri, uri=True, timeout=30)


def load_state(conn):
    if not conn.execute("SELECT 1 FROM sqlite_master WHERE name='max_schedule_posts'").fetchone():
        return {}
    return {source: (digest, json.loads(payload))
            for source, digest, payload in conn.execute("SELECT * FROM max_schedule_posts")}


def prepare(export, pdf_dir, previous, live, parser=extract):
    dump = json.loads(export.read_text())
    scope = dump.get("channel") or "https://max.ru/id9001015863_gos"
    posts, review = [], []
    sequence = dump["posts"] if dump.get("order") == "oldest-first" else reversed(dump["posts"])
    for order, post in enumerate(sequence):
        try:
            stamp = published_at(post, dump["exportedAt"]).isoformat()
        except (ValueError, KeyError) as exc:
            if candidate(post):
                review.append({"quote": post["text"][:300], "reason": str(exc)})
            continue
        posts.append((stamp, order, post))
    if live:
        latest = max((record["published"] for key, (_, record) in previous.items()
                      if key.startswith(scope + "|")), default=None)
        if not posts:
            raise ValueError("В выгрузке MAX не удалось определить даты публикаций")
        if latest and min(stamp for stamp, _, _ in posts) > latest:
            raise ValueError("Окно MAX не пересекается с последней обработанной выгрузкой. Увеличьте MAX_POST_LIMIT.")

    records = dict(previous)
    unnamed = defaultdict(list)
    identities = []
    for stamp, order, post in posts:
        attachments = read_attachments(post, export.parent, pdf_dir)
        digest = fingerprint(post, attachments)
        # Text and attachment names identify a post even when a download fails.
        identity = fingerprint(post, [(m, None, None) for m, _, _ in attachments])
        item = (stamp, order, post, attachments, digest, identity)
        if post.get("id") is not None:
            identities.append((f'{scope}|id:{post["id"]}', item))
        else:
            unnamed[stamp].append(item)

    older_by_stamp = defaultdict(dict)
    for key, value in previous.items():
        if key.startswith(f"{scope}|time:"):
            older_by_stamp[value[1]["published"]][key] = value

    for stamp, items in unnamed.items():
        prefix = f"{scope}|time:{stamp}"
        old = older_by_stamp.get(stamp, {})
        unmatched = set(old)
        pending = []
        seen = set()
        for item in items:
            _, _, post, attachments, digest, identity = item
            if (identity, digest) in seen:
                continue
            seen.add((identity, digest))
            matches = [key for key in unmatched if old[key][0] == digest]
            if not matches:
                matches = [key for key in unmatched if old[key][1].get("identity") == identity]
            if not matches and any(path is None for _, path, _ in attachments):
                names = [m.get("name") or m.get("type") for m, _, _ in attachments]
                matches = [key for key in unmatched if old[key][1]["files"] == names
                           and old[key][1]["text"] == post["text"]]
            if len(matches) == 1:
                key = matches[0]
                unmatched.remove(key)
                identities.append((key, item))
            else:
                pending.append(item)
        if len(pending) == len(unmatched) == 1 and len(items) == len(old):
            identities.append((unmatched.pop(), pending.pop()))
        for item in pending:
            if unmatched:
                if candidate(item[2]):
                    review.append({"published": stamp, "quote": item[2]["text"][:300],
                                   "reason": "Нельзя однозначно определить редакцию поста без ID MAX"})
                continue
            key = prefix if not old and len(items) == 1 else f"{prefix}#{item[5]}"
            if key in records or any(key == assigned for assigned, _ in identities):
                key = f"{prefix}#{item[4]}"
            identities.append((key, item))

    ranks = Counter()
    for key, (stamp, _, post, attachments, digest, identity) in sorted(identities, key=lambda x: x[1][1]):
        order = ranks[stamp]
        ranks[stamp] += 1
        old = records.get(key)
        if (old is not None and old[0] == digest and old[1]["published"] == stamp
                and old[1].get("parser_version") == PARSER_VERSION and not old[1]["result"]["problems"]
                and (old[1]["result"]["is_pdf"] or not any(c.get("review") for c in old[1]["result"]["changes"]))):
            records[key] = (digest, {**old[1], "identity": identity, "order": order})
            continue
        if old and any(path is None for _, path, _ in attachments):
            review.append({"id": key, "reason": "Вложение временно недоступно, используется последняя выгрузка"})
            continue
        selected = candidate(post)
        result = parser(post, attachments) if selected else {
            "header_date": None, "changes": [], "pdf_text": "", "is_pdf": False, "pdf_names": [], "problems": [],
        }
        records[key] = (digest, {
            "result": result, "published": stamp, "order": order, "identity": identity,
            "parser_version": PARSER_VERSION,
            "text": post["text"] if selected else "",
            "files": [media.get("name") or media.get("type") for media, _, _ in attachments],
            "visual": any(media.get("type") == "photo" for media, _, _ in attachments),
        })
    return records, review


def write_json(path, value):
    with tempfile.NamedTemporaryFile(mode="w", encoding="utf-8", dir=path.parent, delete=False) as handle:
        temp = Path(handle.name)
        try:
            handle.write(dumps(value) + "\n")
        except Exception:
            temp.unlink(missing_ok=True)
            raise
    try:
        temp.replace(path)
    finally:
        temp.unlink(missing_ok=True)


def cached_parser(post, attachments):
    # The cache can be shared by dry-run and apply. A failed request never enters it.
    selectors = [os.getenv(key) for key in ("MODEL_PROVIDER", "MODEL_NAME", "MODEL_ENDPOINT", "YANDEX_FOLDER_ID")]
    from hashlib import sha256
    from extract import SCHEMA, PROMPT
    key = sha256(dumps([PARSER_VERSION, selectors, SCHEMA, PROMPT, fingerprint(post, attachments)]).encode()).hexdigest()
    directory = Path(os.getenv("MAX_WORK_DIR", HERE / "work")) / "extractions"
    destination = directory / (key + ".json")
    if destination.exists():
        cached = json.loads(destination.read_text())
        if not any(item.get("review") for item in cached["changes"]):
            return cached
    def line_model(content):
        from extract import make_request
        line_key = sha256(dumps([PARSER_VERSION, selectors, content]).encode()).hexdigest()
        line_dir = Path(os.getenv("MAX_WORK_DIR", HERE / "work")) / "line-cache"
        line_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
        path = line_dir / (line_key + ".json")
        if path.exists():
            cached = json.loads(path.read_text())
            if not any(item.get("review") for item in cached["changes"]):
                return cached
        from jsonschema import validate
        response = make_request(content)
        validate(response, SCHEMA)
        if response.get("changes") and not any(item.get("review") for item in response["changes"]):
            write_json(path, response)
        return response
    result = extract(post, attachments, model=line_model)
    directory.mkdir(mode=0o700, parents=True, exist_ok=True)
    if not result["problems"] and not any(item.get("review") for item in result["changes"]):
        write_json(destination, result)
    return result


def import_posts(db, export, pdf_dir=None, *, apply=False, live=False, parser=cached_parser, from_date=None, to_date=None):
    if from_date and to_date and from_date > to_date:
        raise ValueError("Начало периода позже его окончания")
    def in_range(day):
        return (not from_date or day >= from_date) and (not to_date or day <= to_date)

    with closing(open_database(db, False)) as conn:
        initial = load_state(conn)
    records, unread = prepare(export, pdf_dir, initial, live, parser)
    conn = open_database(db, apply)
    try:
        if apply:
            apply_migrations(conn)
        conn.execute("BEGIN IMMEDIATE" if apply else "BEGIN")
        if load_state(conn) != initial:
            raise ValueError("Другой импорт обновил состояние. Повторите запуск.")
        overrides, decisions, reviews = build_plan(conn, {key: record for key, (_, record) in records.items()})
        existing = {}
        if conn.execute("SELECT 1 FROM sqlite_master WHERE name='max_schedule_overrides'").fetchone():
            for day, group, pair, cancelled, subject, teacher, room, sources in conn.execute(
                "SELECT * FROM max_schedule_overrides"
            ):
                existing[(day, group, pair)] = (cancelled, subject, teacher, room, sources)
        if conn.execute("SELECT 1 FROM sqlite_master WHERE name='max_schedule_day_events'").fetchone():
            for day, group, pair, cancelled, subject, teacher, room, sources in conn.execute(
                "SELECT * FROM max_schedule_day_events"
            ):
                existing[(day, group, pair)] = (cancelled, subject, teacher, room, sources)
        proposed = {
            key: (int(row["cancelled"]), *(row["values"].get(f) for f in ("subject", "teacher", "room")),
                  dumps(row["sources"]))
            for key, row in overrides.items()
        }
        affected = {key for key in existing.keys() | proposed.keys()
                    if in_range(key[0]) and existing.get(key) != proposed.get(key)}
        decisions = [row for row in decisions if in_range(row["date"])]
        reviews = [row for row in reviews if not row.get("date") or in_range(row["date"])]
        if apply:
            visible_changed = any(
                (existing[key][:4] if key in existing else None) !=
                (proposed[key][:4] if key in proposed else None) for key in affected
            )
            if visible_changed:
                conn.execute("""
                    INSERT INTO meta(key,value) VALUES ('revision', lower(hex(randomblob(16))))
                    ON CONFLICT(key) DO UPDATE SET value=excluded.value
                """)
            for key, (digest, record) in records.items():
                if initial.get(key) != (digest, record):
                    conn.execute(
                        "INSERT OR REPLACE INTO max_schedule_posts VALUES (?, ?, ?)", (key, digest, dumps(record)))
            for key in sorted(affected):
                table = "max_schedule_day_events" if key[2] == 0 else "max_schedule_overrides"
                if key in proposed:
                    conn.execute(f"INSERT OR REPLACE INTO {table} VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                                 (*key, *proposed[key]))
                else:
                    conn.execute(f"DELETE FROM {table} WHERE on_date=? AND group_name=? AND pair=?", key)
        conn.commit()
        return {
            "mode": "apply" if apply else "dry-run",
            "posts_new_or_edited": sum(initial.get(key) != item for key, item in records.items()),
            "pairs_changed": [{"date": date, "group": group, "pair": pair, "removed": (date, group, pair) not in proposed}
                              for date, group, pair in sorted(affected)],
            "decisions": decisions,
            "review": [*unread, *reviews],
        }
    finally:
        conn.close()


def load_env():
    path = HERE / ".env"
    if path.exists():
        for line in path.read_text().splitlines():
            if line.strip() and not line.lstrip().startswith("#"):
                key, value = line.split("=", 1)
                os.environ.setdefault(key.strip(), value.strip())


def main():
    load_env()
    args = argparse.ArgumentParser(description="Проверка и импорт замен из MAX")
    args.add_argument("export", type=Path)
    args.add_argument("--pdf-dir", type=Path)
    args.add_argument("--db", type=Path, default=os.getenv("DATABASE_PATH", BACKEND / "data/schedule.db"))
    args.add_argument("--apply", action="store_true")
    args.add_argument("--live", action="store_true")
    args.add_argument("--from-date", type=lambda value: date.fromisoformat(value).isoformat(),
                      default=os.getenv("MAX_REPLAY_FROM"))
    args.add_argument("--to-date", type=lambda value: date.fromisoformat(value).isoformat())
    args.add_argument("--report", type=Path, help="Сохранить полный JSON-отчёт")
    args.add_argument("--summary", action="store_true", help="Краткая сводка для фоновой службы")
    options = args.parse_args()
    try:
        result = import_posts(options.db, options.export, options.pdf_dir, apply=options.apply, live=options.live,
                              from_date=options.from_date, to_date=options.to_date)
        if options.report:
            write_json(options.report, result)
        if options.summary:
            result = {
                "mode": result["mode"],
                "posts_new_or_edited": result["posts_new_or_edited"],
                "pairs_changed": len(result["pairs_changed"]),
                "review_count": len(result["review"]),
            }
        print(json.dumps(result, ensure_ascii=False, indent=None if options.summary else 2))
    except Exception as exc:
        print(f"Импорт прерван ({datetime.now().astimezone().isoformat()}): {exc}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
