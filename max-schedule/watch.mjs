import { chromium } from 'playwright';
import { spawn } from 'node:child_process';
import { createHash } from 'node:crypto';
import { copyFile, readFile, mkdir, mkdtemp, rm, writeFile } from 'node:fs/promises';
import { createInterface } from 'node:readline/promises';
import { dirname, join, resolve } from 'node:path';
import { fileURLToPath } from 'node:url';
import { setTimeout as delay } from 'node:timers/promises';
import { isLoginScreen, readSession, webUrl, writeSession } from './session.mjs';


const here = dirname(fileURLToPath(import.meta.url));
const channel = 'https://max.ru/id9001015863_gos';
const selector = process.env.MAX_POST_SELECTOR || '.messageWrapper';
const limit = Number(process.env.MAX_POST_LIMIT || 50);
const interval = Number(process.env.MAX_POLL_SECONDS || 120);
const work = resolve(process.env.MAX_WORK_DIR || join(here, 'work'));
const python = process.env.MAX_PYTHON || join(here, '.venv', 'bin', 'python');
if (!Number.isInteger(limit) || limit < 1 || !Number.isFinite(interval) || interval < 15) {
  throw new Error('MAX_POST_LIMIT должен быть целым положительным числом, MAX_POLL_SECONDS — не меньше 15');
}
const apply = process.argv.includes('--apply');
const automatic = process.argv.includes('--resume');
const server = process.argv.includes('--server');
const captureOnly = process.env.MAX_CAPTURE_ONLY === '1';
const consolePort = Number(process.env.MAX_CONSOLE_PORT || 6080);
const forceConsole = process.env.MAX_OPEN_CONSOLE === '1';
if (!Number.isInteger(consolePort) || consolePort < 1 || consolePort > 65535) {
  throw new Error('MAX_CONSOLE_PORT должен быть номером TCP-порта');
}
const channelName = /МелМК|Мелитопольск\S*\s+многопрофильн/iu;
const loginUrl = 'https://web.max.ru/';
const defaultChannel = channel.replace('max.ru', 'web.max.ru');
const configuredChannel = process.env.MAX_WEB_CHANNEL_URL ? webUrl(process.env.MAX_WEB_CHANNEL_URL) : null;
if (process.env.MAX_WEB_CHANNEL_URL && !configuredChannel) {
  throw new Error('MAX_WEB_CHANNEL_URL должен быть HTTPS-адресом на web.max.ru');
}
const importTimeout = Number(process.env.MAX_IMPORT_TIMEOUT_SECONDS || 1800);
if (!Number.isInteger(importTimeout) || importTimeout < 60 || importTimeout > 86400) {
  throw new Error('MAX_IMPORT_TIMEOUT_SECONDS должен быть целым числом от 60 до 86400');
}

await mkdir(work, { recursive: true, mode: 0o700 });
const stateFile = join(work, 'session.json');
let state = await readSession(stateFile);
async function persist(next) {
  await writeSession(stateFile, next);
  state = next;
}
const browser = await chromium.launchPersistentContext(join(work, 'browser'), {
  headless: false, acceptDownloads: true, timezoneId: 'Europe/Moscow', locale: 'ru-RU',
  ...(server ? { viewport: null, args: ['--window-size=1440,900'] } : {}),
});
browser.setDefaultTimeout(10000);
const io = automatic || server ? null : createInterface({ input: process.stdin, output: process.stdout });
let tab = browser.pages()[0] ?? await browser.newPage();
let importChild;
let consoleChild;
let consoleWanted = server && (!state.hasReadChannel || forceConsole);
let consoleClosing;
function showConsole() {
  consoleWanted = true;
  if (!server || stopped || disconnected || consoleChild) return;
  const child = spawn('/usr/local/bin/max-console', [], { stdio: 'inherit', detached: true });
  consoleChild = child;
  child.on('error', () => {
    console.error('Не удалось запустить веб-консоль MAX.');
    if (consoleChild === child) consoleChild = undefined;
  });
  child.on('exit', () => {
    if (consoleChild === child) consoleChild = undefined;
  });
}
function hideConsole() {
  consoleWanted = false;
  const child = consoleChild;
  if (child && !consoleClosing) {
    const signalConsole = signal => {
      if (!child.pid) return;
      try {
        process.kill(-child.pid, signal);
      } catch (error) {
        if (error.code !== 'ESRCH') throw error;
      }
    };
    // VNC workers can ignore SIGTERM after a WebSocket session. Cap the wait
    // so the authenticated snapshot can reach the importer.
    let timer;
    const closed = new Promise(resolve => child.once('close', resolve));
    const deadline = new Promise(resolve => {
      timer = setTimeout(() => {
        signalConsole('SIGKILL');
        resolve();
      }, 3000);
    });
    consoleClosing = Promise.race([closed, deadline]).finally(() => {
      clearTimeout(timer);
      if (consoleChild === child) consoleChild = undefined;
      consoleClosing = undefined;
    });
    signalConsole('SIGTERM');
  }
  return consoleClosing;
}
let stopped = false;
let disconnected = false;
const wake = new AbortController();
const stop = () => {
  stopped = true;
  wake.abort();
  importChild?.kill();
  void hideConsole();
  io?.close();
};
process.on('SIGINT', stop);
process.on('SIGTERM', stop);
browser.on('close', () => {
  disconnected = true;
  wake.abort();
  importChild?.kill();
  void hideConsole();
});

async function navigate(page, url) {
  await page.goto(url, { waitUntil: 'domcontentloaded', timeout: 25000 });
}

async function screen(page) {
  const text = await page.locator('body').innerText({ timeout: 5000 });
  if (!webUrl(page.url())) return 'unknown';
  const posts = await page.locator(selector).count();
  if (posts && channelName.test(text)) {
    const url = new URL(page.url());
    const route = url.pathname !== '/' || url.search || url.hash;
    const knownRoute = route && [configuredChannel, state.channelUrl, defaultChannel].includes(url.href);
    const header = page.locator('header:visible, [role="banner"]:visible, :is(h1, h2, h3):visible')
      .filter({ hasText: channelName });
    if (knownRoute || await header.count()) return 'channel';
    // Some releases use a div for the conversation header. Check its position
    // above the message list, in the same pane, and outside the posts.
    const namedConversation = await page.evaluate(({ selector, name }) => {
      const first = document.querySelector(selector);
      if (!first) return false;
      const column = first.getBoundingClientRect();
      const test = new RegExp(name, 'iu');
      return [...document.querySelectorAll('div, span, button, a')].some(element => {
        if (element.children.length || element.closest(selector) ||
            !test.test(element.textContent.trim()) || element.textContent.trim().length > 120) return false;
        const bounds = element.getBoundingClientRect();
        return bounds.width && bounds.height && bounds.top >= 0 && bounds.bottom <= 145 &&
          bounds.right > column.left && bounds.left < column.right;
      });
    }, { selector, name: channelName.source });
    if (namedConversation) return 'channel';
  }
  if (posts) return 'unknown';
  const inputVisible = css => page.locator(css + ':visible').first().isVisible();
  const [hasPhoneField, hasCodeField, hasPasswordField] = await Promise.all([
    inputVisible('input:is([type="tel"], [autocomplete="tel"])'),
    inputVisible('input:is([autocomplete="one-time-code"], [inputmode="numeric"], [type="tel"])'),
    inputVisible('input[type="password"]'),
  ]);
  return isLoginScreen({ url: page.url(), text, hasPhoneField, hasCodeField, hasPasswordField }) ?
    'login' : 'unknown';
}

function attachPage(page) {
  page.on('crash', () => { void page.close().catch(() => {}); });
}

async function visible(tab) {
  return tab.locator(selector).evaluateAll(nodes => nodes.filter(node => node.getClientRects().length).map(node => {
    const content = node.querySelector('.bubbleContent') ?? node;
    const body = content.querySelector(':scope > [data-message-markup]');
    const text = body?.innerText.trim() || '';
    const media = [...content.querySelectorAll(':scope > .attaches button')].map((button, index) => {
      const name = button.innerText.split('\n').map(line => line.trim())
        .find(line => /\.[a-z0-9]{2,6}$/i.test(line));
      return name && { type: 'file', name, index };
    }).filter(Boolean);
    const photos = content.querySelectorAll(':scope > .media .tile');
    const scheduleCaption = /(?:распоряжение|замен[аы]|расписани|изменения)/iu.test(text) ||
      /^[а-яё]{2,6}\s*[-–—]\s*\d{2,5}(?:\/\d+)?\s*$/imu.test(text);
    if (!text || scheduleCaption) {
      for (let index = 0; index < photos.length; index++) media.push({ type: 'photo', index });
    }
    let item = node.closest('[data-index]');
    let displayDate;
    while (item && !displayDate) {
      displayDate = item.querySelector(':scope > .capsuleSeparator')?.innerText.trim();
      item = item.previousElementSibling;
    }
    return {
      index: nodes.indexOf(node),
      id: node.closest('[data-message-id], [data-msg-id]')?.getAttribute('data-message-id') ??
        node.closest('[data-msg-id]')?.getAttribute('data-msg-id') ?? null,
      datetime: node.querySelector('time')?.getAttribute('datetime') ?? null,
      displayDate,
      displayTime: node.querySelector('.meta')?.innerText.match(/\b\d{1,2}:\d{2}\b/)?.[0] ?? null,
      text, media,
    };
  }).filter(row => row.text || row.media.length));
}

async function scroll(tab, bottom) {
  return tab.locator(selector).first().evaluate((node, end) => {
    for (let scroller = node.parentElement; scroller; scroller = scroller.parentElement) {
      const overflow = getComputedStyle(scroller).overflowY;
      if (!['auto', 'scroll'].includes(overflow) || scroller.scrollHeight <= scroller.clientHeight) continue;
      const before = scroller.scrollTop;
      scroller.scrollTop = end ? scroller.scrollHeight : before - 0.8 * scroller.clientHeight;
      return before !== scroller.scrollTop;
    }
    return false;
  }, bottom, { timeout: 5000 });
}

async function saveAttachments(tab, post, directory, index) {
  const node = tab.locator(selector).nth(post.index);
  for (const [ordinal, attachment] of post.media.entries()) {
    const extension = attachment.type === 'photo' ? '.png' : attachment.name.match(/\.(?:pdf|jpe?g|png|webp)$/i)?.[0];
    if (!extension) continue;
    if (attachment.type === 'file' && !/\.pdf$/i.test(attachment.name) &&
        !/расписан|распоряж|замен|^[а-яё]{2,6}[-–—]\d{2,5}/imu.test(attachment.name + '\n' + post.text)) continue;
    const file = `${index}-${ordinal}${extension.toLowerCase()}`;
    const path = join(directory, file);
    const cacheDir = join(work, 'attachments');
    await mkdir(cacheDir, { recursive: true, mode: 0o700 });
    const cacheKey = createHash('sha256').update(JSON.stringify([
      post.id, post.displayDate, post.displayTime, post.text, attachment.name, ordinal,
    ])).digest('hex');
    const cached = join(cacheDir, cacheKey + extension.toLowerCase());
    try {
      await copyFile(cached, path);
      attachment.savedAs = file;
      continue;
    } catch (error) {
      if (error.code !== 'ENOENT') throw error;
    }
    try {
      const current = await node.evaluate(element => ({
        text: element.querySelector('[data-message-markup]')?.innerText.trim() || '',
        time: element.querySelector('.meta')?.innerText.match(/\b\d{1,2}:\d{2}\b/)?.[0] ?? null,
      }), undefined, { timeout: 5000 });
      if (current.text !== post.text || current.time !== post.displayTime) {
        throw new Error('Виртуальный список MAX сменил позицию');
      }
      if (attachment.type === 'photo') {
        const tile = node.locator('.media .tile').nth(attachment.index);
        await tile.screenshot({ path, timeout: 5000 });
      } else {
        let complete = false;
        for (let attempt = 0; attempt < 3 && !complete; attempt++) {
          const button = tab.locator(selector).filter({ hasText: attachment.name })
            .locator('.attaches button').filter({ hasText: attachment.name });
          try {
            const [download] = await Promise.all([
              tab.waitForEvent('download', { timeout: 15000 }),
              button.last().click({ timeout: 5000 }),
            ]);
            await download.saveAs(path);
            if (extension.toLowerCase() === '.pdf' && !(await readFile(path)).subarray(0, 5).equals(Buffer.from('%PDF-'))) {
              throw new Error('Вместо PDF получен другой файл');
            }
            complete = true;
          } catch (error) {
            if (attempt === 2) throw error;
            await delay(700);
          }
        }
      }
      await copyFile(path, cached);
      attachment.savedAs = file;
    } catch (error) {
      console.error(`Вложение ${attachment.name || 'фото'} недоступно (${error.name})`);
    }
  }
}

async function snapshot(tab, directory) {
  await scroll(tab, true);
  await delay(800);
  const startedAt = new Date().toISOString();
  const seen = new Map();
  let idle = 0;
  while (seen.size < limit && idle < 4) {
    const before = seen.size;
    for (const post of (await visible(tab)).reverse()) {
      const normalized = post.text.normalize('NFKC').replace(/\s+/gu, ' ').trim();
      const key = post.id ?? createHash('sha256').update(JSON.stringify([
        post.datetime, post.displayDate, post.displayTime, normalized, post.media.map(m => m.name ?? m.type),
      ])).digest('hex');
      if (seen.has(key)) {
        seen.get(key).displayDate ||= post.displayDate;
        continue;
      }
      await saveAttachments(tab, post, directory, seen.size);
      seen.set(key, post);
      if (seen.size >= limit) break;
    }
    if (seen.size === before) idle++;
    else idle = 0;
    if (seen.size < limit) {
      await scroll(tab, false);
      await delay(500);
    }
  }
  if (!seen.size) throw new Error('В текущей вкладке MAX не найдено ни одного поста');
  const file = join(directory, 'posts.json');
  await writeFile(file, JSON.stringify({
    channel, exportedAt: startedAt, order: 'newest-first', posts: [...seen.values()],
  }), { mode: 0o600 });
  return file;
}

function runImport(file) {
  return new Promise((resolve, reject) => {
    if (stopped || disconnected) return reject(new Error('Процесс останавливается'));
    importChild = spawn(python, [
      join(here, 'service.py'), file, '--live',
      ...(server ? ['--summary', '--report', join(work, 'last-report.json')] : []),
      ...(apply ? ['--apply'] : []),
    ], { stdio: 'inherit', timeout: importTimeout * 1000 });
    importChild.on('error', error => {
      importChild = undefined;
      reject(error);
    });
    importChild.on('exit', (code, signal) => {
      importChild = undefined;
      if (code === 0) resolve();
      else reject(new Error(`Импорт завершился: ${signal || code}`));
    });
  });
}

let loginObservations = 0;
let lastScreen;
let lastLaunch = 0;
let failures = 0;
// An active profile opens the console only when MAX asks for sign-in.
try {
  while (!stopped && !disconnected) {
    let sleepSeconds = interval;
    if (consoleWanted) showConsole();
    let batch;
    try {
      if (!lastLaunch || tab.isClosed()) {
        if (tab.isClosed()) tab = browser.pages().find(candidate => webUrl(candidate.url())) ?? await browser.newPage();
        attachPage(tab);
        lastLaunch = Date.now();
        await navigate(tab, io || (server && !state.hasReadChannel) ? loginUrl : configuredChannel || state.channelUrl || defaultChannel);
        if (io) {
          await io.question('Войдите в MAX, откройте канал МелМК и нажмите Enter. ');
          tab = browser.pages().findLast(candidate => webUrl(candidate.url())) ?? tab;
        }
      }
      const current = await screen(tab);
      if (current === 'login') {
        if (captureOnly) {
          lastScreen = 'login';
          throw new Error('Выгрузка требует активной сессии MAX');
        }
        if (lastScreen !== 'login') console.log('MAX показывает экран входа. Ожидаю вход в браузере.');
        lastScreen = current;
        if (++loginObservations >= 2) showConsole();
        sleepSeconds = 15;
        failures = 0;
      } else if (current === 'channel') {
        loginObservations = 0;
        lastScreen = current;
        batch = await mkdtemp(join(work, captureOnly ? 'capture-' : 'archive-'));
        const file = await snapshot(tab, batch);
        const channelUrl = webUrl(tab.url());
        if (!channelUrl) throw new Error('Вкладка покинула веб-версию MAX');
        if (state.channelUrl !== channelUrl || !state.hasReadChannel) {
          await persist({ channelUrl, hasReadChannel: true });
          console.log('Чтение канала MAX доступно, профиль сохранён.');
        }
        await hideConsole();
        if (captureOnly) {
          console.log(`Выгрузка MAX сохранена в ${file}`);
          batch = undefined;
          break;
        }
        // Browser errors and import errors have separate recovery policies.
        failures = 0;
        try {
          if (process.env.MAX_PAUSE_IMPORT !== '1') await runImport(file);
        } catch (error) {
          console.error(`Импорт MAX приостановлен: ${error.message}`);
        }
      } else {
        loginObservations = 0;
        lastScreen = current;
        console.error('Канал МелМК ещё не открыт или недоступен. Проверьте вкладку MAX.');
        const target = configuredChannel || state.channelUrl;
        if (consoleWanted) {
          // Leave the page alone while the operator enters a code or chooses a channel.
          failures = 0;
        } else if (target && failures >= 2) {
          failures = 0;
          await navigate(tab, target);
        } else {
          failures++;
        }
        sleepSeconds = Math.min(interval, 30);
      }
    } catch (error) {
      if (captureOnly && lastScreen === 'login') throw error;
      loginObservations = 0;
      console.error(`Чтение MAX приостановлено: ${error.message}`);
      if (lastScreen !== 'login' && ++failures >= 3 && !stopped && !disconnected) {
        throw new Error('Перезапуск браузера после трёх ошибок чтения', { cause: error });
      }
      sleepSeconds = lastScreen === 'login' ? 15 : interval;
    } finally {
      // Archives retain source posts and attachments for recovery and audits.
    }
    if (!stopped && !disconnected) {
      await delay(sleepSeconds * 1000, undefined, { signal: wake.signal }).catch(error => {
        if (error.name !== 'AbortError') throw error;
      });
    }
  }
  if (disconnected && !stopped) throw new Error('Chromium завершился. Служба перезапустит его.');
} finally {
  io?.close();
  await hideConsole();
  await browser.close();
}
