# collibri-tg — транспорт Telegram для Collibri

Модуль-транспорт: держит до трёх Telegram-ботов, забирает апдейты
(`getUpdates`) и публикует их в шину Collibri. Никакой логики моста,
привязок и кармы здесь нет — это работа соседних модулей.

## Что умеет

- **Приём:** боты по умолчанию (`main`, `repeater1`, `repeater2`) и любые
  дополнительные из `TELEGRAM_TOKEN_<ИМЯ>`; поллинг `getUpdates`,
  публикация событий `telegram.update` в шину.
- **Отправка:** HTTP-методы через панель:
  - `POST /send` — текст;
  - `POST /send_media` — фото/видео/документ (по `file_id`, URL или
    локальному пути);
  - `POST /file` — скачать файл Telegram по `file_id`;
  - `GET /chat/<chat_id>` — `getChat`.
- **Команды из шины:** модуль также опрашивает события `telegram.send`
  и выполняет их (то же, что HTTP-методы, но через шину).

## Боты: три по умолчанию и сколько угодно своих

Боты задаются токенами в окружении. Ядро Collibri передаёт модулю всё своё
окружение, поэтому новый бот — это **одна переменная**:

```
TELEGRAM_TOKEN_MAIN        → main        (обязательно)
TELEGRAM_TOKEN_REPEATER_1  → repeater_1
TELEGRAM_TOKEN_REPEATER_2  → repeater_2
TELEGRAM_TOKEN_SALES       → sales       (любое имя, сколько угодно)
TELEGRAM_TOKEN_WHATEVER    → whatever
```

Имя бота — то, что после `TELEGRAM_TOKEN_`, в нижнем регистре; дефис и
пробел превращаются в `_`. Пустые переменные игнорируются. Один и тот же
токен у двух ботов запрещён (Telegram отдаст апдейты только одному).

Добавлять/убирать ботов можно и на ходу, без перезапуска модуля:

```http
POST   /bots          {"name": "sales", "token": "<токен>"}   # добавить и начать опрос
DELETE /bots/sales                                           # убрать
GET    /bots                                                 # список
```

Добавленные на ходу боты сохраняются в `data/bots.json` и поднимаются
после перезапуска. Главного бота (`main`) убрать нельзя.

В `/stats` и `telegram.update` имя бота — в поле `bot`; в исходящих
запросах его указывают полем `sender` (`main` по умолчанию).

## Переменные окружения

Модуль сам объявляет их в `module.yaml`; ядро подставляет значения из
своего окружения:

| Переменная | Обязательна | Назначение |
|---|---|---|
| `TELEGRAM_TOKEN_MAIN` | да | токен главного бота |
| `TELEGRAM_TOKEN_REPEATER_1` | нет | токен первого повторителя |
| `TELEGRAM_TOKEN_REPEATER_2` | нет | токен второго повторителя |

Шину модуль получает от ядра автоматически: `PANEL_URL`,
`PANEL_INTERNAL_TOKEN`, `PANEL_MODULE_PORT` (при `web: true`).

## События и методы шины

### Исходящее событие: `telegram.update`

Payload — плоский снимок сообщения:

```json
{
  "bot": "main",
  "update_id": 123456789,
  "kind": "message",
  "chat": {"id": -100123, "type": "supergroup", "title": "Чат", "is_forum": false},
  "message_id": 42,
  "date": 1730000000,
  "sender": {"id": 111, "username": "user", "first_name": "Имя", "is_bot": false},
  "text": "привет",
  "caption": null,
  "entities": [],
  "media": {"kind": "photo", "file_id": "...", "file_size": 12345, "mime_type": null},
  "reply_to": 41,
  "thread_id": null,
  "media_group_id": null
}
```

`kind` содержит тип апдейта: `message`, `edited_message`, `channel_post`,
`edited_channel_post`. Правки обрабатываются так же, как новые сообщения.

### Исходящие события для модуля: `telegram.send`

Сосед может попросить отправить сообщение событием:

```json
{
  "chat_id": -100123,
  "text": "Привет",
  "sender": "main",
  "thread_id": null,
  "reply_to": 42,
  "parse_mode": "HTML"
}
```

С медиа: вместо `text` — `media` (file_id/URL/путь) и `kind`.

### HTTP-методы

```http
POST /send        {"chat_id": -100123, "text": "Привет", "sender": "main"}
POST /send_media  {"chat_id": -100123, "media": "<file_id>", "kind": "photo", "caption": "..."}
POST /file        {"file_id": "<file_id>"}
GET  /stats       # счётчики и боты
GET  /health
```

`/send` и `/send_media` возвращают `{"ok": true, "message_id": ...}`.

## Запуск

Под панелью Collibri:

```yaml
modules:
  - repo: https://github.com/koti162tyt/collibri-tg
    key: collibri-tg
```

Ядро клонирует репозиторий, поставит зависимости (их нет) и запустит
`bot.py` отдельным процессом. Токены берутся из окружения ядра.

Автономно (для отладки):

```bash
set TELEGRAM_TOKEN_MAIN=...
python bot.py
```

Без `PANEL_URL`/`PANEL_INTERNAL_TOKEN` модуль работает, но апдейты никуда
не публикует — только отвечает на HTTP-методы (порт `TG_WEB_PORT`, по
умолчанию 8090).
