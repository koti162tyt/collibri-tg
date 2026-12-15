"""
Точка входа модуля collibri-tg: транспорт Telegram для Collibri.

Что делает модуль:

  * держит трёх ботов (main, repeater1, repeater2), получает апдейты
    через getUpdates и публикует их в шину как события telegram.update;
  * принимает исходящие от соседей двумя способами:
      - HTTP-методы через панель: POST /send, POST /send_media;
      - события telegram.send, которые кто-то опубликовал в шину;
  * отдаёт файлы Telegram по file_id: POST /file (сохраняет файл в data/).

Чего НЕ делает: не хранит привязки чатов, не решает, что пересылать,
не ведёт карму. Это логика модулей ядра.

Запуск под панелью:
    python bot.py

Автономно (для отладки):
    TELEGRAM_TOKEN_MAIN=... python bot.py
"""

from __future__ import annotations

import json
import os
import signal
import sys
import threading
import time
from pathlib import Path

MODULE_ROOT = Path(__file__).resolve().parent
if str(MODULE_ROOT) not in sys.path:
    sys.path.insert(0, str(MODULE_ROOT))

# Кириллица в логи не должна зависеть от кодовой страницы консоли.
for _stream in (sys.stdout, sys.stderr):
    try:
        _stream.reconfigure(encoding="utf-8", errors="replace")
    except (AttributeError, ValueError):
        pass

from telegram_transport import (  # noqa: E402
    TelegramError,
    TelegramTransport,
    load_bots,
)

EXIT_OK = 0
EXIT_FAILED = 1

# Порт веб-части: панель выдаёт локальный; автономно — WEB_PORT или 8090.
DEFAULT_WEB_PORT = int(os.getenv("TG_WEB_PORT") or 8090)

# Как часто опрашивать шину на события telegram.send.
EVENTS_INTERVAL = 1.5


def log(message: str) -> None:
    print(f"[collibri-tg] {message}", flush=True)


# ============================================================
# ШИНА COLLIBRI
# ============================================================

class Bus:
    """Обёртка над link.py: публикация, приём команд, курсор событий."""

    def __init__(self, transport: TelegramTransport) -> None:
        self.transport = transport
        self._link = None
        self._cursor = 0
        self._lock = threading.Lock()
        self.available = False

        try:
            from link import Link
            self._link = Link()
            self.available = getattr(self._link, "available", False)
        except Exception as e:  # noqa: BLE001
            log(f"шина недоступна при импорте: {e}")

        if self.available:
            log(f"шина доступна, ключ модуля: {os.getenv('PANEL_MODULE_KEY') or '?'}")
        else:
            log("шина недоступна: модуль запущен автономно (нет PANEL_URL/токена)")

    def publish_update(self, payload: dict) -> None:
        """Публикует апдейт. Без шины — только лог, чтобы не падать."""
        if not self.available:
            return
        self._link.publish("telegram.update", payload)

    def publish(self, topic: str, payload: dict) -> None:
        if self.available:
            self._link.publish(topic, payload)

    def poll_commands(self) -> None:
        """Забирает telegram.send и выполняет их."""
        if not self.available:
            return

        try:
            result = self._link.events(since=self._cursor, topics=["telegram.send"])
        except Exception as e:  # noqa: BLE001
            log(f"ошибка чтения событий: {e}")
            return

        events = result.get("events") or []
        with self._lock:
            self._cursor = result.get("cursor", self._cursor)

        for event in events:
            payload = event.get("payload") or {}
            try:
                self._execute_send(payload)
            except Exception as e:  # noqa: BLE001
                log(f"telegram.send не выполнен: {e}")

    def _execute_send(self, payload: dict) -> None:
        chat_id = payload.get("chat_id")
        if chat_id is None:
            log("telegram.send без chat_id")
            return

        sender = payload.get("sender") or "main"
        text = payload.get("text")
        media = payload.get("media")

        if media:
            self.transport.send_media(
                sender,
                chat_id,
                media,
                caption=text,
                kind=payload.get("kind") or "document",
                thread_id=payload.get("thread_id"),
                reply_to=payload.get("reply_to"),
            )
        elif text is not None:
            self.transport.send_message(
                sender,
                chat_id,
                text,
                thread_id=payload.get("thread_id"),
                parse_mode=payload.get("parse_mode", "HTML"),
                reply_to=payload.get("reply_to"),
                disable_preview=payload.get("disable_preview", True),
            )
        else:
            log("telegram.send без text и media")


# ============================================================
# HTTP-ЧАСТЬ МОДУЛЯ
# ============================================================

def _web_config() -> dict | None:
    """Читает настройки веб-части. Под панелью порт даёт PANEL_MODULE_PORT."""
    raw_port = (os.getenv("PANEL_MODULE_PORT") or "").strip()
    if raw_port.isdigit():
        port = int(raw_port)
    else:
        port = DEFAULT_WEB_PORT

    return {
        "host": (os.getenv("PANEL_MODULE_HOST") or "127.0.0.1").strip(),
        "port": port,
        "key": (os.getenv("PANEL_MODULE_KEY") or "").strip(),
        "public_path": (os.getenv("PANEL_PUBLIC_PATH") or "").strip() or "/",
    }


class HttpApi:
    """
    Минимальный HTTP API на стандартной библиотеке.

    Маршруты:
      GET  /health                  — жив ли модуль
      GET  /stats                   — счётчики транспорта
      POST /send                    — отправить текст
      POST /send_media              — отправить медиа (file_id/URL/путь)
      POST /file                    — скачать файл Telegram по file_id
      GET  /chat/<chat_id>          — информация о чате (getChat)
    """

    def __init__(self, config: dict, bus: Bus) -> None:
        self.config = config
        self.bus = bus
        self.transport = bus.transport
        self._httpd = None
        self._thread: threading.Thread | None = None

    def start(self) -> bool:
        from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

        api = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *args):
                pass

            def _send_json(self, status: int, payload: dict) -> None:
                body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
                self.send_response(status)
                self.send_header("Content-Type", "application/json; charset=utf-8")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def _body(self) -> dict:
                length = int(self.headers.get("Content-Length") or 0)
                if not length:
                    return {}
                raw = self.rfile.read(length)
                try:
                    return json.loads(raw.decode("utf-8"))
                except Exception:
                    return {}

            def do_GET(self):
                path = self.path.split("?")[0]

                if path == "/health":
                    return self._send_json(200, {"status": "ok"})

                if path == "/stats":
                    snap = api.transport.snapshot()
                    snap["available_bots"] = sorted(api.transport.bots)
                    return self._send_json(200, snap)

                if path == "/bots":
                    return self._send_json(200, {"bots": sorted(api.transport.bots)})

                if path.startswith("/chat/"):
                    chat_id = path[len("/chat/"):]
                    try:
                        chat = api.transport._bot("main")._call("getChat", {"chat_id": int(chat_id)})
                        return self._send_json(200, {"chat": chat})
                    except (TelegramError, ValueError) as e:
                        return self._send_json(400, {"error": str(e)})

                return self._send_json(404, {"error": "нет такого пути"})

            def do_DELETE(self):
                path = self.path.split("?")[0]

                if path.startswith("/bots/"):
                    name = path[len("/bots/"):]
                    try:
                        if api.transport.remove_bot(name):
                            return self._send_json(200, {"ok": True, "removed": name})
                        return self._send_json(404, {"error": f"нет бота {name!r}"})
                    except TelegramError as e:
                        return self._send_json(400, {"error": str(e)})

                return self._send_json(404, {"error": "нет такого пути"})

            def do_POST(self):
                path = self.path.split("?")[0]
                body = self._body()

                if path == "/bots":
                    name = body.get("name")
                    token = body.get("token")
                    if not name or not token:
                        return self._send_json(400, {"error": "нужны name и token"})
                    try:
                        added = api.transport.add_bot(name, token)
                    except TelegramError as e:
                        return self._send_json(400, {"error": str(e)})
                    return self._send_json(200, {"ok": True, **added})

                if path == "/send":
                    chat_id = body.get("chat_id")
                    if chat_id is None or body.get("text") is None:
                        return self._send_json(400, {"error": "нужны chat_id и text"})
                    try:
                        result = api.transport.send_message(
                            body.get("sender"),
                            chat_id,
                            body["text"],
                            thread_id=body.get("thread_id"),
                            parse_mode=body.get("parse_mode", "HTML"),
                            reply_to=body.get("reply_to"),
                        )
                    except TelegramError as e:
                        return self._send_json(400, {"error": str(e)})
                    return self._send_json(200, {"ok": True, "message_id": result.get("message_id")})

                if path == "/send_media":
                    chat_id = body.get("chat_id")
                    media = body.get("media")
                    if chat_id is None or not media:
                        return self._send_json(400, {"error": "нужны chat_id и media"})
                    try:
                        result = api.transport.send_media(
                            body.get("sender"),
                            chat_id,
                            media,
                            caption=body.get("caption"),
                            kind=body.get("kind") or "document",
                            thread_id=body.get("thread_id"),
                            reply_to=body.get("reply_to"),
                        )
                    except TelegramError as e:
                        return self._send_json(400, {"error": str(e)})
                    return self._send_json(200, {"ok": True, "message_id": result.get("message_id")})

                if path == "/file":
                    file_id = body.get("file_id")
                    if not file_id:
                        return self._send_json(400, {"error": "нужен file_id"})
                    try:
                        bot = api.transport._bot(body.get("sender") or "main")
                        info = bot.get_file(file_id)
                        path_local = bot.download_file(info["file_path"], file_id)
                    except TelegramError as e:
                        return self._send_json(400, {"error": str(e)})
                    return self._send_json(200, {
                        "ok": True,
                        "file_path": info.get("file_path"),
                        "local_path": str(path_local),
                        "file_size": info.get("file_size"),
                    })

                return self._send_json(404, {"error": "нет такого пути"})

        try:
            self._httpd = ThreadingHTTPServer((self.config["host"], self.config["port"]), Handler)
        except OSError as e:
            log(f"не удалось занять порт {self.config['port']}: {e}")
            return False

        self._httpd.daemon_threads = True
        self._thread = threading.Thread(
            target=self._httpd.serve_forever,
            daemon=True,
            name="collibri-tg-web",
        )
        self._thread.start()
        log(f"HTTP слушает {self.config['host']}:{self.config['port']}")

        return True

    def stop(self) -> None:
        if self._httpd is None:
            return
        try:
            self._httpd.shutdown()
        except Exception:
            pass
        try:
            self._httpd.server_close()
        except Exception:
            pass
        self._httpd = None


# ============================================================
# ЗАПУСК
# ============================================================

def main() -> int:
    try:
        bots = load_bots()
    except RuntimeError as e:
        log(f"не запускаюсь: {e}")
        return EXIT_FAILED

    # getMe для каждого: узнаём username и id (нужны соседям и для логов).
    for name, bot in bots.items():
        try:
            me = bot.get_me()
            log(f"бот {name}: @{me.get('username')} (id {me.get('id')})")
        except TelegramError as e:
            log(f"getMe не удалось для {name}: {e}")
            return EXIT_FAILED

    bus = None

    def publish_update(payload: dict) -> None:
        if bus is not None:
            bus.publish_update(payload)

    transport = TelegramTransport(bots, publish=publish_update)
    bus = Bus(transport)

    stop = threading.Event()

    def handle_signal(signum, frame):
        log(f"сигнал {signum} — останавливаюсь")
        stop.set()

    for sig in (signal.SIGINT, signal.SIGTERM):
        try:
            signal.signal(sig, handle_signal)
        except (ValueError, OSError):
            pass

    # HTTP-часть: под панелью порт даёт она; автономно — 8090.
    web_cfg = _web_config()
    web = HttpApi(web_cfg, bus)
    web.start()

    transport.start()
    log("поллинг запущен")

    try:
        while not stop.is_set():
            bus.poll_commands()
            stop.wait(EVENTS_INTERVAL)

    except KeyboardInterrupt:
        log("прервано с клавиатуры")

    finally:
        transport.stop()
        web.stop()

    log("остановлен штатно")
    return EXIT_OK


if __name__ == "__main__":
    sys.exit(main())
