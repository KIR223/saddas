import json
import os
import shutil
import sqlite3
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from extract import candidate, dash_pairs, extract
from service import BACKEND, import_posts
from app.db import resolve_day
from app.migrations import apply_migrations

FIELDS = ("subject", "teacher", "room")


def change(group, pairs, quote, **fields):
    return {"date": None, "group": group, "subgroup": None, "pairs": pairs, "action": "update",
            **dict.fromkeys(FIELDS), **fields, "changed": list(fields), "quote": quote, "review": False}


def offline_parser(post, attachments):
    def answer(content):
        if attachments:
            text = content[0]["text"].split("Таблицы: ", 1)[1].splitlines()[0]
            row = json.loads(text)[0][2]
            group, pairs, subject, teacher, room = row
            return {"header_date": None, "changes": [
                change(group, list(map(int, pairs.split(","))), " ".join(row[1:]),
                       subject=subject, teacher=teacher, room=room)]}
        known = {
            "КС-258": ("2 ИТ Леонов 403", [change("КС-258", [2], "2 ИТ Леонов 403", subject="ИТ", teacher="Леонов", room="403")]),
            "БО-254": ("2 математика Невидомская", [change("БО-254", [2], "2 математика Невидомская", subject="математика", teacher="Невидомская")]),
            "ТМ-261": ("3 математика Перемета 505", [change("ТМ-261", [3], "3 математика Перемета 505", subject="математика")]),
        }
        for group, (quote, changes) in known.items():
            if group in post["text"] and quote in post["text"]:
                return {"header_date": None, "changes": changes}
        return {"header_date": None, "changes": []}
    return extract(post, attachments, model=answer)


class ImportTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.directory = Path(self.temp.name)
        self.db = self.directory / "db.sqlite"
        with sqlite3.connect(self.db) as conn:
            apply_migrations(conn)
            conn.executemany("INSERT INTO lessons (group_name, day, pair, week, subject, teacher, room)"
                             " VALUES (?, 'Пятница', 2, 'red', 'Литература', 'Преподаватель', '111')",
                             [(group,) for group in ("БО-254", "ЮР-2413/1", "ЮР-2413/2")])
            conn.execute("INSERT INTO groups(code) SELECT DISTINCT group_name FROM lessons")
        self.dump = self.directory / "posts.json"

    def run_import(self, posts, responses, apply=False):
        self.dump.write_text(json.dumps({"exportedAt": "2026-12-11T12:00:00Z", "posts": posts}))
        return import_posts(self.db, self.dump, apply=apply, parser=lambda post, attachments: extract(
            post, attachments, model=lambda _: {"header_date": None, "changes": [responses[post["id"]]]}))

    def test_dry_run_apply_and_edit_replay(self):
        early = {"id": "early", "publicationDate": "2026-12-11", "displayTime": "09:00", "text": "БО-254\n2 Алгебра 401"}
        late = {"id": "late", "publicationDate": "2026-12-11", "displayTime": "11:00", "text": "БО-254\n2 аудитория 402"}
        responses = {"early": change("БО-254", [2], "2 Алгебра 401", subject="Алгебра", room="401"),
                     "late": change("БО-254", [2], "2 аудитория 402", room="402")}
        posts = [late, early]
        with sqlite3.connect(self.db) as conn:
            conn.execute("INSERT INTO lesson_overrides(on_date, group_name, pair, cancelled) VALUES (?, ?, ?, ?)",
                         ("2026-12-11", "БО-254", 2, 1))
        original = self.db.read_bytes()
        self.assertEqual(len(self.run_import(posts, responses)["pairs_changed"]), 1)
        self.assertEqual(self.db.read_bytes(), original)
        self.assertEqual(self.run_import(posts, responses, True)["posts_new_or_edited"], 2)
        self.assertEqual(self.run_import(posts, {}, True)["pairs_changed"], [])
        edited = {**early, "text": "БО-254\n2 Геометрия"}
        responses["early"] = change("БО-254", [2], "2 Геометрия", subject="Геометрия")
        self.run_import([late, edited], responses, True)
        with patch.dict(os.environ, {"DATABASE_PATH": str(self.db)}):
            pairs, custom = resolve_day("БО-254", "Пятница", "red", "2026-12-11")
        actual = next(pair for pair in pairs if pair["pair"] == 2)
        self.assertTrue(custom)
        self.assertTrue(actual["replaced"])
        self.assertEqual(actual["original"]["subject"], "Литература")
        self.assertEqual((actual["subject"], actual["room"]), ("Геометрия", "402"))
        with sqlite3.connect(self.db) as conn:
            sources = json.loads(conn.execute("SELECT sources FROM max_schedule_overrides").fetchone()[0])
            self.assertTrue(sources["room"]["id"].endswith("id:late"))

    def test_ambiguous_subgroup_is_reviewed_and_dash_is_cancelled(self):
        first = {"id": "1", "publicationDate": "2026-12-11", "displayTime": "10:00", "text": "ЮР-2413\n2 Право"}
        second = {**first, "id": "2", "text": "БО-254\n2-"}
        report = self.run_import([second, first], {
            "1": change("ЮР-2413", [2], "2 Право", subject="Право"),
            "2": {**change("БО-254", [2], "2-"), "action": "cancel"},
        })
        self.assertEqual(report["pairs_changed"], [
            {"date": "2026-12-11", "group": "БО-254", "pair": 2, "removed": False},
        ])
        self.assertEqual(report["decisions"][0]["action"], "cancel")
        self.assertEqual(len(report["review"]), 1)
        self.assertFalse(candidate({"text": "1 место — студент группы БО-254", "media": [{"type": "photo"}]}))

    def test_dash_ranges_do_not_need_model_and_later_update_can_restore(self):
        for line, expected in {
            "5 -": [5], "1,2–": [1, 2], "4-5-": [4, 5],
            "1-Русский язык Рынковенко 206": [], "1-4": [], "-": [], "13-": [],
        }.items():
            self.assertEqual(dash_pairs(line), expected, line)
            if expected:
                self.assertTrue(candidate({"text": f"БО-254\n{line}"}), line)

        earlier = {"id": "cancel", "publicationDate": "2026-12-10", "displayTime": "19:00",
                   "text": "БО-254\n2,4-\n5-6-"}
        later = {**earlier, "id": "restore", "displayTime": "19:30",
                 "text": "БО-254\n2-Русский язык Рынковенко 206"}
        self.assertEqual(extract(earlier, [], model=lambda _: self.fail("unexpected model call"))["changes"], [])
        report = self.run_import([later, earlier], {
            "restore": change("БО-254", [2], "2-Русский язык Рынковенко 206",
                              subject="Русский язык", teacher="Рынковенко", room="206"),
        }, True)
        self.assertFalse(report["review"])
        with sqlite3.connect(self.db) as conn:
            rows = conn.execute("SELECT on_date, pair, cancelled, subject FROM max_schedule_overrides ORDER BY pair")
            self.assertEqual(rows.fetchall(), [
                ("2026-12-11", 2, 0, "Русский язык"),
                ("2026-12-11", 4, 1, None),
                ("2026-12-11", 5, 1, None),
                ("2026-12-11", 6, 1, None),
            ])

    def test_equal_times_added_slots_and_date_scope(self):
        def post(body, stamp="16:00", day="2026-12-10"):
            return {"publicationDate": day, "displayTime": stamp, "text": body}

        posts = [post("БО-254\n3 История Дроздов 7"), post("БО-254\n4 Физика Антонов 8")]
        responses = {
            posts[0]["text"]: change("БО-254", [3], "3 История Дроздов 7",
                                     subject="История", teacher="Дроздов", room="7"),
            posts[1]["text"]: change("БО-254", [4], "4 Физика Антонов 8",
                                     subject="Физика", teacher="Антонов", room="8"),
        }
        def parser(post, attachments):
            return extract(post, attachments, model=lambda _: {
                "header_date": None, "changes": [{**responses[post["text"]], "changed": []}],
            })
        self.dump.write_text(json.dumps({"exportedAt": "2026-12-11T12:00:00Z", "posts": posts}))
        with sqlite3.connect(self.db) as conn:
            conn.execute("INSERT INTO max_schedule_overrides VALUES ('2026-12-01', 'БО-254', 1, 0, 'Старая', NULL, NULL, '{}')")
        result = import_posts(self.db, self.dump, apply=True, live=True, parser=parser,
                              from_date="2026-12-10", to_date="2026-12-12")
        self.assertEqual(len(result["pairs_changed"]), 2)
        self.assertEqual({row["date"] for row in result["pairs_changed"]}, {"2026-12-11"})
        retry = import_posts(self.db, self.dump, apply=True, live=True, parser=parser,
                             from_date="2026-12-10", to_date="2026-12-12")
        self.assertEqual(retry["pairs_changed"], [])
        with sqlite3.connect(self.db) as conn:
            self.assertEqual(conn.execute("SELECT COUNT(*) FROM max_schedule_posts").fetchone()[0], 2)
            self.assertEqual(conn.execute("SELECT subject FROM max_schedule_overrides WHERE on_date='2026-12-01'").fetchone()[0],
                             "Старая")
        with patch.dict(os.environ, {"DATABASE_PATH": str(self.db)}):
            pairs, _ = resolve_day("БО-254", "Пятница", "red", "2026-12-11")
        actual = {row["pair"]: row for row in pairs}
        self.assertEqual(actual[3]["subject"], "История")
        self.assertTrue(actual[3]["replaced"])
        self.assertEqual(actual[4]["subject"], "Физика")

    @unittest.skipUnless(os.getenv("MAX_SAMPLE_EXPORT"), "Требуется исходная выгрузка MAX")
    def test_supplied_export_and_four_pdfs(self):
        export = Path(os.environ["MAX_SAMPLE_EXPORT"])
        shutil.copyfile(Path(os.getenv("MAX_SAMPLE_DATABASE", BACKEND / "data/schedule.db")), self.db)
        with sqlite3.connect(self.db) as conn:
            apply_migrations(conn)
        raw = json.loads(export.read_text())
        self.assertEqual(len(raw["posts"]), 50)
        self.assertFalse(candidate(raw["posts"][0]))
        pdfs = export.parent / "max-pdfs"
        report = import_posts(self.db, export, pdfs, parser=offline_parser)
        decisions = report["decisions"]
        self.assertEqual({d["date"] for d in decisions if d["files"]},
                         {"2026-12-08", "2026-12-09", "2026-12-10", "2026-12-11"})
        self.assertTrue(any(d["date"] == "2026-12-11" and d["group"] == "КС-258" and
                            d["date_reason"] == "вечернее распоряжение той же серии" for d in decisions))
        self.assertTrue(any(d["date"] == "2026-12-11" and d["group"] == "БО-254" and
                            d["date_reason"] == "время публикации по Москве" for d in decisions))
        self.assertTrue(any(d["date"] == "2026-12-07" and d["date_reason"] == "явная дата"
                            for d in [*decisions, *report["review"]]))
