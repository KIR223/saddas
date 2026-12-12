import argparse
import json
import os
import sqlite3
import sys
import tempfile
from collections import Counter
from contextlib import closing
from datetime import datetime
from pathlib import Path

from extract import candidate, extract, fingerprint, read_attachments
from plan import build_plan, published_at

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
    unnamed_counts = Counter(stamp for stamp, _, post in posts if post.get("id") is None)
    if live:
        latest = max((record["published"] for key, (_, record) in previous.items()
                      if key.startswith(scope + "|")), default=None)
        if not posts:
            raise ValueError("В выгрузке MAX не удалось определить даты публикаций")
        if latest and min(stamp for stamp, _, _ in posts) > latest:
            raise ValueError("Окно MAX не пересекается с последней обработанной выгрузкой. Увеличьте MAX_POST_LIMIT.")
    records = dict(previous)
    for stamp, order, post in posts:
        attachments = read_attachments(post, export.parent, pdf_dir)
        digest = fingerprint(post, attachments)
        if post.get("id") is not None:
            key = f'{scope}|id:{post["id"]}'
        elif unnamed_counts[stamp] == 1 and not any(
            old.startswith(f"{scope}|time:{stamp}#") for old in previous
        ):
            key = f"{scope}|time:{stamp}"
        elif live:
            if candidate(post):
                review.append({"published": stamp, "quote": post["text"], "reason": "В MAX нет ID для постов с одинаковым временем"})
            continue
        else:
            key = f"{scope}|time:{stamp}#{digest}"
        old = records.get(key)
        if old is not None and old[0] == digest and old[1]["published"] == stamp:
            continue
        if live and old and any(path is None for _, path, _ in attachments):
            review.append({"id": key, "reason": "Вложение временно недоступно, используется последняя выгрузка"})
            continue
        selected = candidate(post)
        result = parser(post, attachments) if selected else {
            "header_date": None, "changes": [], "pdf_text": "", "is_pdf": False, "pdf_names": [], "problems": [],
        }
        records[key] = (digest, {
            "result": result, "published": stamp, "order": old[1]["order"] if old else order,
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
    key = sha256(dumps([selectors, SCHEMA, PROMPT, fingerprint(post, attachments)]).encode()).hexdigest()
    directory = Path(os.getenv("MAX_WORK_DIR", HERE / "work")) / "extractions"
    destination = directory / (key + ".json")
    if destination.exists():
        return json.loads(destination.read_text())
    result = extract(post, attachments)
    directory.mkdir(mode=0o700, parents=True, exist_ok=True)
    write_json(destination, result)
    return result


def import_posts(db, export, pdf_dir=None, *, apply=False, live=False, parser=cached_parser):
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
        proposed = {
            key: (int(row["cancelled"]), *(row["values"].get(f) for f in ("subject", "teacher", "room")),
                  dumps(row["sources"]))
            for key, row in overrides.items()
        }
        affected = {key for key in existing.keys() | proposed.keys() if existing.get(key) != proposed.get(key)}
        if apply:
            for key, (digest, record) in records.items():
                if initial.get(key) != (digest, record):
                    conn.execute(
                        "INSERT OR REPLACE INTO max_schedule_posts VALUES (?, ?, ?)", (key, digest, dumps(record)))
            for key in sorted(affected):
                if key in proposed:
                    conn.execute("INSERT OR REPLACE INTO max_schedule_overrides VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                                 (*key, *proposed[key]))
                else:
                    conn.execute("DELETE FROM max_schedule_overrides WHERE on_date=? AND group_name=? AND pair=?", key)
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
    args.add_argument("--report", type=Path, help="Сохранить полный JSON-отчёт")
    args.add_argument("--summary", action="store_true", help="Краткая сводка для фоновой службы")
    options = args.parse_args()
    try:
        result = import_posts(options.db, options.export, options.pdf_dir, apply=options.apply, live=options.live)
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
