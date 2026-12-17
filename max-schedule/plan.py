import re
from collections import Counter
from datetime import date, datetime, time, timedelta
from zoneinfo import ZoneInfo

from extract import FIELDS, GROUP, HEADER, PAIR_PREFIX, dash_pairs, group_blocks, pair_numbers, dash_instruction, group_codes, table_changes, text_dash_only

MOSCOW = ZoneInfo("Europe/Moscow")
MONTHS = "января февраля марта апреля мая июня июля августа сентября октября ноября декабря".split()
PDF_HEADING = re.compile(r"(?i)\bна\s+(\d{1,2})\s+(" + "|".join(MONTHS) + r")\s+(\d{4})")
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
    # The channel names each document for its target day. Headers may be
    # copied from yesterday's document, so a unique filename takes priority.
    dates = filenames or observed
    if len(dates) > 1:
        raise ValueError("Дата заголовка PDF расходится с датой файла")
    return next(iter(dates), None)


def choose_date(record, change, evening_pdfs):
    stamp = datetime.fromisoformat(record["published"])
    result = record["result"]
    day = stamp.date()
    literal = {numeric_date(d, day) for d in HEADER.findall(record["text"])}
    model_dates = () if change.get("_confirmed_dash") or result["is_pdf"] else (result["header_date"], change["date"])
    for value in model_dates:
        if not value:
            continue
        if not result["is_pdf"] and not result.get("structured_pdf") and not record["visual"]:
            source = record["text"] if value == result["header_date"] else change["quote"]
            if not re.search(rf"(?<![\d.]){re.escape(value)}(?![\d.])", source):
                raise ValueError("Дата модели отсутствует в источнике")
        literal.add(numeric_date(value, day))
    if result["is_pdf"] and (document_date := pdf_date(result, day)):
        literal.add(document_date)
    if len(literal) > 1:
        raise ValueError("В источнике указаны разные даты")
    if literal:
        return literal.pop(), "дата заголовка PDF" if result["is_pdf"] else "явная дата"
    rank = (record["published"], record.get("order", 0))
    earlier = [(position, target) for position, target in evening_pdfs if position <= rank]
    if earlier:
        return max(earlier, key=lambda item: item[0])[1], "дата последнего PDF"
    return day + timedelta(days=stamp.hour >= 15), "время публикации по Москве"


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
    canonical = group_codes(group)
    if len(canonical) == 1:
        group = canonical[0]
    matches = groups.get(group, ())
    if not matches and group[:1].isdigit():
        matches = [original for key, values in groups.items()
                   if key.partition("-")[2] == group for original in values]
    if len(matches) != 1:
        raise ValueError("Группа или подгруппа не сопоставлена однозначно")
    return matches[0]


def matching_line(blocks, change, number):
    group = norm(change["group"] or "")
    if change["subgroup"] and "/" not in group:
        group += "/" + norm(change["subgroup"]).lstrip("/")
    details = norm(number.string[number.end():].strip(" -–—"))
    if not details:
        return None
    for order, raw_group, line in blocks:
        if norm(raw_group) != group:
            continue
        row = PAIR_PREFIX.match(line)
        if (row and set(pair_numbers(row[1])) == set(change["pairs"])
                and details in norm(row.string[row.end():].strip(" -–—"))):
            return order, line
    return None


def post_changes(record):
    result = record["result"]
    model_changes = [] if result["problems"] and not result.get("partial") else result["changes"]
    blocks = list(group_blocks(record["text"]))
    cancellations = []
    for order, group, line in blocks:
        pairs = dash_instruction(line)
        if pairs:
            cancellations.append((order, {
                "date": None, "group": group, "subgroup": None, "pairs": [] if pairs == "all" else pairs, "action": "cancel",
                **dict.fromkeys(FIELDS), "changed": [], "quote": line, "review": False,
                "_confirmed_dash": True, "_cancel_all": pairs == "all",
            }))
    if not cancellations:
        return model_changes

    # Ignore model interpretations of a dash. The authenticated text is the
    # authority, including the order of instructions inside a single post.
    updates = []
    for change in model_changes:
        if not result["is_pdf"] and not record["visual"] and dash_instruction(change["quote"]):
            continue
        number = PAIR_PREFIX.match(change["quote"].strip()) if not result["is_pdf"] else None
        match = matching_line(blocks, change, number) if number else None
        updates.append((match[0] if match else -1, change))
    return [change for _, change in sorted(updates + cancellations, key=lambda item: item[0])]


def check_change(record, change):
    if (record["result"].get("structured_pdf") and change["action"] == "practice"
            and not change["pairs"] and change["subject"] and re.search(r"(?i)практик", change["subject"])):
        return
    if change.get("_confirmed_dash") or (record["result"].get("structured_pdf") and change["action"] == "cancel"):
        return
    if change["review"] or change["action"] not in {"update", "cancel"} or not change["pairs"]:
        raise ValueError("Действие требует проверки")
    if not re.fullmatch(GROUP, change["group"] or "", re.I):
        raise ValueError("Некорректный код группы")
    quoted_pairs = PAIR_PREFIX.match(change["quote"].strip())
    if not quoted_pairs or set(pair_numbers(quoted_pairs[1])) != set(change["pairs"]):
        raise ValueError("Номера пар не подтверждены фрагментом")
    if not quoted_pairs.string[quoted_pairs.end():].strip(" -–—"):
        raise ValueError("Неясный смысл записи с тире")
    result = record["result"]
    if result["is_pdf"] and not result.get("structured_pdf"):
        raise ValueError("Для PDF не подтверждена связь полей с одной строкой")
    if not result["is_pdf"] and not result.get("structured_pdf") and not record["visual"]:
        match = matching_line(group_blocks(record["text"]), change, quoted_pairs)
        if match is None:
            raise ValueError("Фрагмент не найден в блоке указанной группы")
        change["quote"] = match[1]
    changed = change["changed"]
    if change["action"] == "update" and not changed and not result["is_pdf"] and not record["visual"]:
        changed = [field for field in FIELDS if change[field] and norm(change[field]) in norm(change["quote"])]
        change["changed"] = changed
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
    for (group,) in conn.execute("SELECT code FROM groups WHERE active=1"):
        groups.setdefault(norm(group), []).append(group)
    reviews, evening, ordered, decisions = [], [], [], []
    for source_id, record in records.items():
        result = record["result"]
        if result["is_pdf"] and len(record["files"]) == 1:
            changes = table_changes(result["pdf_text"])
            if changes is not None:
                result = {**result, "structured_pdf": True, "changes": changes,
                          "header_date": None, "problems": []}
                record = {**record, "result": result}
        source = {"id": source_id, "published": record["published"]}
        changes = post_changes(record)
        for problem in result["problems"]:
            if problem != "В кандидате не удалось выделить ни одной правки" or not text_dash_only(record["text"]):
                reviews.append({**source, "reason": problem})
        if result["is_pdf"] and (changes or not result["problems"]):
            try:
                stamp = datetime.fromisoformat(record["published"])
                target = pdf_date(result, stamp.date())
                heading = result["pdf_text"].split("Группа", 1)[0][:2000]
                header_days = {date(int(y), MONTHS.index(m.lower()) + 1, int(d))
                               for d, m, y in PDF_HEADING.findall(heading)}
                if result["pdf_names"] and header_days and header_days != {target}:
                    reviews.append({**source, "date": target.isoformat(), "warning": True,
                                    "reason": "Дата заголовка PDF отличается; использована дата имени файла"})
                if target is not None:
                    evening.append(((record["published"], record.get("order", 0)), target))
            except ValueError as exc:
                reviews.append({**source, "reason": str(exc)})
                continue
        if changes:
            ordered.append((source, record, changes))
    ordered.sort(key=lambda item: (item[0]["published"], item[1]["order"], item[0]["id"]))
    overrides = {}
    for source, record, changes in ordered:
        structured = record["result"].get("structured_pdf")
        pdf_slots = {}
        if structured:
            for change in changes:
                if change["action"] == "update":
                    for pair in change["pairs"]:
                        pdf_slots.setdefault((norm(change["group"]), pair), set()).add(
                            tuple(change[field] for field in FIELDS))
        for raw_change in changes:
            change = dict(raw_change)
            evidence = {**source, "quote": change["quote"], "files": record["files"]}
            try:
                target, reason = choose_date(record, change, evening)
                evidence.update(date=target.isoformat(), date_reason=reason)
                check_change(record, change)
                evidence["quote"] = change["quote"]
                group = resolve_group(change, groups)
            except ValueError as exc:
                reviews.append({**evidence, "group": change["group"], "pairs": change["pairs"], "reason": str(exc)})
                continue
            week = "green" if target.isocalendar().week % 2 else "red"
            counts = Counter(pair for (pair,) in conn.execute(
                "SELECT pair FROM lessons WHERE group_name=? AND day=? AND week=?",
                (group, DAYS[target.weekday()], week)))
            pairs = change["pairs"]
            if change["action"] == "practice":
                pairs = [0]  # Separate dated event, no invented numbered pair.
            if change.get("_cancel_all"):
                pairs = sorted(set(counts) | {k[2] for k in overrides if k[:2] == (target.isoformat(), group)})
            for pair in pairs:
                key = (target.isoformat(), group, pair)
                if structured and len(pdf_slots.get((norm(change["group"]), pair), ())) > 1:
                    reviews.append({**evidence, "group": group, "pair": pair, "reason": "В PDF есть две разные строки для пары"})
                    continue
                existing = overrides.get(key)
                has_subject = ("subject" in change["changed"] and change["subject"]) or (
                    existing and existing["values"].get("subject"))
                cancel = change["action"] == "cancel"
                if not cancel and (counts[pair] > 1 or (not counts[pair] and not has_subject and not existing)):
                    reviews.append({**evidence, "group": group, "pair": pair,
                                    "reason": "Неоднозначная пара или свободный слот без предмета"})
                    continue
                row = overrides.setdefault(key, {"cancelled": False, "values": {}, "sources": {}})
                if cancel:
                    row.update(cancelled=True, values={}, sources={"cancelled": evidence})
                else:
                    if row["cancelled"]:
                        if "subject" not in change["changed"] or not change["subject"]:
                            reviews.append({**evidence, "group": group, "pair": pair,
                                            "reason": "После отмены для восстановления нужен предмет"})
                            continue
                        row.update(cancelled=False, values={}, sources={})
                    for field in change["changed"]:
                        row["values"][field] = change[field] or ""
                        row["sources"][field] = evidence
                decisions.append({**evidence, "group": group, "pair": pair,
                                  "action": change["action"], "cancel_all": bool(change.get("_cancel_all")), "fields": {f: change[f] for f in change["changed"]}})
    return overrides, decisions, reviews
