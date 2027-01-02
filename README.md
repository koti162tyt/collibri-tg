# collibri-tg — транспорт Telegram для Collibri

Модуль-транспорт: держит именованных Telegram-ботов, забирает апдейты
(`getUpdates`) и публикует их в шину Collibri. Никакой логики моста,
привязок и кармы здесь нет — это работа соседних модулей.

Устроен по скелету `example-module`: `bot.py` — точка входа (сигналы, коды
выхода, `--once`), `worker.py` — поллинг и отправка, `web.py` — HTTP-API.
Курсоры getUpdates и курсор событий шины хранятся в `data/state.json` и
переживают перезапуск.

## Что умеет

- **Приём:** именованные боты (`main` и любые дополнительные из
  `TG_BOT_<ИМЯ>`); поллинг `getUpdates` (с предварительным `deleteWebhook`
  на каждый бот), публикация событий `telegram.update` в шину (общий поток)
  и `telegram.update.<bot>` — отдельно по каждому боту.
- **Отправка:** HTTP-методы через панель:
  - `POST /send` — текст;
  - `POST /send_media` — фото/видео/документ (по `file_id`, URL или
    локальному пути);
  - `POST /file` — скачать файл Telegram по `file_id`;
  - `GET /chat/<chat_id>` — `getChat`.
- **Команды из шины:** модуль также опрашивает события `telegram.send`
  и выполняет их (то же, что HTTP-методы, но через шину).
- **Управление ботами:** `GET/POST /bots`, `DELETE /bots/<name>`.

## Боты: main и сколько угодно своих

Боты задаются токенами в окружении. В `module.yaml` объявлены оба префикса:
`tg_bot_*` (основной) и `telegram_token_*` (старый, для совместимости).
Ядро Collibri отдаёт транспорту **все** переменные окружения с этими
префиксами, поэтому новый бот — это одна переменная:

```
TG_BOT_MAIN            → main        (обязательно)
TG_BOT_REPEATER_1      → repeater_1
TG_BOT_REPEATER_2      → repeater_2
TG_BOT_SALES           → sales       (любое имя, сколько угодно)
TG_BOT_AI              → ai
```

Старые имена тоже работают без изменений:

```
TELEGRAM_TOKEN_MAIN    → main
TELEGRAM_TOKEN_AI      → ai
```

Имя бота — то, что после `TG_BOT_` или `TELEGRAM_TOKEN_`, в нижнем регистре;
дефис и пробел превращаются в `_`. Пустые переменные игнорируются. Один и
тот же токен у двух ботов запрещён (Telegram отдаст апдейты только одному).
Если заданы оба префикса для одного имени, побеждает `TG_BOT_`; при этом
старый префикс может задавать других ботов (например, `TG_BOT_MAIN` и
`TELEGRAM_TOKEN_SALES` одновременно). `main` нужен хотя бы в одном из
префиксов.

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
| `TG_BOT_MAIN` | да | токен главного бота (или старый `TELEGRAM_TOKEN_MAIN`) |
| `TG_BOT_<ИМЯ>` | нет | токены любых дополнительных ботов |
| `TELEGRAM_TOKEN_MAIN` | нет | старый токен главного бота (если нет `TG_BOT_MAIN`) |
| `TELEGRAM_TOKEN_<ИМЯ>` | нет | старые токены дополнительных ботов |

В `module.yaml` оба префикса объявлены с `required: false`: ядро запускает
модуль, если задан хотя бы один из них, а наличие `main` и непустые токены
транспорт проверяет сам при старте (без `main` — код 1 и сообщение в лог).

Шину модуль получает от ядра автоматически: `PANEL_URL`,
`PANEL_INTERNAL_TOKEN`, `PANEL_MODULE_PORT` (при `web: true`).

## Хелпер для соседних модулей

Чтобы модулю-потребителю не собирать HTTP-запросы вручную, в репозитории
лежит `transport_client.py` (только стандартная библиотека). Скопируй его
рядом с `link.py`:

```python
from link import Link
from transport_client import TelegramClient

tg = TelegramClient(Link())
tg.send(-100123, "Привет", sender="ai")
tg.send_media(-100123, file_id, kind="photo", caption="Фото", sender="ai")
tg.send_media_group(-100123, [{"media": file_id, "kind": "photo", "caption": "Фото"}], sender="ai")
tg.edit(-100123, 42, text="Новый текст", sender="ai")
tg.forum_topic(-100123, "Новости", sender="ai")
tg.chat_member(-100123, 111, sender="ai")
tg.user_photos(111)
tg.add_bot("ai", "<токен>")            # зарегистрировать бота на ходу
updates = tg.watch_updates(since=cursor)
```

Принцип: транспорт — общий реестр ботов, соседний модуль добавляет своего
бота одной строкой (`tg.add_bot`) или переменной `TG_BOT_<ИМЯ>` в окружении
панели и дальше обращается к транспорту по имени бота (`sender`/`bot`).
Отправлять через бота может любой модуль: права «владельца» у бота нет,
достаточно указать `sender`. Слушать конкретного бота — `tg.watch_updates(since=cursor, bot="ai")`.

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

### Два topic для апдейтов: общий и на каждого бота

Каждый апдейт публикуется дважды:

- `telegram.update` — все апдейты всех ботов (обратная совместимость);
- `telegram.update.<имя бота>` — только этот бот. Имя нормализовано так же,
  как имена ботов: нижний регистр, дефис и пробел → `_` (`TG_BOT_SALES` →
  `telegram.update.sales`).

Модулю, которому нужен один бот, достаточно подписаться на его topic:

```python
from link import Link
from transport_client import TelegramClient

tg = TelegramClient(Link())          # ключ по умолчанию collibri-tg
cursor = 0
while True:
    res = tg.watch_updates(since=cursor, bot="ai")   # topic telegram.update.ai
    cursor = res["cursor"]
    for event in res["events"]:
        payload = event["payload"]
        ...
```

Напрямую через шину:

```python
res = link.events(since=cursor, topics=["telegram.update.ai"], limit=100)
cursor = res["cursor"]   # {"events": [...], "cursor": N, "newest": M, "dropped": bool}
```

Важно:

- **у каждого читающего свой курсор.** Шина отдаёт события новее переданного
  `since` и не привязывает topic к одному потребителю. Несколько модулей
  могут одновременно читать один и тот же `telegram.update.ai` (или общий
  `telegram.update`) и получат каждый свою копию; курсор хранит сам читающий;
- `getUpdates` остаётся **один на токен**, внутри транспорта (свой поток
  поллинга на бота). Несколько модулей не создают второй опрос и не получают
  `409 Conflict` — они читают уже опубликованные события;
- если у апдейта нет `bot` (пустое/неизвестное имя), он уходит только в общий
  `telegram.update` и публикацию не ломает;
- `res["dropped"] == True` — читающий отстал больше, чем живёт буфер шины,
  часть событий потеряна;
- подписка на `telegram.update.<bot>` не отменяет публикацию в общий topic,
  поэтому старые потребители продолжают работать без изменений.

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
Для цитаты добавь `quote` и `quote_entities` (при наличии `reply_to`).

### HTTP-методы

```http
POST /send            {"chat_id": -100123, "text": "Привет", "sender": "main",
                       "reply_to": 41, "quote": "цитата", "quote_entities": [...],
                       "thread_id": null, "parse_mode": "HTML", "disable_preview": true}
POST /send_media      {"chat_id": -100123, "media": "<file_id>", "kind": "photo", "caption": "...",
                       "sender": "main", "reply_to": 41, "quote": "цитата"}
POST /send_media_group {"chat_id": -100123, "items": [{"media": "<file_id>", "kind": "photo", "caption": "..."},
                                                      {"media": "https://...", "kind": "video"}],
                        "sender": "main", "thread_id": null, "reply_to": 41}
POST /edit            {"chat_id": -100123, "message_id": 42, "text": "новый текст",
                       "sender": "main", "parse_mode": "HTML"}
POST /edit            {"chat_id": -100123, "message_id": 42, "caption": "новая подпись", "sender": "main"}
POST /forum_topic     {"chat_id": -100123, "name": "Новости", "sender": "main"}
POST /file            {"file_id": "<file_id>", "sender": "main"}
GET  /chat/<chat_id>                      # getChat
GET  /chat/<chat_id>/member/<user_id>     # getChatMember: {"ok": true, "member": {...}}
GET  /user/<user_id>/photos               # getUserProfilePhotos: {"ok": true, "photos": [...], "total_count": N}
GET  /stats                               # счётчики и боты
GET  /health
```

Ответы:

- `/send`, `/send_media` → `{"ok": true, "message_id": ...}`;
- `/send_media_group` → `{"ok": true, "message_ids": [...]}` (по одному на элемент альбома);
- `/edit` → `{"ok": true, "message_id": ...}`;
- `/forum_topic` → `{"ok": true, "message_thread_id": ...}`;
- `/chat/<id>/member/<user_id>` → `{"ok": true, "member": {"user_id": ..., "status": "administrator|member|...", "can_*": ...}}` — поля прав как отдаёт Telegram;
- `/user/<id>/photos` → `{"ok": true, "photos": [[{"file_id": "...", "width": 640, "height": 640, ...}]], "total_count": N}`.

Цитата (`quote`, `quote_entities`) передаётся в `reply_parameters` вместе с `message_id` и `allow_sending_without_reply` — только когда указан `reply_to`. `quote_entities` — разметка цитаты в формате Telegram MessageEntity. В `send_media_group` элемент `items` — `{"media": file_id|URL|локальный путь, "kind": "photo|video|animation|audio|document", "caption": "...", "parse_mode": "..."}`; при локальных файлах транспорт сам собирает multipart с `attach://fileN`.

Все методы принимают `sender` — имя бота (по умолчанию `main`); права «владельца» у бота нет, слать может любой модуль. В `send_media_group` альбом Telegram допускает от 2 до 10 элементов.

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
set TG_BOT_MAIN=...
python bot.py
python bot.py --once     # одна итерация и штатный выход с кодом 0
```

Без `PANEL_URL`/`PANEL_INTERNAL_TOKEN` модуль работает, но апдейты никуда
не публикует — только отвечает на HTTP-методы (порт `TG_WEB_PORT`, по
умолчанию 8090). Под панелью порт задаёт `PANEL_MODULE_PORT`.

## История

Краткие записи о выполненных заданиях (файлы, коммиты, как проверить, ограничения).

- **2026-12-15 — транспорт Telegram.** Боты из окружения (`TG_BOT_*`, старый `TELEGRAM_TOKEN_*`), поллинг `getUpdates` с `deleteWebhook`, отправка и медиа через HTTP и шину. Файлы: `bot.py`, `worker.py`, `web.py`, `link.py`. Коммит `678d91a`. Проверка: `python ci_check.py`.
- **2026-12-18 — скелет example-module и CI.** `bot.py`/`worker.py`/`web.py`, персистентные курсоры `tg_offsets` и `link_cursor`, `--once`, хелпер `transport_client.py`, workflow. Коммит `04276ad`. Проверка: `python -m py_compile ...` + `python ci_check.py`.
- **2026-12-27 — CI ядра.** В `module.yaml` добавлены `checks` (compile, transport). Коммит `ab26d10`.
- **2026-12-30 — topic на каждого бота.** Каждый апдейт публикуется в `telegram.update` и `telegram.update.<bot>`; `watch_updates(..., bot=...)`; независимые курсоры читателей. Файлы: `bot.py`, `worker.py`, `transport_client.py`, `ci_check.py`. Коммит `0d81723`.
- **2026-12-30 — приём `TELEGRAM_TOKEN_*`.** Оба префикса объявлены в `module.yaml` с `required: false`; `TG_BOT_*` важнее; наличие `main` проверяет транспорт. Файлы: `module.yaml`, `README.md`, `ci_check.py`. Коммит `92d3f0c`.
- **2026-12-30 — цитаты, правка, темы, членство, альбомы, фото.** Новые поля и методы: `quote`/`quote_entities`, `POST /edit`, `POST /forum_topic`, `GET /chat/<id>/member/<uid>`, `POST /send_media_group`, `GET /user/<id>/photos`, хелпер и README. Файлы: `worker.py`, `web.py`, `transport_client.py`, `ci_check.py`, `README.md`. Коммит `1509007`. Проверка: `python ci_check.py`. Ограничения: лимиты Telegram (4096 символов текста, 1024 подписи, 2–10 элементов альбома); медиа 50 МБ; только поллинг, вебхук не поддерживается.
- **2027-01-02 — раздел «История».** Добавлены записи о заданиях и правило: значения токенов и секретов в README не записываются, только имена переменных. Проверка: сверить даты и коммиты с `git log`.
