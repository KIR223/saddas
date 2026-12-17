/**
 * Запись/чтение серверных замен (OpenAPI: /api/admin/schedule/... и /api/schedule/day)
 */

import {
  savePairOverride,
  removePairOverride,
  fetchScheduleDay,
} from './client.js';
import { getAdminToken } from './config.js';
import { toDateKey, setServerDay } from '../models/substitutions.js';
import { createLesson, getIsoWeekday } from '../models/schedule.js';
import { moscowNow } from '../utils/time.js';

/**
 * Список дат YYYY-MM-DD от from до to включительно (макс. 120 дней)
 * @param {string} [from]
 * @param {string} [to]
 * @returns {string[]}
 */
export function expandDateRange(from, to) {
  const start = from || toDateKey();
  const end = to || from || toDateKey();
  const a = start <= end ? start : end;
  const b = start <= end ? end : start;
  const out = [];
  const cur = new Date(`${a}T12:00:00`);
  const last = new Date(`${b}T12:00:00`);
  let guard = 0;
  while (cur <= last && guard < 120) {
    out.push(toDateKey(cur));
    cur.setDate(cur.getDate() + 1);
    guard += 1;
  }
  if (!out.length) out.push(toDateKey());
  return out;
}

/**
 * Даты для записи замены: явный период или ближайшие 16 недель того же дня недели
 * @param {{ day?: string|number, dateFrom?: string, dateTo?: string }} sub
 * @returns {string[]}
 */
export function expandDatesForSub(sub) {
  if (sub.dateFrom || sub.dateTo) {
    const all = expandDateRange(sub.dateFrom, sub.dateTo);
    const dow = Number(sub.day);
    if (dow >= 1 && dow <= 7) {
      return all.filter((k) => getIsoWeekday(new Date(`${k}T12:00:00`)) === dow);
    }
    return all;
  }
  const dow = Number(sub.day) || getIsoWeekday();
  const out = [];
  const cur = moscowNow();
  cur.setHours(12, 0, 0, 0);
  // ближайший нужный день недели (включая сегодня)
  while (getIsoWeekday(cur) !== dow) cur.setDate(cur.getDate() + 1);
  for (let i = 0; i < 16; i++) {
    out.push(toDateKey(cur));
    cur.setDate(cur.getDate() + 7);
  }
  return out;
}

/**
 * YYYY-MM-DD для ISO-дня недели в текущей (или указанной) неделе
 * @param {number} isoDay 1..7
 * @param {Date} [ref]
 */
export function dateKeyForIsoWeekday(isoDay, ref = moscowNow()) {
  const cur = getIsoWeekday(ref);
  const d = new Date(ref);
  d.setHours(12, 0, 0, 0);
  d.setDate(d.getDate() + (isoDay - cur));
  return toDateKey(d);
}

/**
 * Сохранить замену в БД через API на все даты периода
 * @param {{
 *   group: string,
 *   pair: number,
 *   cancelled?: boolean,
 *   dateFrom?: string,
 *   dateTo?: string,
 *   lesson?: { subject?: string, teacher?: string, room?: string }
 * }} sub
 * @param {string} [token]
 * @returns {Promise<{ ok: boolean, dates: string[], last?: object, error?: string, summary: string }>}
 */
export async function pushSubstitutionToApi(sub, token = getAdminToken()) {
  if (!token) {
    return {
      ok: false,
      dates: [],
      error: 'Нет токена API (x-admin-token). Укажите его в разделе «Данные».',
      summary: '',
    };
  }
  const dates = expandDatesForSub(sub);
  const body = sub.cancelled
    ? { subject: '', teacher: '', room: '', cancelled: true }
    : {
      subject: String(sub.lesson?.subject || '').trim(),
      teacher: String(sub.lesson?.teacher || '').trim(),
      room: String(sub.lesson?.room || '').trim(),
      cancelled: false,
    };

  let last = null;
  try {
    for (const onDate of dates) {
      last = await savePairOverride(onDate, sub.pair, sub.group, body, token);
    }
  } catch (e) {
    return {
      ok: false,
      dates,
      error: e.message || String(e),
      summary: '',
    };
  }

  const summary = sub.cancelled
    ? `отмена пары ${sub.pair}, дат: ${dates.length}`
    : `преподаватель ${body.teacher || '—'}, ауд. ${body.room || '—'}, «${body.subject}»; дат: ${dates.length}`;

  return { ok: true, dates, last, summary };
}

/**
 * Удалить серверный override на даты
 * @param {{ group: string, pair: number, day?: string|number, dateFrom?: string, dateTo?: string }} sub
 * @param {string} [token]
 */
export async function removeSubstitutionFromApi(sub, token = getAdminToken()) {
  if (!token) throw new Error('Нет токена API');
  const dates = expandDatesForSub(sub);
  for (const onDate of dates) {
    await removePairOverride(onDate, sub.pair, sub.group, token);
  }
  return dates;
}

/**
 * DayScheduleOut → уроки с флагом replaced только при отличии конкретной пары от базы
 * @param {object} dayOut
 * @param {import('../models/schedule.js').Lesson[]} [baseLessons]
 * @param {number} [dayKey]
 */
export function mergeDayScheduleOut(dayOut, baseLessons = [], dayKey = 1) {
  const sameContent = (a, b) => ['subject','teacher','room'].every(key => String(a[key] || '').trim() === String(b[key] || '').trim());
  const baseByPair = new Map();
  for(const lesson of baseLessons){
    const candidates=baseByPair.get(lesson.pair)||[];
    candidates.push(lesson);baseByPair.set(lesson.pair,candidates);
  }
  const out = [];

  for (const p of dayOut?.pairs || []) {
    const pair = Number(p.pair) || 0;
    if (!pair && !p.day_event) continue;
    const candidates = baseByPair.get(pair) || [];
    const base = candidates.find(lesson => sameContent(lesson, p)) || candidates[0];
    const subject = String(p.subject || '').trim();
    const teacher = String(p.teacher || '').trim();
    const room = String(p.room || '').trim();
    const cancelled = p.cancelled === true || /отмен/i.test(subject) || subject === '';
    if (cancelled) continue;
    // Only the server knows whether a dated override exists. Never infer a
    // replacement from a stale/different-week template or an unknown cached base.
    const changed = typeof p.replaced === 'boolean'
      ? p.replaced
      : dayOut?.custom === true && baseLessons.length > 0 && (!base || !sameContent(base, p));

    out.push(createLesson({
      ...(base || {}),
      pair,
      start: p.start ?? "",
      end: p.end ?? "",
      subject: cancelled ? 'Пара отменена' : subject,
      teacher: cancelled ? '' : teacher,
      room: cancelled ? '' : room,
      id: base?.id,
      replaced: changed,
      cancelled: cancelled || undefined,
      original: changed ? (p.original ? { ...(base || {}), ...p.original } : base ? { ...base } : undefined) : undefined,
    }));
  }

  return out.sort((a, b) => a.pair - b.pair);
}

/**
 * Подтянуть день с сервера и слить с локальным списком; положить в кэш публичного UI
 * @param {string} group
 * @param {string} dateKey
 * @param {import('../models/schedule.js').Lesson[]} baseLessons
 * @param {number} dayKey
 */
export async function fetchAndMergeDay(group, dateKey, baseLessons, dayKey) {
  const dayOut = await fetchScheduleDay(group, dateKey);
  const lessons = mergeDayScheduleOut(dayOut, baseLessons, dayKey);
  setServerDay(group, dateKey, lessons, dayKey);
  return { dayOut, lessons };
}


/** Сохранить или отменить пару на одну дату; ответ сервера обновляет кэш дня. */
export async function saveDatedLesson(group, dateKey, pair, patch, token = getAdminToken()) {
  if (!token) throw new Error('Нужен токен API. Укажите его в поле «Токен API» перед сохранением.');
  if (!group || !/^\d{4}-\d{2}-\d{2}$/.test(dateKey)) throw new Error('Выберите группу и дату');
  if (!Number.isInteger(pair) || pair < 1 || pair > 12) throw new Error('Номер пары должен быть от 1 до 12');
  if (!patch.cancelled && !String(patch.subject || '').trim()) throw new Error('Укажите предмет');
  const dayOut = await savePairOverride(dateKey, pair, group, patch, token);
  const day = getIsoWeekday(new Date(`${dateKey}T12:00:00`));
  const lessons = mergeDayScheduleOut(dayOut, [], day);
  setServerDay(group, dateKey, lessons, day);
  return lessons;
}
