"""
Точка входа модуля collibri-tg: транспорт Telegram для Collibri.

Каркас повторяет example-module: сигналы, коды выхода, логирование в stdout
с flush, штатный выход по --once. Вся логика — в worker.py, HTTP-часть —
в web.py.

Запуск под панелью:
    python bot.py

Автономно (для отладки):
    TG_BOT_MAIN=... python bot.py
    TG_BOT_MAIN=... python bot.py --once
"""

from __future__ import annotations

import os
import signal
import sys
import threading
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

from worker import (  # noqa: E402
    StateStore,
    TelegramError,
    TelegramTransport,
    load_bots,
    normalize_bot_name,
)

EXIT_OK = 0
EXIT_FAILED = 1

# Интервал опроса шины на команды telegram.send.
EVENTS_INTERVAL = 1.5


def log(message: str) -> None:
    print(f"[collibri-tg] {message}", flush=True)


# ============================================================
# ШИНА COLLIBRI
# ============================================================

class Bus:
    """Обёртка над link.py: публикация, приём команд, курсор событий."""

    def __init__(self, transport: TelegramTransport, state: StateStore) -> None:
        self.transport = transport
        self.state = state
        self._link = None
        self._cursor = int(state.get("link_cursor") or 0)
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
        """Публикует апдейт. Без шины — только лог, чтобы не падать.

        Апдейт уходит в общий topic telegram.update (обратная совместимость)
        и в topic конкретного бота telegram.update.<bot>. Подписка на
        per-bot topic даёт только апдейты нужного бота; подписка на общий
        даёт все. Несколько читателей независимы: у каждого свой курсор.
        """
        if not self.available:
            return

        self._link.publish("telegram.update", payload)

        bot_name = normalize_bot_name(payload.get("bot"))
        if bot_name:
            self._link.publish(f"telegram.update.{bot_name}", payload)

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

        if result.get("dropped"):
            log(
                "часть событий шины потеряна: модуль опрашивал реже, чем "
                "переполнялся буфер"
            )

        events = result.get("events") or []
        cursor = int(result.get("cursor", self._cursor))

        for event in events:
            payload = event.get("payload") or {}
            try:
                self._execute_send(payload)
            except Exception as e:  # noqa: BLE001
                log(f"telegram.send не выполнен: {e}")

        # Курсор сохраняем после обработки пачки: при падении между
        # командами события не потеряются, а в худшем случае повторятся.
        if cursor != self._cursor:
            with self._lock:
                self._cursor = cursor
                self.state.set("link_cursor", cursor)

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
# ЗАПУСК
# ============================================================

def main() -> int:
    once = "--once" in sys.argv[1:]

    stop = threading.Event()

    def handle_signal(signum, frame):
        log(f"сигнал {signum} — останавливаюсь")
        stop.set()

    for sig in (signal.SIGINT, signal.SIGTERM):
        try:
            signal.signal(sig, handle_signal)
        except (ValueError, OSError):
            pass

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
        except Exception as e:  # noqa: BLE001
            log(f"getMe не удалось для {name}: {type(e).__name__}: {e}")
            return EXIT_FAILED

    state = StateStore()

    bus = None

    def publish_update(payload: dict) -> None:
        if bus is not None:
            bus.publish_update(payload)

    transport = TelegramTransport(bots, publish=publish_update, state=state)
    bus = Bus(transport, state)

    log("старт модуля")
    log(f"ботов загружено: {len(bots)} ({', '.join(sorted(bots))})")

    # HTTP-часть: под панелью порт даёт она; автономно — 8090.
    web = None
    try:
        from web import WebServer, web_config

        web = WebServer(web_config(), bus)
        if not web.start():
            web = None
    except Exception as e:  # noqa: BLE001
        # Падение веб-части не должно убивать транспорт.
        log(f"HTTP не поднялся: {type(e).__name__}: {e}")
        web = None

    transport.start()
    log("поллинг запущен")

    ticks = 0
    try:
        while not stop.is_set():
            bus.poll_commands()
            ticks += 1

            if once:
                log("режим --once: одна итерация, штатный выход")
                break

            wait = EVENTS_INTERVAL
            while wait > 0 and not stop.is_set():
                step = min(0.5, wait)
                stop.wait(step)
                wait -= step
    except KeyboardInterrupt:
        log("прервано с клавиатуры")
    finally:
        transport.stop()
        if web is not None:
            web.stop()

    log(f"остановлен штатно после {ticks} итераций")
    return EXIT_OK


if __name__ == "__main__":
    sys.exit(main())
