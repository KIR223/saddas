# Настройка Yandex AI Studio для импорта MAX

Импортёр уже содержит промпт и правила обработки. Он вызывает модель из Model Gallery через OpenAI-совместимый Chat Completions API, получает JSON и локально проверяет даты и пары. Создавать или публиковать отдельного агента в Canvas для этого проекта не нужно.

## 1. Выберите облако, каталог и оплату

1. Откройте [Yandex AI Studio](https://aistudio.yandex.ru/) и войдите в свой аккаунт.
2. Выберите облако и каталог, где будет работать сервис. Можно использовать `default` или выделить отдельный каталог. Привяжите активный платёжный аккаунт и используйте **оплату по потреблению**. Импортёр использует API с оплатой за запросы. [Быстрый старт Model Gallery](https://aistudio.yandex.ru/ru/docs/ai-studio/quickstart/).
3. В верхней части AI Studio наведите курсор на название каталога и скопируйте его **идентификатор**. Он понадобится для `YANDEX_FOLDER_ID`. [Роли и каталог](https://aistudio.yandex.ru/ru/docs/ai-studio/api-ref/authentication).

## 2. Создайте API-ключ

**Быстрый способ.** В правом верхнем углу AI Studio нажмите **Создать API-ключ**. Назовите его, например, `melmk-max-schedule`, выберите срок действия и нажмите **Создать**. AI Studio создаст сервисный аккаунт с преднастроенным доступом. Скопируйте **секретный ключ** сразу. После закрытия окна его значение больше не отображается. Для этого способа нужны права `resource-manager.admin` в каталоге. [Создание API-ключа](https://aistudio.yandex.ru/ru/docs/ai-studio/operations/get-api-key).

**Ключ с узкими правами.** В консоли Yandex Cloud откройте нужный каталог, затем **Identity and Access Management → Сервисные аккаунты**. Создайте отдельный аккаунт `melmk-max-schedule` и назначьте ему роль `ai.languageModels.user` на этот каталог. В карточке аккаунта выберите **Создать новый ключ → Создать API-ключ** и задайте область действия `yc.ai.languageModels.execute`. Скопируйте секрет. [Управление API-ключами](https://yandex.cloud/ru/docs/iam/operations/authentication/manage-api-keys) · [Роли AI Studio](https://aistudio.yandex.ru/ru/docs/ai-studio/security/).

Для работы импортёра нужны две строки. `YANDEX_FOLDER_ID` — ID каталога. `YANDEX_API_KEY` — секретная часть API-ключа, которую консоль показывает при создании. ID ключа служит для управления ключом. IAM-токен вручную получать не требуется.

## 3. Оставьте параметры модели по умолчанию

В проекте используется **Qwen3.6 35B**. Модель принимает текст и изображения. Импортёр передаёт изображение, например, когда PDF отсканирован и таблица не извлекается. [Мультимодальные модели Yandex AI Studio](https://aistudio.yandex.ru/ru/docs/ai-studio/operations/generation/multimodels-request).

- Модель — `gpt://<идентификатор_каталога>/qwen3.6-35b-a3b`.
- API — `https://ai.api.cloud.yandex.net/v1/chat/completions`.
- Формат ответа — JSON по схеме, которую отправляет код. Промпт, историю и инструменты в интерфейсе AI Studio настраивать не требуется. Параметры температуры и лимита токенов текущий импортёр отдельно не задаёт.

На сервере из корня проекта создайте файл настроек, если его ещё нет.

```sh
test -f max-schedule/.env || cp max-schedule/.env.example max-schedule/.env
chmod 600 max-schedule/.env
```

Заполните его своими значениями. Укажите секрет без кавычек, угловых скобок и префикса `Api-Key`. Сервис сам добавляет нужный заголовок.

```dotenv
MODEL_PROVIDER=yandex
YANDEX_FOLDER_ID=ваш_ID_каталога
YANDEX_API_KEY=ваш_секретный_ключ
MAX_APPLY=0
```

`MODEL_NAME` и `MODEL_ENDPOINT` можно оставить закомментированными. Если записать URI модели вручную, в нём должен быть тот же ID каталога. `MAX_APPLY=0` оставляет импорт без записи в базу. Вызовы модели при dry-run оплачиваются по выбранному тарифу.

## 4. Проверьте подключение из контейнера

После запуска проекта выполните из корня репозитория:

```sh
docker compose -f docker-compose.yml -f compose.max.yml up -d --build max-schedule
docker compose -f docker-compose.yml -f compose.max.yml exec -T max-schedule \
  /opt/max-venv/bin/python - <<'PY'
from extract import make_request

result = make_request([{"type": "text", "text": "Расписание не меняется. Замены отсутствуют."}])
assert result["changes"] == [], result
print("Yandex AI Studio доступна, модель вернула JSON")
PY
```

Запрос проверяет доступ к модели и формат ответа. Он не использует MAX и не пишет в SQLite.

- **401** — проверьте секретную часть ключа и срок его действия.
- **403** — проверьте каталог, роль аккаунта, область действия ключа и активность платёжного аккаунта.
- **404 или сообщение о недоступной модели** — сверьте название модели, ID каталога и адрес API.
- Если обновили ключ в `.env`, повторите `docker compose -f docker-compose.yml -f compose.max.yml up -d max-schedule`, чтобы контейнер получил новые переменные. Обычный `docker compose restart` старые переменные не заменяет. [Разбор ошибок Yandex AI Studio](https://aistudio.yandex.ru/ru/docs/ai-studio/qa/).

После проверки продолжите по [гайду запуска импорта MAX](Импорт%20замен%20из%20MAX.md).
