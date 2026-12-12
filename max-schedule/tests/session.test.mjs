import assert from 'node:assert/strict';
import { mkdtemp, rm } from 'node:fs/promises';
import { tmpdir } from 'node:os';
import { join } from 'node:path';
import test from 'node:test';
import { isLoginScreen, readSession, webUrl, writeSession } from '../session.mjs';

test('recognizes MAX login without treating generic outages as a login request', () => {
  const url = 'https://web.max.ru/';
  const qr = 'Войдите в MAX по QR-коду\n\nНаведите камеру на QR-код, чтобы войти в профиль или скачать приложение';
  assert.equal(isLoginScreen({ url, text: qr }), true);
  assert.equal(isLoginScreen({ url, text: 'С каким номером телефона хотите войти?', hasPhoneField: true }), true);
  assert.equal(isLoginScreen({ url, text: 'Введите код', hasCodeField: true }), true);
  assert.equal(isLoginScreen({ url, text: 'Пароль для входа', hasPasswordField: true }), true);
  assert.equal(isLoginScreen({ url, text: 'Сервис временно недоступен' }), false);
  assert.equal(isLoginScreen({ url, text: 'Введите номер телефона' }), false);
  assert.equal(isLoginScreen({ url: 'https://other.invalid/', text: qr }), false);
});

test('remembers the last opened MAX channel across process restarts', async t => {
  const dir = await mkdtemp(join(tmpdir(), 'max-session-test-'));
  t.after(() => rm(dir, { recursive: true, force: true }));
  const file = join(dir, 'session.json');
  assert.deepEqual(await readSession(file), { channelUrl: null, hasReadChannel: false });
  const state = { hasReadChannel: true, channelUrl: 'https://web.max.ru/channel' };
  await writeSession(file, state);
  assert.deepEqual(await readSession(file), state);
  assert.equal(webUrl('https://web.max.ru@other.invalid/channel'), null);
});
