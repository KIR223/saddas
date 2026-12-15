import unittest

from app.catalog import (
    canonicalize_lesson_teacher,
    canonicalize_room,
    room_names,
    teacher_matches,
    teacher_names,
)


class CatalogTest(unittest.TestCase):
    def test_teachers_drop_extra_dots_and_spaces(self):
        names = teacher_names(
            [
                "Проценко Н.В Леонов А.С",
                "Башилова Ю.А",
                "Башилова Ю.А.",
                "Башилова  Ю.А..",
                "Иванов  И.  И.",
                "Иванов И.И..",
                "Кидалова О.В Цветкова А.В.",
            ]
        )
        self.assertEqual(
            names,
            [
                "Башилова Ю.А.",
                "Иванов И.И.",
                "Кидалова О.В.",
                "Леонов А.С.",
                "Проценко Н.В.",
                "Цветкова А.В.",
            ],
        )

    def test_rooms_split_and_ignore_case(self):
        names = room_names(["502, 204", " 307 ", "С/З", "с/з", "204"])
        self.assertEqual(names, ["204", "307", "502", "С/З"])

    def test_lesson_teacher_matches_catalog_form(self):
        self.assertEqual(canonicalize_lesson_teacher("Башилова Ю.А"), "Башилова Ю.А.")
        self.assertEqual(
            canonicalize_lesson_teacher("Проценко Н.В Леонов А.С"),
            "Проценко Н.В. Леонов А.С.",
        )
        self.assertEqual(canonicalize_room("502\n204"), "502, 204")
        self.assertEqual(canonicalize_room(" 307 "), "307")

    def test_teacher_matches_max_surname_only_values(self):
        self.assertTrue(teacher_matches("Леонов А.С.", "Леонов"))
        self.assertTrue(teacher_matches("Леонов А.С.", "Леонов А."))
        self.assertTrue(teacher_matches("Леонов А.С.", "Леонов А.С."))
        self.assertFalse(teacher_matches("Леонов А.С.", "Леонов Б.В."))
        self.assertFalse(teacher_matches("Иванов И.И.", "Леонов"))
        self.assertTrue(teacher_matches("Проценко Н.В.", "Проценко Н.В Леонов А.С"))


if __name__ == "__main__":
    unittest.main()