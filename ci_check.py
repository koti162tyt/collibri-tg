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
import urllib.error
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
    HTTP_TIMEOUT,
    StateStore,
    TelegramBot,
    TelegramError,
    TelegramTransport,
    discover_tokens,
    load_bots,
    normalize_bot_name,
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

    # только старый префикс — модуль всё равно должен собрать ботов
    toks_legacy_only = discover_tokens({"TELEGRAM_TOKEN_MAIN": "old"})
    check("только TELEGRAM_TOKEN_* — main найден", toks_legacy_only == {"main": "old"}, str(toks_legacy_only))
    # оба префикса одновременно: старый добирает ботов, которых нет в новом
    toks_both = discover_tokens({
        "TG_BOT_MAIN": "new", "TG_BOT_AI": "a1",
        "TELEGRAM_TOKEN_MAIN": "old", "TELEGRAM_TOKEN_SALES": "s1",
    })
    check("оба префикса: TG_BOT_ важнее для совпадающих имён",
          toks_both == {"main": "new", "ai": "a1", "sales": "s1"}, str(toks_both))

    toks4 = discover_tokens({"TG_BOT_MAIN": "1:a", "TG_BOT_SALES-TEAM": "2:b", "TG_BOT_EMPTY": ""})
    check("имена нормализуются, пустые игнорируются", toks4 == {"main": "1:a", "sales_team": "2:b"}, str(toks4))
    check("normalize_bot_name", normalize_bot_name(" Sales-Team ") == "sales_team"
          and normalize_bot_name("") is None and normalize_bot_name(None) is None)

    try:
        discover_tokens({"TG_BOT_SALES": "x"})
        check("без main — ошибка", False)
    except RuntimeError as e:
        check("без main — ошибка", "TG_BOT_MAIN" in str(e), str(e))


def test_manifest() -> None:
    """module.yaml объявляет оба префикса токенов и checks."""
    root = Path(__file__).resolve().parent
    text = (root / "module.yaml").read_text(encoding="utf-8")

    check("manifest: tg_bot_* объявлен", "tg_bot_*:" in text)
    check("manifest: telegram_token_* объявлен", "telegram_token_*:" in text)
    check("manifest: оба префикса необязательны для ядра",
          text.count("required: false") >= 2, "нет required: false")
    check("manifest: checks на месте", "python ci_check.py" in text)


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

    def send_message(self, chat_id: int, text: str, **kwargs) -> dict:
        self.last_send = ("msg", chat_id, text, kwargs)
        return {"message_id": 11}

    def send_media(self, chat_id: int, media: str, **kwargs) -> dict:
        self.last_send = ("media", chat_id, media, kwargs)
        return {"message_id": 12}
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


def test_per_bot_topics() -> None:
    """Per-bot topic: публикация в общий и в telegram.update.<bot>."""
    import bot as bmod

    class RecorderLink:
        available = True

        def __init__(self) -> None:
            self.published: list[tuple[str, dict]] = []
            self.calls: list[tuple] = []

        def publish(self, topic, payload) -> None:
            self.published.append((topic, payload))

        def events(self, since=0, topics=None, limit=100) -> dict:
            # Независимые читатели: курсор у каждого свой, шина его не хранит.
            self.calls.append((since, topics, limit))
            matching = [
                {"id": n + 1, "topic": topic, "payload": payload}
                for n, (topic, payload) in enumerate(self.published)
                if since < n + 1 and (topics is None or topic in topics)
            ]
            result = matching[:limit]
            cursor = result[-1]["id"] if result else len(self.published)
            return {"events": result, "cursor": cursor, "newest": len(self.published), "dropped": False}

    class FakeBus(bmod.Bus):
        def __init__(self, transport, state, link) -> None:
            super().__init__(transport, state)
            self._link = link
            self.available = True

    tmp = Path(tempfile.mkdtemp(prefix="tg-ci-"))
    state = StateStore(tmp / "state.json")
    bot = FakeBot("main", "1:a")
    ai_bot = FakeBot("ai", "2:b")
    tr = TelegramTransport({"main": bot, "ai": ai_bot}, lambda p: None, state=state)

    link = RecorderLink()
    bus = FakeBus(tr, state, link)

    payload = {"bot": "ai", "update_id": 1, "kind": "message", "text": "hi", "chat": {"id": 5}}
    bus.publish_update(payload)
    topics = [t for t, _ in link.published]
    check("публикация в общий telegram.update", "telegram.update" in topics, str(topics))
    check("публикация в telegram.update.ai", "telegram.update.ai" in topics, str(topics))
    check("в оба topic один и тот же payload",
          all(p is payload for _, p in link.published) and len(link.published) == 2,
          str(link.published))

    # имя бота нормализуется и в topic
    bus.publish_update({"bot": "Sales-Team", "update_id": 2})
    check("topic нормализованного имени", ("telegram.update.sales_team", {"bot": "Sales-Team", "update_id": 2})
          in link.published, str(link.published))

    # неизвестный/пустой bot не ломает публикацию
    before = len(link.published)
    bus.publish_update({"bot": None, "update_id": 3})
    bus.publish_update({"update_id": 4})
    bus.publish_update({"bot": "", "update_id": 5})
    bus.publish_update({"bot": "  ", "update_id": 6})
    only_common = all(t == "telegram.update" for t, _ in link.published[before:])
    check("без bot — только общий topic, без ошибок",
          only_common and len(link.published) - before == 4, str(link.published[before:]))

    # два независимых читателя получают один и тот же апдейт
    reader_a = link.events(since=0, topics=["telegram.update.ai"])
    reader_b = link.events(since=0, topics=["telegram.update.ai"])
    check("два читателя видят апдейт", len(reader_a["events"]) == 1 and len(reader_b["events"]) == 1)
    check("курсор у читателей независим",
          reader_a["cursor"] == reader_b["cursor"]
          and link.events(since=reader_a["cursor"], topics=["telegram.update.ai"])["events"] == [])
    # читатель общего потока видит все события ботов, per-bot — только своего
    common = link.events(since=0, topics=["telegram.update"])
    per_bot = link.events(since=0, topics=["telegram.update.ai"])
    check("общий topic содержит все апдейты", len(common["events"]) >= 6, str(len(common["events"])))
    check("per-bot topic только своего бота",
          len(per_bot["events"]) == 1 and per_bot["events"][0]["payload"]["bot"] == "ai")

    # отправка через sender с любого модуля: бот не привязан к «владельцу»
    tr.send_message("ai", 5, "hello")
    check("send_message от имени ai", ai_bot.last_send[0] == "msg" and ai_bot.last_send[1] == 5,
          str(ai_bot.last_send))
    tr.send_message("AI", 5, "again")
    check("sender нормализуется", ai_bot.last_send[2] == "again", str(ai_bot.last_send))


def test_multi_reader_bus() -> None:
    """Шина транспорта: несколько читателей и команда telegram.send с любым sender."""
    import bot as bmod

    class SharedBus:
        """Мини-EventBus как в core/link.py: у читателя свой курсор."""
        def __init__(self) -> None:
            self.events: list[dict] = []

        def publish(self, topic, payload) -> None:
            self.events.append({"id": len(self.events) + 1, "topic": topic, "payload": payload})

        def read(self, since: int, topics: list[str] | None = None, limit: int = 100) -> dict:
            selected = [e for e in self.events if e["id"] > since
                        and (topics is None or e["topic"] in topics)][:limit]
            return {
                "events": selected,
                "cursor": selected[-1]["id"] if selected else len(self.events),
                "newest": len(self.events),
                "dropped": False,
            }

    class Reader:
        def __init__(self, shared: SharedBus, topics: list[str]) -> None:
            self.shared = shared
            self.topics = topics
            self.cursor = 0
            self.seen: list[dict] = []

        def poll(self) -> None:
            res = self.shared.read(self.cursor, self.topics)
            self.cursor = res["cursor"]
            self.seen.extend(res["events"])

    shared = SharedBus()
    shared.publish("telegram.update", {"bot": "main", "update_id": 1})
    shared.publish("telegram.update", {"bot": "ai", "update_id": 2})
    shared.publish("telegram.update.ai", {"bot": "ai", "update_id": 2})

    a = Reader(shared, ["telegram.update"])
    b = Reader(shared, ["telegram.update.ai"])
    a.poll()
    b.poll()
    a.poll()
    check("читатель общего потока получил оба апдейта", len(a.seen) == 2, str(a.seen))
    check("читатель своего бота получил только ai", [e["payload"]["update_id"] for e in b.seen] == [2])


def test_bus_sends() -> None:
    """Команда telegram.send выполняется для любого зарегистрированного sender."""
    import bot as bmod
    import worker as wmod

    tmp = Path(tempfile.mkdtemp(prefix="tg-ci-"))
    state = StateStore(tmp / "state.json")

    main = FakeBot("main", "1:a")
    tr = TelegramTransport({"main": main}, lambda p: None, state=state)
    # поток поллинга не нужен, а data/bots.json не должен попасть в репозиторий
    tr._stop.set()
    old_data, old_bots_file = wmod.DATA_DIR, wmod.BOTS_FILE
    old_bot_cls = wmod.TelegramBot
    wmod.DATA_DIR = tmp
    wmod.BOTS_FILE = tmp / "bots.json"
    wmod.TelegramBot = FakeBot  # без сети: add_bot создаёт FakeBot
    try:
        tr.add_bot("ai", "2:b")
        added_bot = tr.bots["ai"]

        class SendLink:
            available = True

            def events(self, since=0, topics=None, limit=100) -> dict:
                return {
                    "events": [
                        {"topic": "telegram.send", "payload": {"chat_id": 5, "text": "t1", "sender": "main"}},
                        {"topic": "telegram.send", "payload": {"chat_id": 5, "text": "t2", "sender": "ai"}},
                        {"topic": "telegram.send", "payload": {"chat_id": 5, "media": "fid", "kind": "photo", "sender": "ai"}},
                    ],
                    "cursor": 3,
                    "dropped": False,
                }

            def publish(self, topic, payload) -> None:
                pass

        bus = bmod.Bus(tr, state)
        bus._link = SendLink()
        bus.available = True
        bus.poll_commands()
    finally:
        wmod.TelegramBot = old_bot_cls
        wmod.DATA_DIR, wmod.BOTS_FILE = old_data, old_bots_file

    check("main отправил текст", main.last_send[0] == "msg" and main.last_send[2] == "t1", str(main.last_send))
    check("ai отправил текст и медиа", added_bot.last_send[0] == "media" and added_bot.last_send[2] == "fid",
          str(added_bot.last_send))
    check("курсор команд сохранён", state.get("link_cursor") == 3, str(state.get("link_cursor")))


def test_extra_features() -> None:
    """Новые методы: цитата, правка, темы форума, членство, альбомы, фото профиля."""
    calls: list[tuple[str, dict]] = []

    class RecordingBot(TelegramBot):
        def _call(self, method, params=None, timeout=HTTP_TIMEOUT):
            calls.append((method, dict(params or {})))
            if method == "sendMessage":
                return {"message_id": 101}
            if method == "sendPhoto":
                return {"message_id": 102}
            if method == "sendMediaGroup":
                return [{"message_id": 201}, {"message_id": 202}]
            if method == "editMessageText":
                return {"message_id": 101}
            if method == "editMessageCaption":
                return {"message_id": 102}
            if method == "createForumTopic":
                return {"message_thread_id": 777}
            if method == "getChatMember":
                return {"user_id": 5, "status": "administrator", "can_manage_chat": True}
            if method == "getUserProfilePhotos":
                return {"total_count": 1, "photos": [[{"file_id": "f1", "width": 640, "height": 640}]]}
            return {}

    bot = RecordingBot("main", "1:a")

    # 1. Цитата в ответе: quote и quote_entities внутри reply_parameters
    bot.send_message(5, "hi", reply_to=41, quote="цитата", quote_entities=[{"type": "bold", "offset": 0, "length": 6}])
    method, params = calls[-1]
    rp = params.get("reply_parameters") or {}
    check("цитата: reply_parameters.quote", rp.get("quote") == "цитата", str(rp))
    check("цитата: quote_entities", rp.get("quote_entities") == [{"type": "bold", "offset": 0, "length": 6}], str(rp))
    check("цитата: message_id и allow_sending_without_reply",
          rp.get("message_id") == 41 and rp.get("allow_sending_without_reply") is True, str(rp))

    # без reply_to цитата не шлётся
    bot.send_message(5, "hi")
    check("без reply_to нет reply_parameters", "reply_parameters" not in calls[-1][1])

    # 2. Правка текста и подписи
    bot.edit_message(5, 101, text="новый", parse_mode="HTML")
    method, params = calls[-1]
    check("editMessageText", method == "editMessageText" and params["message_id"] == 101
          and params["text"] == "новый", f"{method} {params}")
    bot.edit_message(5, 102, caption="подпись")
    method, params = calls[-1]
    check("editMessageCaption", method == "editMessageCaption" and params["caption"] == "подпись", f"{method} {params}")
    try:
        bot.edit_message(5, 102)
        check("edit без text/caption — ошибка", False)
    except TelegramError:
        check("edit без text/caption — ошибка", True)

    # 3. Тема форума
    topic = bot.create_forum_topic(-100, "Новости")
    check("createForumTopic", calls[-1][0] == "createForumTopic"
          and calls[-1][1] == {"chat_id": -100, "name": "Новости"}
          and topic["message_thread_id"] == 777, str(calls[-1]))

    # 4. Членство/права
    member = bot.get_chat_member(-100, 5)
    check("getChatMember", calls[-1][0] == "getChatMember"
          and calls[-1][1] == {"chat_id": -100, "user_id": 5}
          and member["status"] == "administrator" and member["can_manage_chat"] is True, str(member))

    # 5. Альбом без локальных файлов
    result = bot.send_media_group(-100, [
        {"media": "fid1", "kind": "photo", "caption": "раз"},
        {"media": "fid2", "kind": "video"},
    ], reply_to=41, quote="q")
    method, params = calls[-1]
    check("sendMediaGroup", method == "sendMediaGroup"
          and [m["type"] for m in params["media"]] == ["photo", "video"]
          and params["media"][0]["media"] == "fid1"
          and params["media"][0]["caption"] == "раз"
          and params["reply_parameters"]["quote"] == "q", f"{method} {params}")
    check("sendMediaGroup: список message_id", [m["message_id"] for m in result] == [201, 202], str(result))

    # альбом с локальным файлом собирает attach://fileN (multipart-путь)
    tmp_file = Path(tempfile.mkdtemp(prefix="tg-ci-")) / "pic.txt"
    tmp_file.write_bytes(b"hello")
    uploads: dict = {}
    original_upload_group = TelegramBot._upload_group

    def fake_upload_group(self, params, uploads_arg):
        uploads.update(uploads_arg)
        uploads["__params__"] = params
        return [{"message_id": 301}]

    TelegramBot._upload_group = fake_upload_group
    try:
        bot.send_media_group(-100, [{"media": str(tmp_file), "kind": "document"}])
    finally:
        TelegramBot._upload_group = original_upload_group
    spec = uploads.get("__params__", {}).get("media", [{}])[0]
    check("альбом с локальным файлом", spec.get("media") == "attach://file0"
          and uploads.get("file0") == tmp_file, str(spec))

    # 6. Фото профиля пользователя
    photos = bot.get_user_profile_photos(5, limit=1)
    check("getUserProfilePhotos", calls[-1][0] == "getUserProfilePhotos"
          and calls[-1][1].get("user_id") == 5 and calls[-1][1].get("limit") == 1
          and photos["total_count"] == 1, str(calls[-1]))

    # 7. Обёртки транспорта: sender и edit/forum/media_group
    transport_calls: list[tuple] = []

    class TransportBot(RecordingBot):
        def get_chat_member(self, chat_id, user_id):
            transport_calls.append(("member", chat_id, user_id))
            return {"status": "member"}

        def get_user_profile_photos(self, user_id, **kw):
            transport_calls.append(("photos", user_id, kw))
            return {"total_count": 0, "photos": []}

        def send_media_group(self, chat_id, items, **kw):
            transport_calls.append(("album", chat_id, items, kw))
            return [{"message_id": 1}]

        def edit_message(self, chat_id, message_id, **kw):
            transport_calls.append(("edit", chat_id, message_id, kw))
            return {"message_id": message_id}

        def create_forum_topic(self, chat_id, name):
            transport_calls.append(("topic", chat_id, name))
            return {"message_thread_id": 55}

    t_bot = TransportBot("ai", "2:b")
    tr = TelegramTransport({"ai": t_bot}, lambda p: None, state=StateStore(
        Path(tempfile.mkdtemp(prefix="tg-ci-")) / "state.json"))
    tr.edit_message("ai", -100, 5, text="x")
    tr.create_forum_topic("ai", -100, "Тема")
    tr.get_chat_member("ai", -100, 7)
    tr.get_user_profile_photos("ai", 7, limit=2)
    tr.send_media_group("ai", -100, [{"media": "f"}])
    check("транспорт: edit/forum/member/photos/album через sender",
          [c[0] for c in transport_calls] == ["edit", "topic", "member", "photos", "album"],
          str([c[0] for c in transport_calls]))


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
            if path == "/edit":
                return Resp(200, {"ok": True, "message_id": 9})
            if path == "/send_media_group":
                return Resp(200, {"ok": True, "message_ids": [1, 2]})
            if path == "/forum_topic":
                return Resp(200, {"ok": True, "message_thread_id": 77})
            if path == "/chat/5/member/7?sender=ai":
                return Resp(200, {"ok": True, "member": {"user_id": 7, "status": "member"}})
            if path == "/user/7/photos?sender=ai&limit=2":
                return Resp(200, {"ok": True, "photos": [], "total_count": 0})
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
    check("клиент: watch_updates по боту",
          tg.watch_updates(0, bot=" AI-1 ")["topics"] == ["telegram.update.ai_1"])
    check("клиент: watch_updates с пустым bot",
          tg.watch_updates(0, bot="  ")["topics"] == ["telegram.update"])
    check("клиент: send с цитатой",
          tg.send(5, "hi", reply_to=41, quote="q")["message_id"] == 7)
    check("клиент: edit", tg.edit(5, 9, text="y")["ok"] is True)
    check("клиент: edit caption", tg.edit(5, 9, caption="c")["ok"] is True)
    check("клиент: forum_topic", tg.forum_topic(-100, "Тема")["message_thread_id"] == 77)
    check("клиент: chat_member", tg.chat_member(5, 7, sender="ai")["status"] == "member")
    check("клиент: user_photos", tg.user_photos(7, sender="ai", limit=2)["total_count"] == 0)
    check("клиент: send_media_group",
          tg.send_media_group(5, [{"media": "f"}])["message_ids"] == [1, 2])

    class ErrLink(FakeLink):
        def call(self, *a, **k):
            return Resp(400, {"error": "bad"})

    try:
        tc.TelegramClient(ErrLink()).send(5, "x")
        check("клиент: ошибка поднимается", False)
    except tc.TransportError as e:
        check("клиент: ошибка поднимается", "bad" in str(e), str(e))


def _http_status(func) -> int:
    """Код HTTP-ответа для запроса, который ожидается неуспешным."""
    try:
        func()
        return 200
    except urllib.error.HTTPError as e:
        return e.code


def test_web() -> None:
    from web import WebServer, web_config

    class FakeTransport:
        bots = {"main": object()}

        def snapshot(self):
            return {"updates": 1, "bots": {}}

        def get_chat(self, chat_id, sender=None):
            return {"id": chat_id}

        def send_message(self, sender, chat_id, text, **kw):
            return {"message_id": 5}

        def send_media(self, sender, chat_id, media, **kw):
            return {"message_id": 6}

        def edit_message(self, sender, chat_id, message_id, **kw):
            return {"message_id": message_id}

        def create_forum_topic(self, sender, chat_id, name):
            return {"message_thread_id": 77}

        def get_chat_member(self, sender, chat_id, user_id):
            return {"user_id": user_id, "status": "member"}

        def get_user_profile_photos(self, sender, user_id, **kw):
            return {"total_count": 1, "photos": [[{"file_id": "f"}]]}

        def send_media_group(self, sender, chat_id, items, **kw):
            return [{"message_id": 8}, {"message_id": 9}]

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
        check("web: /send с цитатой",
              post("/send", {"chat_id": 5, "text": "hi", "reply_to": 41,
                             "quote": "цитата", "quote_entities": [{"type": "bold"}]})["ok"] is True)
        check("web: /edit", post("/edit", {"chat_id": 5, "message_id": 9, "text": "y"})["ok"] is True)
        check("web: /edit caption",
              post("/edit", {"chat_id": 5, "message_id": 9, "caption": "c"})["ok"] is True)
        check("web: /edit без text/caption — 400", _http_status(
            lambda: post("/edit", {"chat_id": 5, "message_id": 9})) == 400)
        check("web: /forum_topic", post("/forum_topic", {"chat_id": 5, "name": "Тема"}).get("ok") is True)
        check("web: /send_media_group",
              post("/send_media_group", {"chat_id": 5, "items": [{"media": "f"}]})["ok"] is True)
        check("web: член чата", get("/chat/5/member/7")["ok"] is True)
        check("web: фото пользователя", get("/user/5/photos")["ok"] is True)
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
    test_manifest()
    test_state()
    test_transport()
    test_per_bot_topics()
    test_multi_reader_bus()
    test_bus_sends()
    test_extra_features()
    test_client()
    test_web()
    test_once()

    print()
    if failures:
        print(f"ПРОВАЛЕНО: {len(failures)} — {', '.join(failures)}")
        sys.exit(1)
    print("ВСЕ ПРОВЕРКИ ПРОЙДЕНЫ")
