import { readFile, rename, writeFile } from 'node:fs/promises';

export const webOrigin = 'https://web.max.ru';

export function webUrl(value) {
  try {
    const url = new URL(value);
    return url.origin === webOrigin && !url.username && !url.password ? url.href : null;
  } catch {
    return null;
  }
}

// Require a visible MAX sign-in prompt and corroborating instructions or a form.
export function isLoginScreen({ url, text, hasPhoneField = false, hasCodeField = false, hasPasswordField = false }) {
  if (!webUrl(url)) return false;
  const normalized = text.replace(/\s+/gu, ' ').trim();
  return (/Войдите в MAX по QR-коду/iu.test(normalized) &&
          /Наведите камеру на QR-код|Войти по номеру телефона/iu.test(normalized)) ||
    (hasPhoneField && /(?:Войти по номеру телефона|Введите номер телефона|С каким номером телефона хотите войти)/iu.test(normalized)) ||
    (hasCodeField && /(?:Код подтверждения|Введите код)/iu.test(normalized)) ||
    (hasPasswordField && /(?:Пароль для входа|Введите пароль)/iu.test(normalized));
}

export async function readSession(file) {
  try {
    const state = JSON.parse(await readFile(file, 'utf8'));
    return {
      channelUrl: webUrl(state.channelUrl),
      hasReadChannel: state.hasReadChannel === true,
    };
  } catch (error) {
    if (error.code !== 'ENOENT') throw error;
    return { channelUrl: null, hasReadChannel: false };
  }
}

export async function writeSession(file, state) {
  const temp = file + '.tmp';
  await writeFile(temp, JSON.stringify(state) + '\n', { mode: 0o600 });
  await rename(temp, file);
}
