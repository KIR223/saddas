"""Уникальные кабинеты и преподаватели из текста занятий."""

import re
from collections.abc import Iterable

_SURNAME = r"[А-ЯЁA-Z][а-яёa-z]+(?:-[А-ЯЁA-Z][а-яёa-z]+)?"
_INITIAL = r"[А-ЯЁA-Z](?![а-яёa-z])\s*\.*"
_PERSON = re.compile(rf"{_SURNAME}(?:\s+{_INITIAL}(?:\s*{_INITIAL}){{0,2}})?")


def room_names(values: Iterable[str]) -> list[str]:
    found: dict[str, str] = {}
    for value in values:
        for part in re.split(r"[,;\n]+", value):
            name = part.strip()
            if not name:
                continue
            key = name.casefold()
            found.setdefault(key, name)
    return sorted(found.values(), key=str.casefold)


def teacher_names(values: Iterable[str]) -> list[str]:
    found: dict[str, str] = {}
    for value in values:
        for name in split_teachers(value):
            found.setdefault(name.casefold(), name)
    return sorted(found.values(), key=str.casefold)


def split_teachers(value: str) -> list[str]:
    names: list[str] = []
    for match in _PERSON.finditer(value or ""):
        name = canonicalize_teacher(match.group(0))
        if name:
            names.append(name)
    return names


def canonicalize_teacher(value: str) -> str:
    text = " ".join(value.split())
    text = re.sub(r"\s*\.+\s*", ".", text).strip(".")
    if not text:
        return ""
    surname, _, rest = text.partition(" ")
    letters = [char.upper() for char in rest if char.isalpha()]
    if not letters:
        return surname
    return f"{surname} {'.'.join(letters)}."


def canonicalize_lesson_teacher(value: str) -> str:
    names = split_teachers(value)
    if names:
        return " ".join(names)
    return " ".join((value or "").split())


def canonicalize_room(value: str) -> str:
    parts = []
    for part in re.split(r"[,;\n]+", value or ""):
        name = " ".join(part.split())
        if name:
            parts.append(name)
    return ", ".join(parts)


def _initials(value: str) -> str:
    return "".join(char for char in value.upper() if char.isalpha())


def teacher_matches(account_name: str, lesson_teacher: str) -> bool:
    """Match a bound teacher account to a lesson teacher string.

    MAX often writes only the surname («Леонов»), while accounts keep initials
    («Леонов А.С.»). Surname-only values and compatible initials must still match.
    """
    account = canonicalize_teacher(account_name)
    if not account:
        return False
    names = split_teachers(lesson_teacher)
    if not names:
        fallback = canonicalize_teacher(lesson_teacher)
        names = [fallback] if fallback else []
    account_surname, _, account_rest = account.partition(" ")
    account_key = account.casefold()
    account_surname_key = account_surname.casefold()
    account_initials = _initials(account_rest)
    for name in names:
        if name.casefold() == account_key:
            return True
        surname, _, rest = name.partition(" ")
        if surname.casefold() != account_surname_key:
            continue
        if not rest or not account_rest:
            return True
        lesson_initials = _initials(rest)
        if account_initials.startswith(lesson_initials) or lesson_initials.startswith(account_initials):
            return True
    return False
