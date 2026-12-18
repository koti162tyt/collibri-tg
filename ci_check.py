"""Офлайн-проверки Telegram-транспорта для CI.

Ничего не качает и не ходит в сеть: Telegram подменяется заглушкой.
Проверяется разбор TG_BOT_*, сохранение курсоров, deleteWebhook,
HTTP-маршруты web.py и клиентский хелпер transport_client.py.
"""

from __future__ import annotations

import json
import os
import sys
import tempfile
import time
import types
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

failures: list[str] = []


def check(name: str, ok: bool, detail: str = "") -> None:
    print(f"[{'ok  ' if ok else 'FAIL'}] {name}" + (f" — {detail}" if detail and not ok else ""))
    if not ok:
        failures.append(name)


from worker import (  # noqa: E402
    StateStore,
    TelegramBot,
    TelegramTransport,
    discover_tokens,
    load_bots,
)


def test_env() -> None:
    env = {
        "TG_BOT_MAIN": "1:a",
        "TG_BOT_SALES_TEAM": "2:b",
        "tg_bot_lower": "3:c",
        "TELEGRAM_TOKEN_OLD": "4:d",
    }
    toks = discover_tokens(env)
    check("TG_BOT_* разбирается в имена", toks == {
        "main": "1:a", "sales_team": "2:b", "lower": "3:c", "old": "4:d",
    }, str(toks))

    toks2 = discover_tokens({"TELEGRAM_TOKEN_MAIN": "old", "TELEGRAM_TOKEN_REPEATER_1": "r1"})
    check("старый TELEGRAM_TOKEN_* принимается", toks2 == {"main": "old", "repeater_1": "r1"}, str(toks2))

    toks3 = discover_tokens({"TG_BOT_MAIN": "new", "TELEGRAM_TOKEN_MAIN": "old"})
    check("TG_BOT_ важнее старого", toks3 == {"main": "new"}, str(toks3))

    try:
        discover_tokens({"TG_BOT_SALES": "x"})
        check("без main — ошибка", False)
    except RuntimeError as e:
        check("без main — ошибка", "TG_BOT_MAIN" in str(e), str(e))


def test_state() -> None:
    tmp = Path(tempfile.mkdtemp(prefix="tg-ci-"))
    st = StateStore(tmp / "state.json")
    st.set("link_cursor", 42)
    check("StateStore переживает перезапуск", StateStore(tmp / "state.json").get("link_cursor") == 42)


class FakeBot(TelegramBot):
    def __init__(self, name: str, token: str) -> None:
        super().__init__(name, token)
        self.deleted = False
        self.offsets: list[int | None] = []

    def get_me(self) -> dict:
        self.username = f"{self.name}_bot"
        self.bot_id = 1
        return {"id": 1, "username": self.username}

    def delete_webhook(self) -> bool:
        self.deleted = True
        return True

    def get_updates(self, offset: int | None = None) -> list[dict]:
        self.offsets.append(offset)
        if offset is None:
            return [{
                "update_id": 100,
                "message": {
                    "message_id": 1,
                    "chat": {"id": 5, "type": "private"},
                    "from": {"id": 7, "username": "u"},
                    "text": "hi",
                    "date": 1,
                },
            }]
        time.sleep(0.05)
        return []

    def get_chat(self, chat_id: int) -> dict:
        return {"id": chat_id}


def test_transport() -> None:
    tmp = Path(tempfile.mkdtemp(prefix="tg-ci-"))
    state_path = tmp / "state.json"
    published: list[dict] = []
    bot = FakeBot("main", "1:a")
    tr = TelegramTransport({"main": bot}, published.append, state=StateStore(state_path))
    tr.start()
    for _ in range(100):
        if published:
            break
        time.sleep(0.02)
    check("апдейт опубликован", bool(published) and published[0]["text"] == "hi", str(published))
    check("deleteWebhook вызван перед поллингом", bot.deleted)
    for _ in range(100):
        if StateStore(state_path).get("tg_offsets"):
            break
        time.sleep(0.02)
    offsets = StateStore(state_path).get("tg_offsets")
    check("курсор getUpdates сохранён", offsets == {"main": 101}, str(offsets))
    tr.stop()

    bot2 = FakeBot("main", "1:a")
    tr2 = TelegramTransport({"main": bot2}, lambda p: None, state=StateStore(state_path))
    check("курсор восстановлен после рестарта", tr2._cursor["main"] == 101, str(tr2._cursor))


def test_client() -> None:
    import transport_client as tc

    class Resp:
        def __init__(self, status: int, payload: dict) -> None:
            self.status = status
            self._payload = payload

        def ok(self) -> bool:
            return 200 <= self.status < 300

        def json(self) -> dict:
            return self._payload

        def text(self) -> str:
            return str(self._payload)

    class FakeLink:
        def call(self, key, path, method="GET", body=None):
            if path == "/send":
                return Resp(200, {"ok": True, "message_id": 7})
            if path == "/bots":
                return Resp(200, {"bots": ["main"]})
            if path == "/chat/5":
                return Resp(200, {"chat": {"id": 5}})
            if path == "/send_media":
                return Resp(200, {"ok": True, "message_id": 8})
            if path == "/file":
                return Resp(200, {"ok": True, "local_path": "x"})
            return Resp(404, {"error": "нет"})

        def events(self, since=0, topics=None, limit=100):
            return {"events": [], "cursor": since, "topics": topics}

    tg = tc.TelegramClient(FakeLink())
    check("клиент: send", tg.send(5, "hi", sender="ai")["message_id"] == 7)
    check("клиент: bots", tg.bots() == ["main"])
    check("клиент: get_chat", tg.get_chat(5) == {"id": 5})
    check("клиент: send_media", tg.send_media(5, "fid", kind="photo")["ok"] is True)
    check("клиент: download_file", tg.download_file("fid")["local_path"] == "x")
    check("клиент: watch_updates", tg.watch_updates(0)["topics"] == ["telegram.update"])

    class ErrLink(FakeLink):
        def call(self, *a, **k):
            return Resp(400, {"error": "bad"})

    try:
        tc.TelegramClient(ErrLink()).send(5, "x")
        check("клиент: ошибка поднимается", False)
    except tc.TransportError as e:
        check("клиент: ошибка поднимается", "bad" in str(e), str(e))


def test_web() -> None:
    from web import WebServer, web_config

    class FakeTransport:
        bots = {"main": object()}

        def snapshot(self):
            return {"updates": 1, "bots": {}}

        def get_chat(self, chat_id):
            return {"id": chat_id}

        def send_message(self, sender, chat_id, text, **kw):
            return {"message_id": 5}

        def download_file(self, file_id, sender=None):
            return {"local_path": "x", "file_path": "p", "file_size": 1}

        def add_bot(self, name, token):
            return {"name": name}

        def remove_bot(self, name):
            return True

    class FakeBus:
        transport = FakeTransport()

    os.environ["PANEL_MODULE_PORT"] = "18093"
    os.environ["PANEL_MODULE_HOST"] = "127.0.0.1"
    srv = WebServer(web_config(), FakeBus())
    if not srv.start():
        check("web: сервер поднялся", False)
        return
    time.sleep(0.15)

    def get(path):
        with urllib.request.urlopen("http://127.0.0.1:18093" + path, timeout=3) as r:
            return json.loads(r.read().decode())

    def post(path, body):
        req = urllib.request.Request(
            "http://127.0.0.1:18093" + path,
            data=json.dumps(body).encode(),
            headers={"Content-Type": "application/json"},
            method="POST",
        )
        with urllib.request.urlopen(req, timeout=3) as r:
            return json.loads(r.read().decode())

    try:
        check("web: /health", get("/health") == {"status": "ok"})
        check("web: /bots", get("/bots")["bots"] == ["main"])
        check("web: /chat", get("/chat/123")["chat"]["id"] == 123)
        check("web: /send", post("/send", {"chat_id": 5, "text": "hi"})["message_id"] == 5)
        check("web: /file", post("/file", {"file_id": "f"})["ok"] is True)
    finally:
        srv.stop()


def test_once() -> None:
    """bot.py --once со заглушкой Telegram: штатный выход с кодом 0."""
    import bot as bmod

    tmp = Path(tempfile.mkdtemp(prefix="tg-ci-"))
    import worker as wmod

    old_load = wmod.load_bots
    old_data = wmod.DATA_DIR
    old_state = wmod.STATE_FILE
    old_bots_file = wmod.BOTS_FILE
    try:
        wmod.load_bots = lambda environ=None: {"main": FakeBot("main", "1:a")}
        wmod.DATA_DIR = tmp
        wmod.STATE_FILE = tmp / "state.json"
        wmod.BOTS_FILE = tmp / "bots.json"
        bmod.load_bots = wmod.load_bots
        os.environ["PANEL_MODULE_PORT"] = "18094"
        argv = sys.argv
        sys.argv = ["bot.py", "--once"]
        try:
            code = bmod.main()
        finally:
            sys.argv = argv
        check("bot.py --once возвращает 0", code == 0, str(code))
    finally:
        wmod.load_bots = old_load
        wmod.DATA_DIR = old_data
        wmod.STATE_FILE = old_state
        wmod.BOTS_FILE = old_bots_file


if __name__ == "__main__":
    test_env()
    test_state()
    test_transport()
    test_client()
    test_web()
    test_once()

    print()
    if failures:
        print(f"ПРОВАЛЕНО: {len(failures)} — {', '.join(failures)}")
        sys.exit(1)
    print("ВСЕ ПРОВЕРКИ ПРОЙДЕНЫ")
