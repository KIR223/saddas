import json
import os
import shutil
import sqlite3
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from extract import (
    candidate, cancel_all_line, dash_instruction, dash_pairs, extract, read_excel,
    read_pdf, table_changes, text_dash_only,
)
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
        self.assertTrue(cancel_all_line("-"))
        self.assertEqual(dash_instruction("-"), "all")
        self.assertTrue(text_dash_only("БО-254\n-"))
        self.assertTrue(text_dash_only("КС-258 -"))
        self.assertTrue(candidate({"text": "БО-254\n-", "media": []}))
        self.assertTrue(candidate({"text": "КС-258 —", "media": []}))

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

    def test_group_bare_dash_cancels_all_template_pairs(self):
        with sqlite3.connect(self.db) as conn:
            conn.executemany(
                "INSERT INTO lessons (group_name, day, pair, week, subject, teacher, room) "
                "VALUES ('БО-254', 'Пятница', ?, 'red', 'Предмет', 'Учитель', '100')",
                [(1,), (3,), (4,)],
            )
        post = {"id": "all", "publicationDate": "2026-12-10", "displayTime": "19:00", "text": "БО-254\n-"}
        self.assertEqual(extract(post, [], model=lambda _: self.fail("unexpected model call"))["changes"], [])
        report = self.run_import([post], {}, True)
        self.assertFalse(report["review"])
        self.assertEqual(
            {(row["pair"], row["removed"]) for row in report["pairs_changed"]},
            {(1, False), (2, False), (3, False), (4, False)},
        )
        with sqlite3.connect(self.db) as conn:
            rows = conn.execute(
                "SELECT pair, cancelled, subject FROM max_schedule_overrides WHERE on_date='2026-12-11' ORDER BY pair"
            ).fetchall()
        self.assertEqual(rows, [(1, 1, None), (2, 1, None), (3, 1, None), (4, 1, None)])
        with patch.dict(os.environ, {"DATABASE_PATH": str(self.db)}):
            pairs, custom = resolve_day("БО-254", "Пятница", "red", "2026-12-11")
        self.assertTrue(custom)
        self.assertEqual(pairs, [])

        # Inline form and a later restore for one pair must not keep the whole day cancelled.
        restore = {"id": "one", "publicationDate": "2026-12-10", "displayTime": "19:40",
                   "text": "БО-254\n2 Алгебра Иванов 201"}
        self.run_import([
            restore,
            {"id": "inline", "publicationDate": "2026-12-10", "displayTime": "19:10", "text": "БО-254 -"},
        ], {
            "one": change("БО-254", [2], "2 Алгебра Иванов 201",
                          subject="Алгебра", teacher="Иванов", room="201"),
        }, True)
        with sqlite3.connect(self.db) as conn:
            rows = {
                pair: (cancelled, subject)
                for pair, cancelled, subject in conn.execute(
                    "SELECT pair, cancelled, subject FROM max_schedule_overrides WHERE on_date='2026-12-11'"
                )
            }
        self.assertEqual(rows[2], (0, "Алгебра"))
        self.assertEqual(rows[1], (1, None))
        with patch.dict(os.environ, {"DATABASE_PATH": str(self.db)}):
            pairs, _ = resolve_day("БО-254", "Пятница", "red", "2026-12-11")
        self.assertEqual([p["pair"] for p in pairs], [2])
        self.assertEqual(pairs[0]["subject"], "Алгебра")

    def test_model_cannot_add_ungrounded_extra_pairs_beside_dashes(self):
        text = "БО-254\n2-\n3 Математика Невидомская 302"
        invented = change("БО-254", [5], "5 История Дроздов 7",
                          subject="История", teacher="Дроздов", room="7")
        real = change("БО-254", [3], "3 Математика Невидомская 302",
                      subject="Математика", teacher="Невидомская", room="302")
        junk = {"id": "junk", "publicationDate": "2026-12-11", "displayTime": "10:00", "text": text}
        report = self.run_import([junk], {"junk": invented})
        # Invented pair 5 is dropped; dash cancel for pair 2 still applies.
        self.assertEqual(
            {(row["pair"], row.get("action")) for row in report["decisions"]},
            {(2, "cancel")},
        )
        good = {"id": "good", "publicationDate": "2026-12-11", "displayTime": "10:05", "text": text}
        report = self.run_import([good], {"good": real}, True)
        self.assertEqual(
            {(row["pair"], row["action"]) for row in report["decisions"]},
            {(2, "cancel"), (3, "update")},
        )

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

    def test_pdf_empty_windows_are_cancellations(self):
        sample = Path("/home/ubuntu/.cursor/projects/workspace/uploads/16.12_6bab.pdf")
        if not sample.is_file():
            self.skipTest("Нет образца PDF распоряжения")
        text, images = read_pdf(sample)
        self.assertEqual(images, [])
        changes = table_changes(text)
        self.assertIsNotNone(changes)
        cancels = {(row["group"], tuple(row["pairs"])) for row in changes if row["action"] == "cancel"}
        self.assertIn(("МХ-257", (1, 2, 3)), cancels)
        self.assertIn(("РТ-262", (3, 4, 5)), cancels)
        self.assertIn(("АГ-246", (3, 4, 5)), cancels)
        self.assertIn(("ПЭ-269", (4,)), cancels)
        updates = [row for row in changes if row["action"] == "update"]
        self.assertTrue(any(row["group"] == "КС-268" and row["pairs"] == [1, 2] for row in updates))

        # Import applies PDF window cancels without calling the model.
        for group, pairs in (("МХ-257", (1, 2, 3)), ("РТ-262", (3,))):
            with sqlite3.connect(self.db) as conn:
                for pair in pairs:
                    conn.execute(
                        "INSERT INTO lessons (group_name, day, pair, week, subject, teacher, room) "
                        "VALUES (?, 'Среда', ?, 'green', 'Предмет', 'Учитель', '100')",
                        (group, pair),
                    )
                conn.execute("INSERT OR IGNORE INTO groups(code) VALUES (?)", (group,))
        pdf_dir = self.directory / "pdfs"
        pdf_dir.mkdir()
        target = pdf_dir / "16.12.pdf"
        target.write_bytes(sample.read_bytes())
        post = {
            "id": "pdf", "publicationDate": "2026-12-15", "displayTime": "18:00",
            "text": "Распоряжение",
            "media": [{"type": "file", "name": "16.12.pdf", "savedAs": "16.12.pdf"}],
        }
        self.dump.write_text(json.dumps({"exportedAt": "2026-12-15T15:00:00Z", "posts": [post]}))
        report = import_posts(
            self.db, self.dump, pdf_dir, apply=True,
            parser=lambda post, attachments: extract(post, attachments, model=lambda _: self.fail("model")),
        )
        cancelled = {
            (row["group"], row["pair"])
            for row in report["decisions"] if row["action"] == "cancel"
        }
        # PDF cancels 1,2,3 then restores/replaces pair 3 and adds pair 4.
        self.assertTrue({("МХ-257", 1), ("МХ-257", 2), ("МХ-257", 3)}.issubset(cancelled))
        self.assertIn(("РТ-262", 3), cancelled)
        with patch.dict(os.environ, {"DATABASE_PATH": str(self.db)}):
            pairs, custom = resolve_day("МХ-257", "Среда", "green", "2026-12-16")
        self.assertTrue(custom)
        by_pair = {row["pair"]: row for row in pairs}
        self.assertNotIn(1, by_pair)
        self.assertNotIn(2, by_pair)
        self.assertEqual(by_pair[3]["subject"], "Компьютерная графика")
        self.assertEqual(by_pair[4]["subject"], "ТОХТ")

    def test_excel_disposition_empty_pair_is_cancel(self):
        try:
            from openpyxl import Workbook
        except ImportError:
            self.skipTest("openpyxl не установлен")

        path = self.directory / "order.xlsx"
        book = Workbook()
        sheet = book.active
        sheet.append(["Группа", "Пара", "Замена", "", ""])
        sheet.append(["", "", "Дисциплина", "Преподаватель", "ауд"])
        sheet.append(["МХ-257", "5", "", "", ""])
        sheet.append(["КС-258", "3,4", "ОАиПр", "Леонов", "403"])
        book.save(path)
        text, changes = read_excel(path)
        self.assertIn("Таблицы:", text)
        self.assertEqual(
            [(row["group"], row["pairs"], row["action"]) for row in changes],
            [("МХ-257", [5], "cancel"), ("КС-258", [3, 4], "update")],
        )
        with sqlite3.connect(self.db) as conn:
            conn.execute(
                "INSERT INTO lessons (group_name, day, pair, week, subject, teacher, room) "
                "VALUES ('МХ-257', 'Пятница', 5, 'red', 'Предмет', 'Учитель', '100')"
            )
            conn.execute("INSERT OR IGNORE INTO groups(code) VALUES ('МХ-257')")
            conn.execute("INSERT OR IGNORE INTO groups(code) VALUES ('КС-258')")
            conn.execute(
                "INSERT INTO lessons (group_name, day, pair, week, subject, teacher, room) "
                "VALUES ('КС-258', 'Пятница', 3, 'red', 'Старое', 'Учитель', '100')"
            )
            conn.execute(
                "INSERT INTO lessons (group_name, day, pair, week, subject, teacher, room) "
                "VALUES ('КС-258', 'Пятница', 4, 'red', 'Старое', 'Учитель', '100')"
            )
        xdir = self.directory / "files"
        xdir.mkdir()
        (xdir / "order.xlsx").write_bytes(path.read_bytes())
        post = {
            "id": "xls", "publicationDate": "2026-12-10", "displayTime": "19:00",
            "text": "",
            "media": [{"type": "file", "name": "order.xlsx", "savedAs": "order.xlsx"}],
        }
        self.dump.write_text(json.dumps({"exportedAt": "2026-12-11T12:00:00Z", "posts": [post]}))
        report = import_posts(
            self.db, self.dump, xdir, apply=True,
            parser=lambda post, attachments: extract(post, attachments, model=lambda _: self.fail("model")),
        )
        self.assertFalse(report["review"])
        self.assertEqual(
            {(row["group"], row["pair"], row["action"]) for row in report["decisions"]},
            {("МХ-257", 5, "cancel"), ("КС-258", 3, "update"), ("КС-258", 4, "update")},
        )

    def test_model_receives_one_source_line_and_reports_unparsed_line(self):
        def model(content):
            text = content[0]["text"]
            self.assertEqual(len(text.splitlines()),2)
            line = text.splitlines()[1]
            if "КПР" in line:
                return {"header_date":None,"changes":[change("wrong", [1], "wrong",subject="КПР",teacher="Юрко",room="313")]}
            return {"header_date":None,"changes":[]}
        result = extract({"text":"ЮР-2513/1,2\n1КПР Юрко 313\n2 неизвестная запись"}, [], model=model)
        self.assertEqual([x["group"] for x in result["changes"]], ["ЮР-2513/1","ЮР-2513/2"])
        self.assertEqual(len(result["problems"]),2)
        self.assertTrue(result["partial"])

    def test_daytime_pdf_series_and_empty_cells(self):
        pdf = self.directory / "14.12.pdf"
        import pymupdf
        doc = pymupdf.open()
        doc.new_page()
        doc.save(pdf)
        # Verify parsing directly from the extracted row layout, including footer.
        from extract import table_changes, group_blocks
        tables = [
            [["Группа", "Пара", "Замена", None, ""],
             [None, None, "Дисциплина", "Преподаватель", "ауд"],
             ["БО-254", "2,3", "", "", ""],
             ["", "4", "История", "Петров", ""]],
            [["", "", "", "Окно"]],
        ]
        rows = table_changes("Таблицы: " + json.dumps(tables))
        self.assertEqual([(r["action"], r["pairs"]) for r in rows], [("cancel", [2,3]), ("update", [4])])
        self.assertEqual(list(group_blocks("ЮР-2513/1,2\n6 БЖ Грук 215")),
                         [(1,"ЮР-2513/1","6 БЖ Грук 215"), (1,"ЮР-2513/2","6 БЖ Грук 215")])
        from plan import choose_date
        record = {"published": "2026-12-13T14:56:00+03:00", "order": 0, "text": "БО-254\n2 История",
                  "visual": False, "result": {"is_pdf": False, "header_date": None}}
        target, reason = choose_date(record, change("БО-254",[2],"2 История",subject="История"),
                                    [(("2026-12-13T12:41:00+03:00",0), __import__("datetime").date(2026,12,14))])
        self.assertEqual(target.isoformat(), "2026-12-14")
        self.assertEqual(reason,"дата последнего PDF")

    def test_pdf_filename_overrides_stale_heading(self):
        from plan import choose_date
        result = {"is_pdf": True, "header_date": "15.12", "pdf_names": ["17.12"],
                  "pdf_text": "на 15 декабря 2026 года Группа"}
        record = {"published": "2026-12-16T16:18:00+03:00", "order": 0,
                  "text": "17.12.pdf", "visual": False, "result": result}
        target, _ = choose_date(record, {**change("БО-254", [2], "2 История", subject="История"),
                                         "date": "15.12"}, [])
        self.assertEqual(target.isoformat(), "2026-12-17")

    def test_unnumbered_practice_is_separate_dated_event(self):
        tables = [[["Группа", "Пара", "Замена", "", ""],
                   ["", "", "Дисциплина", "Преподаватель", "ауд"],
                   ["БО-254", "", "Производственная практика", "Юдина", "215"]]]
        pdf_text = "Таблицы: " + json.dumps(tables)
        rows = table_changes(pdf_text)
        self.assertEqual(rows[0]["pairs"], [])
        self.assertEqual(rows[0]["room"], "215")
        (self.directory / "11.12.pdf").write_bytes(b"%PDF-test")
        post = {"id": "practice", "publicationDate": "2026-12-10", "displayTime": "16:00",
                "text": "", "media": [{"type": "file", "name": "11.12.pdf", "savedAs": "11.12.pdf"}]}
        self.dump.write_text(json.dumps({"exportedAt": "2026-12-11T12:00:00Z", "posts": [post]}))
        parser = lambda *_: {"is_pdf": True, "pdf_names": ["11.12"], "pdf_text": pdf_text,
                             "header_date": None, "structured_pdf": True, "changes": rows, "problems": []}
        report = import_posts(self.db, self.dump, apply=True, parser=parser,
                              from_date="2026-12-11", to_date="2026-12-11")
        self.assertEqual(report["review"], [])
        with sqlite3.connect(self.db) as conn:
            self.assertEqual(conn.execute("SELECT pair,subject,teacher,room FROM max_schedule_day_events").fetchall(),
                             [(0, "Производственная практика", "Юдина", "215")])
            self.assertEqual(conn.execute("SELECT count(*) FROM max_schedule_overrides").fetchone()[0], 0)
        with patch.dict(os.environ, {"DATABASE_PATH": str(self.db)}):
            pairs, _ = resolve_day("БО-254", "Пятница", "red", "2026-12-11")
        self.assertEqual([p["pair"] for p in pairs], [0, 2])
        self.assertTrue(pairs[0]["day_event"])
        self.assertEqual(import_posts(self.db, self.dump, apply=True, parser=parser)["pairs_changed"], [])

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
                            d["date_reason"] == "дата последнего PDF" for d in decisions))
        self.assertTrue(any(d["date"] == "2026-12-11" and d["group"] == "БО-254" and
                            d["date_reason"] == "дата последнего PDF" for d in decisions))
        self.assertTrue(any(d["date"] == "2026-12-07" and d["date_reason"] == "явная дата"
                            for d in [*decisions, *report["review"]]))
