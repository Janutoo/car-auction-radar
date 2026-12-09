from __future__ import annotations

import json
import tempfile
import time
import unittest
from pathlib import Path

import watcher


class FakeTelegram(watcher.Telegram):
    def __init__(self, store: watcher.Store, community: watcher.CommunityConfig | None = None):
        super().__init__(
            token="test-token",
            chat_id="-1001",
            store=store,
            topics=True,
            buttons=True,
            watch_button=False,
            community=community or watcher.CommunityConfig(),
        )
        self.calls: list[tuple[str, dict]] = []
        self.next_tid = 100
        self.next_mid = 500
        self.fail_dm = False
        self.ignore_topic_not_modified = True
        self.member_roles: dict[tuple[str, int], str] = {}

    def _call(self, method: str, payload: dict, timeout: float = 30) -> dict:
        self.calls.append((method, dict(payload)))
        if method == "createForumTopic":
            self.next_tid += 1
            return {"ok": True, "result": {"message_thread_id": self.next_tid}}
        if method == "closeForumTopic":
            if self.ignore_topic_not_modified and int(payload["message_thread_id"]) == 999:
                raise RuntimeError("Telegram closeForumTopic: 400 Bad Request: TOPIC_NOT_MODIFIED")
            return {"ok": True, "result": True}
        if method == "sendMessage":
            if self.fail_dm and int(payload["chat_id"]) > 0:
                raise RuntimeError("Telegram sendMessage: 403 Forbidden: bot can't initiate conversation with a user")
            self.next_mid += 1
            return {"ok": True, "result": {"message_id": self.next_mid}}
        if method in ("pinChatMessage", "editMessageText", "approveChatJoinRequest", "declineChatJoinRequest",
                      "answerCallbackQuery", "deleteMessage", "editMessageReplyMarkup"):
            return {"ok": True, "result": True}
        if method == "getChatMember":
            role = self.member_roles.get((str(payload["chat_id"]), int(payload["user_id"])), "member")
            return {"ok": True, "result": {"status": role}}
        return {"ok": True, "result": {}}

    def called(self, method: str) -> list[dict]:
        return [p for m, p in self.calls if m == method]


class TestTelegramCommunity(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.store = watcher.Store(Path(self.tmp.name) / "seen.db")
        self.tg = FakeTelegram(self.store)

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def test_topics_created_closed_and_rules_pinned_and_edited(self) -> None:
        # Istniejący wątek zapisany wcześniej w kv (w tym jeden już zamknięty -> TOPIC_NOT_MODIFIED)
        self.store.set("topic:🚗 A4", "999")
        self.store.set("topic:🚗 Q5", "555")
        self.tg.community.rules_in_general = False  # stary tryb: osobny wątek regulaminu

        self.tg.setup_community()

        created = [p["name"] for p in self.tg.called("createForumTopic")]
        self.assertIn("📜 Regulamin", created)
        self.assertIn("💬 Czat", created)
        self.assertNotIn("⚠️ Alerty", created)  # ostrzeżenia idą do adminów na priv, wątku nie ma
        self.assertIn("💱 Kursy walut", created)

        closed_ids = {int(p["message_thread_id"]) for p in self.tg.called("closeForumTopic")}
        rules_tid = int(self.store.get("topic:📜 Regulamin"))
        chat_tid = int(self.store.get("topic:💬 Czat"))
        self.assertIn(rules_tid, closed_ids)
        self.assertIn(999, closed_ids)
        self.assertIn(555, closed_ids)
        self.assertNotIn(chat_tid, closed_ids)

        # Regulamin wysłany i przypięty z disable_notification
        pins = self.tg.called("pinChatMessage")
        self.assertEqual(len(pins), 1)
        self.assertEqual(pins[0]["disable_notification"], "true")

        # Nowy wątek modelu zamykany od razu po utworzeniu
        self.tg.calls.clear()
        car_tid = self.tg.topic_id("🚗 XC60")
        self.assertIsNotNone(car_tid)
        self.assertEqual([int(p["message_thread_id"]) for p in self.tg.called("closeForumTopic")], [car_tid])

        # Zmiana treści regulaminu -> editMessageText zamiast sendMessage
        self.tg.calls.clear()
        self.tg.community.rules = "📜 Nowy regulamin"
        self.tg.setup_community()
        edits = self.tg.called("editMessageText")
        self.assertEqual(len(edits), 1)
        self.assertEqual(edits[0]["text"], "📜 Nowy regulamin")
        self.assertEqual(len(self.tg.called("sendMessage")), 0)

    def test_rules_in_general_topic(self) -> None:
        # stary osobny wątek regulaminu z wiadomością -> usunięty, regulamin trafia do General
        self.store.set("topic:📜 Regulamin", "77")
        self.store.set("rules_msg:-1001", "40")
        self.store.set("rules_text:-1001", "stary")

        self.tg.setup_community()

        self.assertEqual(self.tg.called("editGeneralForumTopic")[0]["name"], "📜 Regulamin")
        self.assertEqual(len(self.tg.called("closeGeneralForumTopic")), 1)
        self.assertEqual([int(p["message_thread_id"]) for p in self.tg.called("deleteForumTopic")], [77])
        self.assertNotIn("📜 Regulamin", [p["name"] for p in self.tg.called("createForumTopic")])
        rules_msgs = [p for p in self.tg.called("sendMessage") if p["text"] == self.tg.community.rules]
        self.assertEqual(len(rules_msgs), 1)
        self.assertNotIn("message_thread_id", rules_msgs[0])
        self.assertEqual(len(self.tg.called("pinChatMessage")), 1)

        # kolejne przejście: bez zmiany nazwy, bez nowej wiadomości
        self.tg.calls.clear()
        self.tg.setup_community()
        self.assertEqual(len(self.tg.called("editGeneralForumTopic")), 0)
        self.assertEqual(len(self.tg.called("deleteForumTopic")), 0)
        self.assertEqual(len([p for p in self.tg.called("sendMessage") if p["text"] == self.tg.community.rules]), 0)

    def test_join_request_accept_duplicate_and_wrong_user(self) -> None:
        now = int(time.time())
        upd = {
            "update_id": 1,
            "chat_join_request": {
                "chat": {"id": -1001, "title": "Audi Polska"},
                "from": {"id": 42, "first_name": "Jan <script>"},
                "user_chat_id": 42,
                "date": now,
            },
        }
        watcher.handle_callbacks([upd], self.tg, self.store, lambda: None)
        dms = self.tg.called("sendMessage")
        self.assertEqual(len(dms), 1)
        self.assertEqual(dms[0]["chat_id"], 42)
        self.assertIn("Jan &lt;script&gt;", dms[0]["text"])
        self.assertIn("Audi Polska", dms[0]["text"])
        markup = json.loads(dms[0]["reply_markup"])
        self.assertEqual(markup["inline_keyboard"][0][0]["callback_data"], "join:ok:-1001")

        # Ponowna prośba dla tej samej osoby -> nie wysyła drugi raz
        self.tg.calls.clear()
        watcher.handle_callbacks([upd], self.tg, self.store, lambda: None)
        self.assertEqual(len(self.tg.called("sendMessage")), 0)

        # Kliknięcie przez inną osobę -> odrzucone
        self.tg.calls.clear()
        wrong_click = {
            "update_id": 2,
            "callback_query": {
                "id": "cq1",
                "from": {"id": 999},
                "data": "join:ok:-1001",
                "message": {"message_id": 501, "chat": {"id": 42}},
            },
        }
        watcher.handle_callbacks([wrong_click], self.tg, self.store, lambda: None)
        self.assertEqual(len(self.tg.called("approveChatJoinRequest")), 0)
        self.assertEqual(len(self.tg.called("answerCallbackQuery")), 1)

        # Poprawne kliknięcie przez autora prośby
        self.tg.calls.clear()
        good_click = {
            "update_id": 3,
            "callback_query": {
                "id": "cq2",
                "from": {"id": 42},
                "data": "join:ok:-1001",
                "message": {"message_id": 501, "chat": {"id": 42}},
            },
        }
        watcher.handle_callbacks([good_click], self.tg, self.store, lambda: None)
        approves = self.tg.called("approveChatJoinRequest")
        self.assertEqual(len(approves), 1)
        self.assertEqual(approves[0]["user_id"], 42)
        edits = self.tg.called("editMessageText")
        self.assertEqual(len(edits), 1)
        self.assertEqual(edits[0]["text"], "✅ Witamy w grupie Audi Polska!")
        self.assertIsNotNone(self.store.get("join:-1001:42"))

    def test_old_join_request_fallback_and_reject_after_hours(self) -> None:
        old_ts = int(time.time()) - 600  # 10 min temu (> 5 min)
        upd_leave = {
            "update_id": 10,
            "chat_join_request": {
                "chat": {"id": -1001, "title": "Audi"},
                "from": {"id": 77, "first_name": "Ala"},
                "user_chat_id": 77,
                "date": old_ts,
            },
        }
        watcher.handle_callbacks([upd_leave], self.tg, self.store, lambda: None)
        self.assertEqual(len(self.tg.called("sendMessage")), 0)
        self.assertEqual(len(self.tg.called("approveChatJoinRequest")), 0)

        # join_reject_after_hours odrzuca starą prośbę
        self.tg.community.join_reject_after_hours = 0.05  # 3 min
        watcher.reject_expired_join_requests(self.tg, self.store)
        declines = self.tg.called("declineChatJoinRequest")
        self.assertEqual(len(declines), 1)
        self.assertEqual(declines[0]["user_id"], 77)

        # join_fallback = "approve"
        self.tg.calls.clear()
        self.tg.community.join_fallback = "approve"
        upd_approve = {
            "update_id": 11,
            "chat_join_request": {
                "chat": {"id": -1001, "title": "Audi"},
                "from": {"id": 88, "first_name": "Ola"},
                "user_chat_id": 88,
                "date": old_ts,
            },
        }
        watcher.handle_callbacks([upd_approve], self.tg, self.store, lambda: None)
        self.assertEqual(len(self.tg.called("sendMessage")), 0)
        self.assertEqual(len(self.tg.called("approveChatJoinRequest")), 1)

    def test_service_messages_deleted_and_foreign_chat_ignored(self) -> None:
        updates = [
            {"update_id": 20, "message": {"message_id": 11, "chat": {"id": -1001}, "new_chat_members": [{"id": 5}]}},
            {"update_id": 21, "message": {"message_id": 12, "chat": {"id": -1001}, "left_chat_member": {"id": 5}}},
            {"update_id": 22, "message": {"message_id": 13, "chat": {"id": -9999}, "new_chat_members": [{"id": 5}]}},
            {
                "update_id": 23,
                "chat_join_request": {
                    "chat": {"id": -9999, "title": "Obca"},
                    "from": {"id": 5, "first_name": "X"},
                    "user_chat_id": 5,
                    "date": int(time.time()),
                },
            },
        ]
        watcher.handle_callbacks(updates, self.tg, self.store, lambda: None)
        deleted = [p["message_id"] for p in self.tg.called("deleteMessage")]
        self.assertEqual(deleted, [11, 12])
        self.assertEqual(len(self.tg.called("sendMessage")), 0)

    def test_hide_button_admin_only_and_cache(self) -> None:
        self.tg.member_roles[("-1001", 10)] = "member"
        self.tg.member_roles[("-1001", 20)] = "administrator"

        member_click = {
            "update_id": 30,
            "callback_query": {
                "id": "cq_m",
                "from": {"id": 10},
                "data": "hide:1-123",
                "message": {"message_id": 200, "chat": {"id": -1001}},
            },
        }
        watcher.handle_callbacks([member_click], self.tg, self.store, lambda: None)
        self.assertIsNone(self.store.get("hidden:1-123"))
        self.assertEqual(self.tg.called("answerCallbackQuery")[0]["text"], "Tylko administrator może ukrywać oferty")

        admin_click = {
            "update_id": 31,
            "callback_query": {
                "id": "cq_a",
                "from": {"id": 20},
                "data": "hide:1-123",
                "message": {"message_id": 200, "chat": {"id": -1001}},
            },
        }
        watcher.handle_callbacks([admin_click, admin_click], self.tg, self.store, lambda: None)
        self.assertEqual(self.store.get("hidden:1-123"), "1")
        # getChatMember wywołane tylko raz dla admina dzięki cache
        admin_lookups = [p for p in self.tg.called("getChatMember") if p["user_id"] == 20]
        self.assertEqual(len(admin_lookups), 1)


if __name__ == "__main__":
    unittest.main()
