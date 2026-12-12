import re
from collections import Counter
from datetime import date, datetime, time, timedelta
from zoneinfo import ZoneInfo

from extract import DASH, GROUP, HEADER

MOSCOW = ZoneInfo("Europe/Moscow")
MONTHS = "января февраля марта апреля мая июня июля августа сентября октября ноября декабря".split()
PDF_HEADING = re.compile(r"(?i)\bна\s+(\d{1,2})\s+(" + "|".join(MONTHS) + r")\s+(\d{4})")
PAIR_QUOTE = re.compile(r"(?i)^(?:пара\s+)?(\d{1,2}(?:\s*,\s*\d{1,2})*)(?!\d)")
PDF_NUMERIC = re.compile(r"(?i)\bна\s+(\d{1,2}\.\d{1,2}(?:\.\d{4})?)\b")
RUS_DATE = re.compile(r"(?i)^(\d{1,2})\s+(" + "|".join(MONTHS) + r")(?:\s+(\d{4}))?$")
DAYS = ("Понедельник", "Вторник", "Среда", "Четверг", "Пятница", "Суббота", "Воскресенье")


def numeric_date(value, published):
    parts = [int(x) for x in value.split(".")]
    day, month = parts[:2]
    if len(parts) == 3:
        return date(parts[2], month, day)
    year = published.year + (published.month == 12 and month == 1) - (published.month == 1 and month == 12)
    return date(year, month, day)


def published_at(post, exported):
    if post.get("datetime"):
        dt = datetime.fromisoformat(post["datetime"].replace("Z", "+00:00"))
        if dt.tzinfo is None:
            raise ValueError("У timestamp MAX отсутствует часовой пояс")
        return dt.astimezone(MOSCOW)
    if post.get("publicationDate"):
        day = date.fromisoformat(post["publicationDate"])
    else:
        label = (post.get("displayDate") or "").strip().lower()
        reference = datetime.fromisoformat(exported.replace("Z", "+00:00")).astimezone(MOSCOW).date()
        if label in ("сегодня", "вчера"):
            day = reference - timedelta(days=label == "вчера")
        elif match := RUS_DATE.fullmatch(label):
            d, m, y = match.groups()
            day = numeric_date(f"{d}.{MONTHS.index(m) + 1}" + (f".{y}" if y else ""), reference)
            if not y and day > reference:
                day = day.replace(year=day.year - 1)
        else:
            raise ValueError("Дата публикации MAX не определена")
    return datetime.combine(day, time.fromisoformat(post.get("displayTime") or ""), MOSCOW)


def pdf_date(result, published):
    text = result["pdf_text"]
    heading = text.split("Группа", 1)[0][:2000]
    observed = {date(int(y), MONTHS.index(m.lower()) + 1, int(d))
                for d, m, y in PDF_HEADING.findall(heading)}
    observed.update(numeric_date(d, published) for d in PDF_NUMERIC.findall(heading))
    if result["header_date"]:
        observed.add(numeric_date(result["header_date"], published))
    filenames = {numeric_date(d, published) for d in result["pdf_names"]}
    if len(observed) != 1 or len(observed | filenames) != 1:
        raise ValueError("Дата заголовка PDF отсутствует или расходится с датой файла")
    return observed.pop()


def choose_date(record, change, evening_pdfs):
    stamp = datetime.fromisoformat(record["published"])
    result = record["result"]
    day = stamp.date()
    literal = {numeric_date(d, day) for d in HEADER.findall(record["text"])}
    for value in (result["header_date"], change["date"]):
        if not value:
            continue
        if not result["is_pdf"] and not record["visual"]:
            source = record["text"] if value == result["header_date"] else change["quote"]
            if not re.search(rf"(?<![\d.]){re.escape(value)}(?![\d.])", source):
                raise ValueError("Дата модели отсутствует в источнике")
        literal.add(numeric_date(value, day))
    if result["is_pdf"]:
        literal.add(pdf_date(result, day))
    if len(literal) > 1:
        raise ValueError("В источнике указаны разные даты")
    if literal:
        return literal.pop(), "дата заголовка PDF" if result["is_pdf"] else "явная дата"
    evening = stamp.hour >= 15
    fallback = day + timedelta(days=evening)
    if evening:
        series = {target for pdf_stamp, target in evening_pdfs if pdf_stamp.date() == day and pdf_stamp < stamp}
        if len(series) > 1 or (series and fallback not in series):
            raise ValueError("Дата вечерней серии расходится с правилом времени публикации")
        if series:
            return series.pop(), "вечернее распоряжение той же серии"
    return fallback, "время публикации по Москве"


def norm(value):
    return re.sub(r"\s+", "", value.upper()).replace("–", "-").replace("—", "-")


def resolve_group(change, groups):
    group = norm(change["group"] or "")
    subgroup = norm(change["subgroup"] or "")
    if subgroup:
        base, _, suffix = group.partition("/")
        subgroup = subgroup.lstrip("/")
        if not subgroup.isdecimal() or (suffix and suffix != subgroup):
            raise ValueError("Неоднозначная подгруппа")
        group = f"{base}/{subgroup}"
    matches = groups.get(group, ())
    if len(matches) != 1 or ("/" not in group and any(key.startswith(group + "/") for key in groups)):
        raise ValueError("Группа или подгруппа не сопоставлена однозначно")
    return matches[0]


def check_change(record, change):
    if change["review"] or change["action"] not in {"update", "cancel"} or not change["pairs"]:
        raise ValueError("Действие требует проверки")
    if not re.fullmatch(GROUP, change["group"] or "", re.I):
        raise ValueError("Некорректный код группы")
    quoted_pairs = PAIR_QUOTE.match(change["quote"].strip())
    if not quoted_pairs or {int(n) for n in quoted_pairs[1].split(",")} != set(change["pairs"]):
        raise ValueError("Номера пар не подтверждены фрагментом")
    if DASH.fullmatch(change["quote"]):
        raise ValueError("Неясный смысл записи с тире")
    if not record["result"]["is_pdf"] and not record["visual"]:
        block = None
        quote = norm(change["quote"])
        for line in record["text"].splitlines():
            if re.fullmatch(GROUP, line.strip(), re.I):
                block = norm(line)
            if block in (norm(change["group"]), norm(f'{change["group"]}/{change["subgroup"]}')) and norm(line).startswith(quote):
                if DASH.fullmatch(line):
                    raise ValueError("Неясный смысл записи с тире")
                break
        else:
            raise ValueError("Фрагмент не найден в блоке указанной группы")
    changed = change["changed"]
    if change["action"] == "cancel":
        if changed or not re.search(r"(?i)отмен|не\s+(?:будет|состоится)", change["quote"]):
            raise ValueError("Отмена пары не подтверждена явно")
    else:
        if not changed:
            raise ValueError("Отсутствуют явно изменяемые поля")
        for field in changed:
            if change[field] is not None and not change[field].strip():
                raise ValueError("Пустое значение поля")
            if change[field] and norm(change[field]) not in norm(change["quote"]):
                raise ValueError("Значение поля не подтверждено фрагментом")
            if change[field] is None and not re.search(r"(?i)убрать|без\s|удалить|очистить", change["quote"]):
                raise ValueError("Очистка поля не подтверждена явно")


def build_plan(conn, records):
    groups = {}
    for (group,) in conn.execute("SELECT DISTINCT group_name FROM lessons"):
        groups.setdefault(norm(group), []).append(group)
    reviews, evening, ordered, decisions = [], [], [], []
    for source_id, record in records.items():
        result = record["result"]
        source = {"id": source_id, "published": record["published"]}
        for problem in result["problems"]:
            reviews.append({**source, "reason": problem})
        if result["problems"]:
            continue
        if result["is_pdf"]:
            try:
                stamp = datetime.fromisoformat(record["published"])
                target = pdf_date(result, stamp.date())
                if stamp.hour >= 15:
                    evening.append((stamp, target))
            except ValueError as exc:
                reviews.append({**source, "reason": str(exc)})
                continue
        ordered.append((source, record))
    ordered.sort(key=lambda item: (
        not item[1]["result"]["is_pdf"], item[0]["published"], item[1]["order"], item[0]["id"]))
    overrides = {}
    for source, record in ordered:
        for change in record["result"]["changes"]:
            evidence = {**source, "quote": change["quote"], "files": record["files"]}
            try:
                target, reason = choose_date(record, change, evening)
                evidence.update(date=target.isoformat(), date_reason=reason)
                check_change(record, change)
                group = resolve_group(change, groups)
            except ValueError as exc:
                reviews.append({**evidence, "group": change["group"], "pairs": change["pairs"], "reason": str(exc)})
                continue
            week = "green" if target.isocalendar().week % 2 else "red"
            counts = Counter(pair for (pair,) in conn.execute(
                "SELECT pair FROM lessons WHERE group_name=? AND day=? AND week=?",
                (group, DAYS[target.weekday()], week)))
            for pair in change["pairs"]:
                key = (target.isoformat(), group, pair)
                if counts[pair] != 1:
                    reviews.append({**evidence, "group": group, "pair": pair, "reason": "Целевая пара отсутствует или неоднозначна"})
                    continue
                manual = conn.execute(
                    "SELECT 1 FROM lesson_overrides WHERE on_date=? AND group_name=? AND pair=?", key).fetchone()
                if manual:
                    reviews.append({**evidence, "group": group, "pair": pair, "reason": "Приоритет ручного исключения"})
                row = overrides.setdefault(key, {"cancelled": False, "values": {}, "sources": {}})
                if change["action"] == "cancel":
                    row["cancelled"] = True
                    row["sources"]["cancelled"] = evidence
                elif row["cancelled"]:
                    reviews.append({**evidence, "group": group, "pair": pair,
                                    "reason": "Замена после отмены требует подтверждения восстановления пары"})
                    continue
                else:
                    for field in change["changed"]:
                        row["values"][field] = change[field] or ""
                        row["sources"][field] = evidence
                decisions.append({**evidence, "group": group, "pair": pair, "masked_by_manual": bool(manual),
                                  "action": change["action"], "fields": {f: change[f] for f in change["changed"]}})
    return overrides, decisions, reviews
