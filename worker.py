"""
Логика транспорта Telegram, отделённая от запуска.

Модуль только перевозит данные между Telegram и шиной Collibri.
Никакой логики моста здесь нет: привязки «канал ↔ чат», реплики,
редактирование и карма живут в модулях ядра.

Боты: main (главный), repeater1 и repeater2 (ретрансляторы). Исходящие
по умолчанию шлёт main, либо того, кого попросил отправитель.

Курсор getUpdates и курсор событий шины сохраняются в data/state.json:
после перезапуска не теряются и не дублируются.

Зависимостей, кроме стандартной библиотеки, нет: HTTP к Telegram —
urllib. Поэтому модуль не ставит ничего через pip.
"""

from __future__ import annotations

import json
import os
import threading
import time
import urllib.error
import urllib.request
from pathlib import Path

# ============================================================
# КОНФИГУРАЦИЯ
# ============================================================

API_BASE = "https://api.telegram.org"

# Поля апдейта, которые мы пересылаем. Остальное — служебное.
UPDATE_TYPES = ("message", "edited_message", "channel_post", "edited_channel_post")

# Максимум, сколько Telegram отдаёт за один getUpdates.
POLL_LIMIT = 100
POLL_TIMEOUT = 30

# Чтение getUpdates таймаутом больше HTTP-таймаута: иначе запрос рвётся
# раньше, чем Telegram успевает ответить. Лонг-поллинг ждёт до POLL_TIMEOUT.
HTTP_TIMEOUT = POLL_TIMEOUT + 20

# Предел file_size в preferences, чтобы не тянуть многомегабайтные файлы.
MAX_MEDIA_BYTES = 50 * 1024 * 1024

# Папка для скачанных файлов и состояния (в папке модуля).
DATA_DIR = Path(__file__).resolve().parent / "data"
STATE_FILE = DATA_DIR / "state.json"


def log(message: str) -> None:
    print(f"[collibri-tg] {message}", flush=True)


class StateStore:
    """Состояние модуля в data/state.json.

    Здесь живут курсоры: offset getUpdates для каждого бота и курсор
    событий шины. Файл переживает перезапуск модуля и пишется атомарно
    (через временный файл и replace), чтобы сбой записи не портил данные.
    """

    def __init__(self, path: Path | None = None) -> None:
        self.path = path or STATE_FILE
        self._lock = threading.Lock()
        self._data: dict = self._load()

    def _load(self) -> dict:
        try:
            data = json.loads(self.path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return {}
        return data if isinstance(data, dict) else {}

    def save(self) -> None:
        with self._lock:
            self._write()

    def _write(self) -> None:
        try:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            tmp = self.path.with_suffix(".tmp")
            tmp.write_text(
                json.dumps(self._data, ensure_ascii=False, indent=2),
                encoding="utf-8",
            )
            tmp.replace(self.path)
        except OSError as e:
            log(f"не удалось сохранить состояние: {e}")

    def get(self, key: str, default=None):
        with self._lock:
            return self._data.get(key, default)

    def set(self, key: str, value, *, save: bool = True) -> None:
        with self._lock:
            self._data[key] = value
            if save:
                self._write()


# ============================================================
# КЛИЕНТ TELEGRAM
# ============================================================

class TelegramError(RuntimeError):
    """Ошибка ответа Telegram API."""


def _reply_parameters(reply_to: int | None, quote: str | None = None,
                      quote_entities: list | None = None) -> dict | None:
    """Собирает reply_parameters: message_id, allow_sending_without_reply, цитата."""
    if not reply_to:
        return None
    params: dict = {
        "message_id": reply_to,
        "allow_sending_without_reply": True,
    }
    if quote:
        params["quote"] = quote
    if quote_entities:
        params["quote_entities"] = quote_entities
    return params


class TelegramBot:
    """Один бот: token, имя роли, username/id."""

    def __init__(self, name: str, token: str) -> None:
        self.name = name
        self.token = token
        self.username: str | None = None
        self.bot_id: int | None = None

    # ---------- низкоуровневый вызов ----------

    def _call(self, method: str, params: dict | None = None,
              timeout: float = HTTP_TIMEOUT) -> dict:
        url = f"{API_BASE}/bot{self.token}/{method}"

        data = None
        headers = {"Accept": "application/json"}
        if params:
            # Файлы multipart не поддерживаются здесь: для них отдельный путь.
            data = json.dumps(params, ensure_ascii=False).encode("utf-8")
            headers["Content-Type"] = "application/json"

        request = urllib.request.Request(url, data=data, headers=headers, method="POST")

        try:
            with urllib.request.urlopen(request, timeout=timeout) as response:
                payload = json.loads(response.read().decode("utf-8"))
        except urllib.error.HTTPError as e:
            # Telegram отдаёт текст ошибки в теле ответа.
            try:
                payload = json.loads(e.read().decode("utf-8"))
            except Exception:
                raise TelegramError(f"HTTP {e.code} на {method}") from None

        except urllib.error.URLError as e:
            raise TelegramError(f"сеть недоступна: {e.reason}") from None

        if not payload.get("ok"):
            code = payload.get("error_code")
            description = payload.get("description") or "неизвестная ошибка"
            raise TelegramError(f"{code}: {description}")

        return payload.get("result")

    # ---------- служебное ----------

    def get_me(self) -> dict:
        me = self._call("getMe")
        self.username = me.get("username")
        self.bot_id = me.get("id")
        return me

    def get_updates(self, offset: int | None = None) -> list[dict]:
        params = {"timeout": POLL_TIMEOUT, "limit": POLL_LIMIT}
        if offset is not None:
            params["offset"] = offset
        return self._call("getUpdates", params, timeout=HTTP_TIMEOUT)

    def delete_webhook(self) -> bool:
        """Снимает вебхук перед поллингом.

        Если к боту когда-либо привязывали вебхук, getUpdates отвечает
        409 Conflict. Снимаем его один раз при старте, иначе поллинг не
        начнётся.
        """
        return bool(self._call("deleteWebhook", {"drop_pending_updates": False}))

    def get_chat(self, chat_id: int) -> dict:
        return self._call("getChat", {"chat_id": chat_id})

    # ---------- отправка ----------

    def send_message(self, chat_id: int, text: str, *,
                     thread_id: int | None = None,
                     parse_mode: str | None = "HTML",
                     reply_to: int | None = None,
                     quote: str | None = None,
                     quote_entities: list | None = None,
                     disable_preview: bool = True) -> dict:
        params: dict = {
            "chat_id": chat_id,
            "text": text,
            "disable_web_page_preview": disable_preview,
        }
        if parse_mode:
            params["parse_mode"] = parse_mode
        if thread_id:
            params["message_thread_id"] = thread_id
        if reply_to:
            params["reply_parameters"] = _reply_parameters(reply_to, quote, quote_entities)
        return self._call("sendMessage", params)

    def send_media(self, chat_id: int, media: str, *,
                   caption: str | None = None,
                   kind: str = "document",
                   thread_id: int | None = None,
                   reply_to: int | None = None,
                   quote: str | None = None,
                   quote_entities: list | None = None,
                   parse_mode: str | None = "HTML") -> dict:
        """Отправляет файл: media — file_id Telegram, URL или локальный путь."""
        method = {
            "photo": "sendPhoto",
            "video": "sendVideo",
            "animation": "sendAnimation",
            "audio": "sendAudio",
            "voice": "sendVoice",
            "document": "sendDocument",
        }.get(kind, "sendDocument")

        field = {
            "sendPhoto": "photo",
            "sendVideo": "video",
            "sendAnimation": "animation",
            "sendAudio": "audio",
            "sendVoice": "voice",
            "sendDocument": "document",
        }.get(method, "document")

        params: dict = {"chat_id": chat_id}
        if caption:
            params["caption"] = caption
            if parse_mode:
                params["parse_mode"] = parse_mode
        if thread_id:
            params["message_thread_id"] = thread_id
        if reply_to:
            params["reply_parameters"] = _reply_parameters(reply_to, quote, quote_entities)

        local_path = Path(media)
        if local_path.is_file() and not str(media).startswith(("http://", "https://")):
            # Файл шлём одним multipart-запросом: результат — полноценный
            # ответ Telegram (message_id), второй вызов не нужен.
            return self._upload(method, params, local_path, field)

        params[field] = media
        return self._call(method, params)

    def edit_message(self, chat_id: int, message_id: int, *,
                     text: str | None = None,
                     caption: str | None = None,
                     parse_mode: str | None = "HTML",
                     disable_preview: bool = True) -> dict:
        """Правит текст (editMessageText) или подпись (editMessageCaption)."""
        if text is not None:
            params: dict = {
                "chat_id": chat_id,
                "message_id": message_id,
                "text": text,
                "disable_web_page_preview": disable_preview,
            }
            if parse_mode:
                params["parse_mode"] = parse_mode
            return self._call("editMessageText", params)

        if caption is not None:
            params = {
                "chat_id": chat_id,
                "message_id": message_id,
                "caption": caption,
            }
            if parse_mode:
                params["parse_mode"] = parse_mode
            return self._call("editMessageCaption", params)

        raise TelegramError("нужен text или caption")

    def create_forum_topic(self, chat_id: int, name: str) -> dict:
        """Создаёт тему форума. Возвращает результат с message_thread_id."""
        return self._call("createForumTopic", {"chat_id": chat_id, "name": name})

    def get_chat_member(self, chat_id: int, user_id: int) -> dict:
        """Участник чата: status и права (getChatMember)."""
        return self._call("getChatMember", {"chat_id": chat_id, "user_id": user_id})

    def get_user_profile_photos(self, user_id: int, *,
                                offset: int | None = None,
                                limit: int | None = None) -> dict:
        """Фотографии профиля пользователя (getUserProfilePhotos)."""
        params: dict = {"user_id": user_id}
        if offset is not None:
            params["offset"] = offset
        if limit is not None:
            params["limit"] = limit
        return self._call("getUserProfilePhotos", params)

    def send_media_group(self, chat_id: int, items: list[dict], *,
                         thread_id: int | None = None,
                         reply_to: int | None = None,
                         quote: str | None = None,
                         quote_entities: list | None = None) -> list[dict]:
        """Альбом: items = [{media, kind?, caption?}], media — file_id/URL/путь.

        Возвращает список отправленных сообщений (у каждого message_id).
        """
        if not items:
            raise TelegramError("альбом пуст: нужен хотя бы один элемент")

        params: dict = {"chat_id": chat_id}
        if thread_id:
            params["message_thread_id"] = thread_id
        if reply_to:
            params["reply_parameters"] = _reply_parameters(reply_to, quote, quote_entities)

        media_specs: list[dict] = []
        uploads: dict[str, Path] = {}
        for index, item in enumerate(items):
            if not isinstance(item, dict) or not item.get("media"):
                raise TelegramError(f"элемент альбома {index}: нужен media")
            kind = str(item.get("kind") or "photo")
            media_type = {
                "photo": "photo",
                "video": "video",
                "animation": "animation",
                "audio": "audio",
                "document": "document",
            }.get(kind, "document")
            media_value = item["media"]
            local_path = Path(str(media_value))
            if local_path.is_file() and not str(media_value).startswith(("http://", "https://")):
                field_name = f"file{index}"
                uploads[field_name] = local_path
                media_value = f"attach://{field_name}"

            spec: dict = {"type": media_type, "media": media_value}
            if item.get("caption"):
                spec["caption"] = item["caption"]
                spec["parse_mode"] = item.get("parse_mode") or "HTML"
            media_specs.append(spec)

        params["media"] = media_specs
        if uploads:
            return self._upload_group(params, uploads)
        return self._call("sendMediaGroup", params)

    def _upload_group(self, params: dict, uploads: dict[str, Path]) -> list[dict]:
        """sendMediaGroup с локальными файлами: attach://fileN в multipart."""
        boundary = f"----collibri{int(time.time() * 1000)}"
        parts: list[bytes] = []
        for key, value in params.items():
            if isinstance(value, (dict, list)):
                value = json.dumps(value, ensure_ascii=False)
            parts.append(
                f"--{boundary}\r\n"
                f"Content-Disposition: form-data; name=\"{key}\"\r\n\r\n"
                f"{value}\r\n".encode("utf-8")
            )

        body = b"".join(parts)
        for field_name, path in uploads.items():
            body += (
                f"--{boundary}\r\n"
                f"Content-Disposition: form-data; name=\"{field_name}\"; "
                f"filename=\"{path.name}\"\r\n"
                f"Content-Type: application/octet-stream\r\n\r\n"
            ).encode("utf-8") + path.read_bytes() + b"\r\n"
        body += f"--{boundary}--\r\n".encode("utf-8")

        request = urllib.request.Request(
            f"{API_BASE}/bot{self.token}/sendMediaGroup",
            data=body,
            headers={
                "Content-Type": f"multipart/form-data; boundary={boundary}",
                "Accept": "application/json",
            },
            method="POST",
        )
        try:
            with urllib.request.urlopen(request, timeout=120) as response:
                payload = json.loads(response.read().decode("utf-8"))
        except urllib.error.HTTPError as e:
            try:
                payload = json.loads(e.read().decode("utf-8"))
            except Exception:
                raise TelegramError(f"альбом не отправлен: HTTP {e.code}") from None
        except Exception as e:
            raise TelegramError(f"альбом не отправлен: {e}") from None

        if not payload.get("ok"):
            raise TelegramError(f"{payload.get('error_code')}: {payload.get('description')}")
        return payload.get("result") or []

    def _upload(self, method: str, params: dict, path: Path, field: str) -> dict:
        """Multipart-загрузка локального файла. Возвращает результат Telegram."""
        boundary = f"----collibri{int(time.time() * 1000)}"
        parts = []

        for key, value in params.items():
            if isinstance(value, (dict, list)):
                value = json.dumps(value, ensure_ascii=False)
            parts.append(
                f"--{boundary}\r\n"
                f"Content-Disposition: form-data; name=\"{key}\"\r\n\r\n"
                f"{value}\r\n".encode("utf-8")
            )

        body = b"".join(parts)
        body += (
            f"--{boundary}\r\n"
            f"Content-Disposition: form-data; name=\"{field}\"; "
            f"filename=\"{path.name}\"\r\n"
            f"Content-Type: application/octet-stream\r\n\r\n"
        ).encode("utf-8") + path.read_bytes() + b"\r\n"
        body += f"--{boundary}--\r\n".encode("utf-8")

        request = urllib.request.Request(
            f"{API_BASE}/bot{self.token}/{method}",
            data=body,
            headers={
                "Content-Type": f"multipart/form-data; boundary={boundary}",
                "Accept": "application/json",
            },
            method="POST",
        )

        try:
            with urllib.request.urlopen(request, timeout=120) as response:
                payload = json.loads(response.read().decode("utf-8"))
        except urllib.error.HTTPError as e:
            try:
                payload = json.loads(e.read().decode("utf-8"))
            except Exception:
                raise TelegramError(f"загрузка файла не удалась: HTTP {e.code}") from None
        except Exception as e:
            raise TelegramError(f"загрузка файла не удалась: {e}") from None

        if not payload.get("ok"):
            raise TelegramError(f"{payload.get('error_code')}: {payload.get('description')}")

        return payload.get("result") or {}

    def get_file(self, file_id: str) -> dict:
        return self._call("getFile", {"file_id": file_id})

    def download_file(self, file_path: str, file_id: str | None = None) -> Path:
        """Скачивает файл Telegram в data/ и возвращает локальный путь."""
        url = f"{API_BASE}/file/bot{self.token}/{file_path}"
        DATA_DIR.mkdir(parents=True, exist_ok=True)

        name = file_path.split("/")[-1]
        target = DATA_DIR / name

        request = urllib.request.Request(url)
        with urllib.request.urlopen(request, timeout=120) as response:
            target.write_bytes(response.read())

        return target


# ============================================================
# НОРМАЛИЗАЦИЯ АПДЕЙТА
# ============================================================

def _chat_info(chat: dict) -> dict:
    return {
        "id": chat.get("id"),
        "type": chat.get("type"),
        "title": chat.get("title"),
        "username": chat.get("username"),
        "is_forum": bool(chat.get("is_forum")),
    }


def _user_info(user: dict | None) -> dict | None:
    if not user:
        return None
    return {
        "id": user.get("id"),
        "username": user.get("username"),
        "first_name": user.get("first_name"),
        "last_name": user.get("last_name"),
        "is_bot": bool(user.get("is_bot")),
    }


def _media_info(message: dict) -> dict | None:
    """Что за медиа в сообщении: kind + file_id + метаданные."""
    for kind, key in (
        ("photo", "photo"),
        ("video", "video"),
        ("animation", "animation"),
        ("audio", "audio"),
        ("voice", "voice"),
        ("document", "document"),
        ("sticker", "sticker"),
    ):
        value = message.get(key)
        if not value:
            continue

        # У фото — список размеров, берём самый крупный.
        if isinstance(value, list):
            value = max(value, key=lambda item: item.get("file_size") or 0)

        return {
            "kind": kind,
            "file_id": value.get("file_id"),
            "file_unique_id": value.get("file_unique_id"),
            "file_size": value.get("file_size"),
            "mime_type": value.get("mime_type"),
            "width": value.get("width"),
            "height": value.get("height"),
            "duration": value.get("duration"),
            "file_name": value.get("file_name"),
            "caption": message.get("caption"),
        }

    return None


def normalize_update(bot_name: str, update: dict) -> dict | None:
    """
    Превращает апдейт Telegram в плоский словарь для шины.

    Возвращает None для типов, которые не тащим (my_chat_member и прочее).
    """
    kind = None
    message = None

    for key in UPDATE_TYPES:
        if key in update:
            kind = key
            message = update[key]
            break

    if kind is None or message is None:
        return None

    chat = message.get("chat") or {}
    sender = _user_info(message.get("from"))
    media = _media_info(message)

    return {
        "bot": bot_name,
        "update_id": update.get("update_id"),
        "kind": kind,
        "chat": _chat_info(chat),
        "message_id": message.get("message_id"),
        "date": message.get("date"),
        "edit_date": message.get("edit_date"),
        "sender": sender,
        "text": message.get("text"),
        "caption": message.get("caption"),
        "entities": message.get("entities") or message.get("caption_entities") or [],
        "media": media,
        "reply_to": (message.get("reply_to_message") or {}).get("message_id"),
        "thread_id": message.get("message_thread_id"),
        "forum_topic_created": bool(message.get("forum_topic_created")),
        "is_topic_message": bool(message.get("is_topic_message")),
        "forward_origin": message.get("forward_origin"),
        "media_group_id": message.get("media_group_id"),
        "raw": message,
    }


# ============================================================
# ПОЛЛЕР
# ============================================================

class TelegramTransport:
    """
    Поллинг и отправка.

    Поллер у каждого бота свой поток: Telegram не любит, когда один
    getUpdates ждёт дольше остальных. Внутри потока — цикл с курсором
    (offset = последний update_id + 1).
    """

    def __init__(self, bots: dict[str, TelegramBot], publish,
                 state: StateStore | None = None) -> None:
        self.bots = bots
        self.publish = publish
        self.state = state or StateStore()
        self._stop = threading.Event()
        self._threads: list[threading.Thread] = []
        # Курсоры getUpdates: переживают перезапуск модуля. Без этого
        # Telegram после рестарта отдаёт те же апдейты заново.
        saved = self.state.get("tg_offsets") or {}
        self._cursor: dict[str, int | None] = {
            name: (saved.get(name) if isinstance(saved, dict) else None)
            for name in bots
        }
        # Флаг на каждого бота: удалённый бот прекращает опрос, даже если
        # общий стоп ещё не поднят.
        self._bot_stop: dict[str, threading.Event] = {}
        self.stats = {
            "updates": 0,
            "published": 0,
            "poll_errors": 0,
            "send_errors": 0,
            "last_error": None,
        }
        self._lock = threading.Lock()

    # ---------- статус ----------

    def snapshot(self) -> dict:
        with self._lock:
            stats = dict(self.stats)
        stats["bots"] = {
            name: {"username": bot.username, "bot_id": bot.bot_id}
            for name, bot in self.bots.items()
        }
        stats["running"] = not self._stop.is_set()
        return stats

    # ---------- отправка ----------

    def send_message(self, sender: str | None, chat_id: int, text: str, **kwargs) -> dict:
        bot = self._bot(sender)
        try:
            return bot.send_message(chat_id, text, **kwargs)
        except TelegramError as e:
            self._bump("send_errors", str(e))
            raise

    def send_media(self, sender: str | None, chat_id: int, media: str, **kwargs) -> dict:
        bot = self._bot(sender)
        try:
            return bot.send_media(chat_id, media, **kwargs)
        except TelegramError as e:
            self._bump("send_errors", str(e))
            raise

    def get_chat(self, chat_id: int, sender: str | None = None) -> dict:
        """Информация о чате (getChat)."""
        return self._bot(sender).get_chat(chat_id)

    def edit_message(self, sender: str | None, chat_id: int, message_id: int, **kwargs) -> dict:
        """Правка текста или подписи сообщения."""
        bot = self._bot(sender)
        try:
            return bot.edit_message(chat_id, message_id, **kwargs)
        except TelegramError as e:
            self._bump("send_errors", str(e))
            raise

    def create_forum_topic(self, sender: str | None, chat_id: int, name: str) -> dict:
        """Создать тему форума."""
        bot = self._bot(sender)
        try:
            return bot.create_forum_topic(chat_id, name)
        except TelegramError as e:
            self._bump("send_errors", str(e))
            raise

    def get_chat_member(self, sender: str | None, chat_id: int, user_id: int) -> dict:
        """Участник чата: status и права."""
        return self._bot(sender).get_chat_member(chat_id, user_id)

    def get_user_profile_photos(self, sender: str | None, user_id: int, **kwargs) -> dict:
        """Фотографии профиля пользователя Telegram."""
        return self._bot(sender).get_user_profile_photos(user_id, **kwargs)

    def send_media_group(self, sender: str | None, chat_id: int, items: list[dict], **kwargs) -> list[dict]:
        """Альбом: список отправленных сообщений."""
        bot = self._bot(sender)
        try:
            return bot.send_media_group(chat_id, items, **kwargs)
        except TelegramError as e:
            self._bump("send_errors", str(e))
            raise

    def download_file(self, file_id: str, sender: str | None = None) -> dict:
        """Скачивает файл Telegram по file_id в data/."""
        bot = self._bot(sender)
        info = bot.get_file(file_id)
        path_local = bot.download_file(info["file_path"], file_id)
        return {
            "file_path": info.get("file_path"),
            "local_path": str(path_local),
            "file_size": info.get("file_size"),
        }

    def _bot(self, sender: str | None) -> TelegramBot:
        name = normalize_bot_name(sender) or "main"
        with self._lock:
            if name not in self.bots:
                raise TelegramError(
                    f"неизвестный бот {name!r}; есть: {', '.join(sorted(self.bots))}"
                )
            return self.bots[name]

    # ---------- управление ботами на ходу ----------

    def add_bot(self, name: str, token: str) -> dict:
        """Добавляет бота и сразу запускает его поллинг."""
        name = normalize_bot_name(name)

        if not name:
            raise TelegramError("нужно имя бота")
        if not token or not token.strip():
            raise TelegramError("нужен токен бота")

        token = token.strip()

        with self._lock:
            if name in self.bots:
                raise TelegramError(f"бот {name!r} уже есть")

            for other_name, other in self.bots.items():
                if other.token == token:
                    raise TelegramError(f"токен уже используется ботом {other_name!r}")

        bot = TelegramBot(name, token)
        me = bot.get_me()  # ошибка токена — до регистрации бота

        with self._lock:
            self.bots[name] = bot
            self._cursor[name] = None

        self._save_offsets()

        if not self._stop.is_set():
            self._start_poll_thread(name, bot)

        # Сохраняем, чтобы бот пережил перезапуск модуля.
        extra = load_extra_bots()
        extra[name] = token
        save_extra_bots(extra)

        return {"name": name, "username": bot.username, "bot_id": bot.bot_id}

    def remove_bot(self, name: str) -> bool:
        """Убирает бота из работы: его поток завершится по флагу."""
        name = normalize_bot_name(name) or ""

        if name == "main":
            raise TelegramError("главного бота убрать нельзя")

        with self._lock:
            bot = self.bots.pop(name, None)
            self._cursor.pop(name, None)
            bot_stop = self._bot_stop.pop(name, None)

        if bot_stop is not None:
            bot_stop.set()

        if bot is not None:
            self._save_offsets()
            extra = load_extra_bots()
            if extra.pop(name, None) is not None:
                save_extra_bots(extra)

        return bot is not None

    def _bump(self, field: str, error: str | None = None) -> None:
        with self._lock:
            self.stats[field] = self.stats.get(field, 0) + 1
            if error is not None:
                self.stats["last_error"] = error

    # ---------- поллинг ----------

    def start(self) -> None:
        self._stop.clear()
        for name, bot in self.bots.items():
            self._start_poll_thread(name, bot)

    def _start_poll_thread(self, name: str, bot: TelegramBot) -> None:
        bot_stop = threading.Event()
        self._bot_stop[name] = bot_stop
        thread = threading.Thread(
            target=self._poll_loop,
            args=(name, bot, bot_stop),
            daemon=True,
            name=f"tg-poll-{name}",
        )
        thread.start()
        self._threads.append(thread)

    def stop(self) -> None:
        self._stop.set()

    def _poll_loop(self, name: str, bot: TelegramBot,
                   bot_stop: threading.Event | None = None) -> None:
        bot_stop = bot_stop or threading.Event()

        # Вебхук и getUpdates несовместимы: со снятым вебхуком поллинг
        # стартует, без снятия Telegram отвечает 409 Conflict.
        try:
            bot.delete_webhook()
        except TelegramError as e:
            log(f"deleteWebhook не удался для {name}: {e}")

        while not self._stop.is_set() and not bot_stop.is_set():
            with self._lock:
                offset = self._cursor.get(name)
            try:
                updates = bot.get_updates(offset)
            except TelegramError as e:
                self._bump("poll_errors", f"{name}: {e}")
                log(f"ошибка getUpdates ({name}): {e}")
                self._stop.wait(5)
                continue
            except Exception as e:  # noqa: BLE001
                # Любая неожиданная ошибка (сеть, формат ответа) не должна
                # убивать поток навсегда: пауза и повтор.
                self._bump("poll_errors", f"{name}: {type(e).__name__}: {e}")
                log(f"неожиданная ошибка поллинга ({name}): {type(e).__name__}: {e}")
                self._stop.wait(5)
                continue

            advanced = False
            for update in updates:
                if bot_stop.is_set():
                    break

                update_id = update.get("update_id")
                if update_id is not None:
                    with self._lock:
                        self._cursor[name] = update_id + 1
                    advanced = True

                self._bump("updates")

                payload = normalize_update(name, update)
                if payload is None:
                    continue

                try:
                    self.publish(payload)
                    self._bump("published")
                except Exception as e:
                    self._bump("poll_errors", f"publish: {e}")
                    log(f"не удалось опубликовать апдейт: {e}")

            if advanced:
                # Сохраняем курсор после обработки пачки, а не после каждого
                # апдейта: запись файла на каждое сообщение лишняя.
                self._save_offsets()

            if not updates and not bot_stop.is_set():
                # Лонг-поллинг вернулся пустым — короткая пауза, чтобы не греть CPU.
                bot_stop.wait(0.2)

    def _save_offsets(self) -> None:
        with self._lock:
            offsets = {
                name: cursor for name, cursor in self._cursor.items()
                if cursor is not None
            }
        self.state.set("tg_offsets", offsets)


# ============================================================
# БОТЫ ИЗ ОКРУЖЕНИЯ
# ============================================================

# Файл с ботами, добавленными через HTTP API (/bots). Он переживает
# перезапуск модуля, но лежит в его data/ — не в окружении панели.
BOTS_FILE = DATA_DIR / "bots.json"


def save_extra_bots(bots: dict[str, str]) -> None:
    """Сохраняет ботов, добавленных на ходу: {имя: токен}."""
    DATA_DIR.mkdir(parents=True, exist_ok=True)
    BOTS_FILE.write_text(
        json.dumps(bots, ensure_ascii=False, indent=2),
        encoding="utf-8",
    )


def load_extra_bots() -> dict[str, str]:
    """Читает ботов, добавленных на ходу. Нет файла — пусто."""
    try:
        raw = BOTS_FILE.read_text(encoding="utf-8")
        data = json.loads(raw)
    except (OSError, ValueError):
        return {}

    if not isinstance(data, dict):
        return {}

    return {
        str(name): str(token)
        for name, token in data.items()
        if str(name).strip() and str(token).strip()
    }

# Имена ботов берутся из переменных окружения с префиксом TG_BOT_<ИМЯ>
# (его объявляет module.yaml как tg_bot_*). Имя — суффикс в нижнем
# регистре, дефис и пробел заменяются на «_»:
#    TG_BOT_MAIN        → main
#    TG_BOT_REPEATER_1  → repeater_1 (подчёркивания сохраняются)
#    TG_BOT_SALES       → sales
# Для совместимости со старыми настройками принимается и TELEGRAM_TOKEN_.
TOKEN_PREFIX = "TG_BOT_"
LEGACY_TOKEN_PREFIX = "TELEGRAM_TOKEN_"


def normalize_bot_name(name: str | None) -> str | None:
    """Нормализует имя бота: нижний регистр, дефис и пробел → «_».

    Одно правило для имён из окружения, /bots, sender и topic
    telegram.update.<имя>. Пустое имя → None.
    """
    if name is None:
        return None
    clean = str(name).strip().lower().replace("-", "_").replace(" ", "_")
    return clean or None


def bot_name_from_env(env_name: str) -> str | None:
    """TG_BOT_SALES → 'sales'. Не наш префикс — None."""
    upper = env_name.upper()
    if upper.startswith(TOKEN_PREFIX):
        prefix = TOKEN_PREFIX
    elif upper.startswith(LEGACY_TOKEN_PREFIX):
        prefix = LEGACY_TOKEN_PREFIX
    else:
        return None

    return normalize_bot_name(env_name[len(prefix):])


def discover_tokens(environ: dict[str, str] | None = None) -> dict[str, str]:
    """
    Собирает токены из окружения: {имя бота: токен}.

    Имена нормализуются в нижний регистр, дефис и пробел заменяются на «_».
    main обязателен, остальные необязательны. TG_BOT_* важнее старых
    TELEGRAM_TOKEN_*: если заданы оба, побеждает новый префикс.
    """
    environ = os.environ if environ is None else environ

    primary: dict[str, str] = {}
    legacy: dict[str, str] = {}
    for key, value in environ.items():
        upper = key.upper()
        if upper.startswith(TOKEN_PREFIX):
            target = primary
            name = key[len(TOKEN_PREFIX):]
        elif upper.startswith(LEGACY_TOKEN_PREFIX):
            target = legacy
            name = key[len(LEGACY_TOKEN_PREFIX):]
        else:
            continue

        name = normalize_bot_name(name)
        token = (value or "").strip()
        if name and token:
            target[name] = token

    found = dict(legacy)
    found.update(primary)

    if "main" not in found:
        raise RuntimeError(
            f"не задан ни один токен главного бота: TG_BOT_MAIN "
            f"(или TELEGRAM_TOKEN_MAIN)"
        )

    return found


def load_bots(environ: dict[str, str] | None = None) -> dict[str, TelegramBot]:
    """Читает ботов из окружения и data/bots.json. Отсутствие main — фатально."""
    tokens = discover_tokens(environ)

    # Боты, добавленные на ходу: не перебивают токены из окружения.
    for name, token in load_extra_bots().items():
        tokens.setdefault(name, token)

    bots: dict[str, TelegramBot] = {}
    for name, token in tokens.items():
        bot = TelegramBot(name, token)

        # Один и тот же токен у двух ботов — ошибка конфигурации: Telegram
        # отдаёт апдейты только одному опроснику, второй начнёт получать
        # Conflict и оба будут дублировать сообщения.
        for other_name, other in bots.items():
            if other.token == token:
                raise RuntimeError(
                    f"токен бота {name!r} совпадает с {other_name!r}: "
                    f"два бота не могут иметь один токен"
                )

        bots[name] = bot

    return bots
