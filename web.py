"""
Веб-интерфейс модуля collibri-tg.

Работает по правилам раннера: модуль не открывает порт наружу. Панель
выдаёт локальный порт (PANEL_MODULE_PORT) и проксирует к нему запросы по
адресу /m/<ключ>/... (модуль при этом отвечает на корневые пути /send и т.д.).

Сервер живёт в отдельном потоке и не блокирует поллинг Telegram.
"""

from __future__ import annotations

import json
import os
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlparse

# Порт для автономного запуска, когда панели нет.
DEFAULT_WEB_PORT = int(os.getenv("TG_WEB_PORT") or 8090)


def _int_or_none(value):
    """Первый элемент query-списка как int или None."""
    if not value:
        return None
    try:
        return int(value[0])
    except (TypeError, ValueError):
        return None


def log(message: str) -> None:
    print(f"[collibri-tg] {message}", flush=True)


def web_config() -> dict:
    """Настройки веб-сервера из окружения.

    Под панелью порт даёт PANEL_MODULE_PORT; автономно — TG_WEB_PORT
    или 8090, чтобы HTTP-методы можно было проверить без панели.
    """
    raw_port = (os.getenv("PANEL_MODULE_PORT") or "").strip()
    port = int(raw_port) if raw_port.isdigit() else DEFAULT_WEB_PORT

    return {
        "host": (os.getenv("PANEL_MODULE_HOST") or "127.0.0.1").strip(),
        "port": port,
        "key": (os.getenv("PANEL_MODULE_KEY") or "").strip(),
        "public_path": (os.getenv("PANEL_PUBLIC_PATH") or "").strip() or "/",
    }


class WebServer:
    """
    HTTP API транспорта Telegram на стандартной библиотеке.

    Маршруты:
      GET  /health                  — жив ли модуль
      GET  /stats                   — счётчики транспорта
      GET  /bots                    — список ботов
      POST /bots                    — добавить бота {name, token}
      DELETE /bots/<name>           — убрать бота
      GET  /chat/<chat_id>          — информация о чате (getChat)
      POST /send                    — отправить текст
      POST /send_media              — отправить медиа (file_id/URL/путь)
      POST /file                    — скачать файл Telegram по file_id
    """

    def __init__(self, config: dict, bus) -> None:
        self.config = config
        self.bus = bus
        self.transport = bus.transport
        self._httpd: ThreadingHTTPServer | None = None
        self._thread: threading.Thread | None = None

    def start(self) -> bool:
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
                path = urlparse(self.path).path

                if path == "/health":
                    return self._send_json(200, {"status": "ok"})

                if path == "/stats":
                    snap = api.transport.snapshot()
                    snap["available_bots"] = sorted(api.transport.bots)
                    return self._send_json(200, snap)

                if path == "/bots":
                    return self._send_json(200, {"bots": sorted(api.transport.bots)})

                if path.startswith("/chat/"):
                    parts = [p for p in path.split("/") if p]
                    query = parse_qs(urlparse(self.path).query)
                    sender = (query.get("sender") or ["main"])[-1]

                    # GET /chat/<chat_id>/member/<user_id>?sender=main
                    if len(parts) == 4 and parts[0] == "chat" and parts[2] == "member":
                        try:
                            member = api.transport.get_chat_member(
                                sender, int(parts[1]), int(parts[3]),
                            )
                        except Exception as e:  # noqa: BLE001
                            return self._send_json(400, {"error": str(e)})
                        return self._send_json(200, {"ok": True, "member": member})

                    chat_id = parts[1] if len(parts) == 2 else None
                    if chat_id is None:
                        return self._send_json(404, {"error": "нет такого пути"})
                    try:
                        chat = api.transport.get_chat(int(chat_id), sender=sender)
                    except Exception as e:  # noqa: BLE001
                        return self._send_json(400, {"error": str(e)})
                    return self._send_json(200, {"chat": chat})

                # GET /user/<user_id>/photos?sender=main
                if path.startswith("/user/"):
                    parts = [p for p in path.split("/") if p]
                    query = parse_qs(urlparse(self.path).query)
                    sender = (query.get("sender") or ["main"])[-1]
                    if len(parts) == 3 and parts[0] == "user" and parts[2] == "photos":
                        try:
                            photos = api.transport.get_user_profile_photos(
                                sender, int(parts[1]),
                                offset=_int_or_none(query.get("offset")),
                                limit=_int_or_none(query.get("limit")),
                            )
                        except Exception as e:  # noqa: BLE001
                            return self._send_json(400, {"error": str(e)})
                        return self._send_json(200, {"ok": True, "photos": photos.get("photos") or [],
                                                     "total_count": photos.get("total_count")})
                    return self._send_json(404, {"error": "нет такого пути"})

                return self._send_json(404, {"error": "нет такого пути"})

            def do_DELETE(self):
                path = urlparse(self.path).path

                if path.startswith("/bots/"):
                    name = path[len("/bots/"):]
                    try:
                        if api.transport.remove_bot(name):
                            return self._send_json(200, {"ok": True, "removed": name})
                        return self._send_json(404, {"error": f"нет бота {name!r}"})
                    except Exception as e:  # noqa: BLE001
                        return self._send_json(400, {"error": str(e)})

                return self._send_json(404, {"error": "нет такого пути"})

            def do_POST(self):
                path = urlparse(self.path).path
                body = self._body()

                if path == "/bots":
                    name = body.get("name")
                    token = body.get("token")
                    if not name or not token:
                        return self._send_json(400, {"error": "нужны name и token"})
                    try:
                        added = api.transport.add_bot(name, token)
                    except Exception as e:  # noqa: BLE001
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
                            quote=body.get("quote"),
                            quote_entities=body.get("quote_entities"),
                            disable_preview=body.get("disable_preview", True),
                        )
                    except Exception as e:  # noqa: BLE001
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
                            quote=body.get("quote"),
                            quote_entities=body.get("quote_entities"),
                            parse_mode=body.get("parse_mode", "HTML"),
                        )
                    except Exception as e:  # noqa: BLE001
                        return self._send_json(400, {"error": str(e)})
                    return self._send_json(200, {"ok": True, "message_id": result.get("message_id")})

                if path == "/edit":
                    chat_id = body.get("chat_id")
                    message_id = body.get("message_id")
                    if chat_id is None or message_id is None:
                        return self._send_json(400, {"error": "нужны chat_id и message_id"})
                    if body.get("text") is None and body.get("caption") is None:
                        return self._send_json(400, {"error": "нужен text или caption"})
                    try:
                        result = api.transport.edit_message(
                            body.get("sender"),
                            chat_id,
                            message_id,
                            text=body.get("text"),
                            caption=body.get("caption"),
                            parse_mode=body.get("parse_mode", "HTML"),
                            disable_preview=body.get("disable_preview", True),
                        )
                    except Exception as e:  # noqa: BLE001
                        return self._send_json(400, {"error": str(e)})
                    message = isinstance(result, dict) and result or {}
                    return self._send_json(200, {
                        "ok": True,
                        "message_id": message.get("message_id", message_id),
                    })

                if path == "/send_media_group":
                    chat_id = body.get("chat_id")
                    items = body.get("items")
                    if chat_id is None or not isinstance(items, list) or not items:
                        return self._send_json(400, {"error": "нужны chat_id и непустой items"})
                    try:
                        results = api.transport.send_media_group(
                            body.get("sender"),
                            chat_id,
                            items,
                            thread_id=body.get("thread_id"),
                            reply_to=body.get("reply_to"),
                            quote=body.get("quote"),
                            quote_entities=body.get("quote_entities"),
                        )
                    except Exception as e:  # noqa: BLE001
                        return self._send_json(400, {"error": str(e)})
                    message_ids = [item.get("message_id") for item in results if isinstance(item, dict)]
                    return self._send_json(200, {"ok": True, "message_ids": message_ids})

                if path == "/forum_topic":
                    chat_id = body.get("chat_id")
                    name = (body.get("name") or "").strip()
                    if chat_id is None or not name:
                        return self._send_json(400, {"error": "нужны chat_id и name"})
                    try:
                        result = api.transport.create_forum_topic(
                            body.get("sender"), chat_id, name,
                        )
                    except Exception as e:  # noqa: BLE001
                        return self._send_json(400, {"error": str(e)})
                    topic = isinstance(result, dict) and result or {}
                    return self._send_json(200, {
                        "ok": True,
                        "message_thread_id": topic.get("message_thread_id"),
                    })

                if path == "/file":
                    file_id = body.get("file_id")
                    if not file_id:
                        return self._send_json(400, {"error": "нужен file_id"})
                    try:
                        info = api.transport.download_file(
                            file_id, sender=body.get("sender") or "main",
                        )
                    except Exception as e:  # noqa: BLE001
                        return self._send_json(400, {"error": str(e)})
                    return self._send_json(200, {"ok": True, **info})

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
