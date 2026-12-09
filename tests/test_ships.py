from __future__ import annotations

import json
import tempfile
import time
import unittest
from datetime import datetime, timezone
from pathlib import Path

import ships
import watcher


def static_msg(mmsi: int, name: str, imo: int, dest: str, month: int, day: int, hour: int = 12, typ: int = 70) -> dict:
    return {
        "MessageType": "ShipStaticData",
        "MetaData": {"MMSI": mmsi, "ShipName": name},
        "Message": {"ShipStaticData": {
            "UserID": mmsi, "ImoNumber": imo, "Name": name + "@@", "CallSign": "ABCD", "Type": typ,
            "Destination": dest, "Eta": {"Month": month, "Day": day, "Hour": hour, "Minute": 0},
            "MaximumStaticDraught": 9.5,
        }},
    }


def pos_msg(mmsi: int, lat: float, lon: float, sog: float = 15.0, nav: int = 0) -> dict:
    return {
        "MessageType": "PositionReport",
        "MetaData": {"MMSI": mmsi},
        "Message": {"PositionReport": {"UserID": mmsi, "Latitude": lat, "Longitude": lon, "Sog": sog, "Cog": 88.0,
                                       "TrueHeading": 87, "NavigationalStatus": nav}},
    }


class TestShips(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.tr = ships.ShipTracker("test-key", Path(self.tmp.name) / "ships.db")
        self.tr.changed_tracking = lambda: None  # bez połączenia z aisstream.io w testach

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def feed_static(self, msg: dict) -> None:
        mmsi, d = ships.parse_static(msg)
        self.tr.db.upsert_static(mmsi, d)

    def feed_pos(self, msg: dict) -> None:
        mmsi, p = ships.parse_position(msg)
        self.tr.db.upsert_position(mmsi, p)

    def test_parse_and_find(self) -> None:
        self.feed_static(static_msg(255806000, "GRANDE NAPOLI", 9246633, "DEBRV", 12, 10))
        self.feed_static(static_msg(255806001, "GRANDE NAPOLI II", 9246634, "BEANR", 12, 11))
        kind, found = self.tr.find("grande napoli")
        self.assertEqual(kind, "name")
        self.assertEqual([s["mmsi"] for s in found], ["255806000"])  # dokładna nazwa ma pierwszeństwo
        self.assertEqual(found[0]["name"], "GRANDE NAPOLI")  # bez "@@" z AIS
        kind, found = self.tr.find("napoli")
        self.assertEqual(len(found), 2)
        self.assertEqual(self.tr.find("IMO 9246633")[1][0]["mmsi"], "255806000")
        self.assertEqual(self.tr.find("255806000")[0], "mmsi")
        self.assertEqual(self.tr.find("MSCU 1234567")[0], "container")
        self.assertEqual(self.tr.find("")[0], "empty")
        # brak pozycji (91/181) jest ignorowany
        self.assertIsNone(ships.parse_position(pos_msg(255806000, 91.0, 181.0)))

    def test_eta_year_inference(self) -> None:
        now = datetime(2026, 12, 20, tzinfo=timezone.utc)
        self.assertEqual(ships.eta_datetime(1, 5, 8, 0, now).year, 2027)  # styczeń po grudniu = następny rok
        self.assertEqual(ships.eta_datetime(12, 10, 8, 0, now).year, 2026)  # niedawno minione
        self.assertIsNone(ships.eta_datetime(0, 0, 24, 60, now))  # brak ETA w AIS
        self.assertIsNone(ships.eta_datetime(2, 30, 0, 0, now))  # nieistniejąca data

    def test_card_and_follow_limit(self) -> None:
        self.feed_static(static_msg(255806000, "GRANDE NAPOLI", 9246633, "DEBRV", 12, 10))
        self.feed_pos(pos_msg(255806000, 45.5, -40.25))
        text, kb, loc = self.tr.card("255806000", 42)
        self.assertIn("GRANDE NAPOLI", text)
        self.assertIn("IMO 9246633", text)
        self.assertIn("DEBRV", text)
        self.assertIn("ETA", text)
        self.assertEqual(loc, (45.5, -40.25))
        self.assertEqual(kb["inline_keyboard"][0][0]["callback_data"], "shp:f:255806000")
        self.assertIn("vesselfinder.com/vessels/details/9246633", kb["inline_keyboard"][1][0]["url"])
        self.tr.follow(42, "255806000")
        self.assertEqual(self.tr.card("255806000", 42)[1]["inline_keyboard"][0][0]["callback_data"], "shp:u:255806000")
        self.tr.max_per_user = 1
        self.assertIn("najwyżej", self.tr.follow(42, "255806001"))

    def test_notifications(self) -> None:
        now = datetime.now(timezone.utc)
        self.feed_static(static_msg(255806000, "GRANDE NAPOLI", 9246633, "DEBRV", now.month, min(now.day, 28)))
        self.tr.follow(42, "255806000")
        sent: list[tuple[str, str]] = []
        send = lambda uid, text: sent.append((uid, text)) or True  # noqa: E731
        self.assertEqual(self.tr.check_changes(send), 0)  # bez zmian - cisza

        self.feed_pos(pos_msg(255806000, 53.5, 8.5))
        self.tr.check_changes(send)
        self.assertIn("pojawił się sygnał", sent[-1][1])

        # ETA później o 3 dni -> opóźnienie
        later = datetime.fromtimestamp(time.time() + 3 * 86400, timezone.utc)
        self.feed_static(static_msg(255806000, "GRANDE NAPOLI", 9246633, "DEBRV", later.month, later.day))
        sent.clear()
        self.tr.check_changes(send)
        self.assertTrue(any("opóźnienie" in t for _, t in sent), sent)

        # zacumował -> raz
        self.feed_pos(pos_msg(255806000, 53.54, 8.58, sog=0.0, nav=5))
        sent.clear()
        self.tr.check_changes(send)
        self.tr.check_changes(send)
        self.assertEqual(sum("zacumował" in t for _, t in sent), 1)

        # brak sygnału od doby -> raz
        self.tr.db.conn.execute("UPDATE positions SET ts=?", (time.time() - 2 * 86400,))
        self.tr.db.conn.commit()
        sent.clear()
        self.tr.check_changes(send)
        self.tr.check_changes(send)
        self.assertEqual(sum("brak sygnału" in t for _, t in sent), 1)

    def test_daily_summary_once_per_day(self) -> None:
        self.feed_static(static_msg(255806000, "GRANDE NAPOLI", 9246633, "DEBRV", 12, 10))
        self.tr.follow(42, "255806000")
        sent: list[str] = []
        send = lambda uid, text: sent.append(text) or True  # noqa: E731
        early = datetime(2026, 12, 1, 6, 0, tzinfo=timezone.utc)  # 7:00 PL
        self.assertEqual(self.tr.daily_summary(send, early), 0)
        noon = datetime(2026, 12, 1, 11, 0, tzinfo=timezone.utc)
        self.assertEqual(self.tr.daily_summary(send, noon), 1)
        self.assertEqual(self.tr.daily_summary(send, noon), 0)
        self.assertIn("GRANDE NAPOLI", sent[0])


class FakeTg:
    def __init__(self, tracker: ships.ShipTracker | None):
        self.ships = tracker
        self.sent: list[tuple[str, str, dict | None]] = []
        self.locations: list[tuple[float, float]] = []
        self.answers: list[str] = []
        self.edits: list[str] = []

    def send_private(self, uid, text):
        self.sent.append(("private", text, None))

    def send_kb(self, uid, text, kb=None):
        self.sent.append(("kb", text, kb))
        return True

    def send_location(self, uid, lat, lon):
        self.locations.append((lat, lon))

    def answer(self, cid, text):
        self.answers.append(text)

    def edit_kb(self, chat, mid, text, kb=None):
        self.edits.append(text)

    def allowed_chat(self, chat_id):
        return False

    def is_admin(self, chat, uid):
        return False


class TestShipCommands(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.tr = ships.ShipTracker("test-key", Path(self.tmp.name) / "ships.db")
        self.tr.changed_tracking = lambda: None
        mmsi, d = ships.parse_static(static_msg(255806000, "GRANDE NAPOLI", 9246633, "DEBRV", 12, 10))
        self.tr.db.upsert_static(mmsi, d)
        mmsi, p = ships.parse_position(pos_msg(255806000, 45.5, -40.25))
        self.tr.db.upsert_position(mmsi, p)

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def test_ship_command_and_follow_button(self) -> None:
        tg = FakeTg(self.tr)
        watcher._handle_private_message({"text": "/ship grande napoli", "from": {"id": 42}, "chat": {"id": 42}}, tg)
        self.assertEqual(tg.locations, [(45.5, -40.25)])
        self.assertIn("GRANDE NAPOLI", tg.sent[-1][1])
        cq = {"id": "c1", "from": {"id": 42}, "data": "shp:f:255806000",
              "message": {"message_id": 7, "chat": {"id": 42, "type": "private"}, "text": "🚢 GRANDE NAPOLI"}}
        watcher.handle_callbacks([{"update_id": 1, "callback_query": cq}], tg, None, None)
        self.assertTrue(self.tr.db.is_tracked("42", "255806000"))
        self.assertIn("Śledzę", tg.answers[-1])
        self.assertEqual(len(tg.edits), 1)
        watcher._handle_private_message({"text": "/statki", "from": {"id": 42}, "chat": {"id": 42}}, tg)
        self.assertIn("Twoje statki (1/10)", tg.sent[-1][1])

    def test_container_and_disabled(self) -> None:
        tg = FakeTg(self.tr)
        watcher._handle_private_message({"text": "/ship MSCU1234567", "from": {"id": 42}, "chat": {"id": 42}}, tg)
        self.assertIn("numer kontenera", tg.sent[-1][1])
        off = FakeTg(None)
        watcher._handle_private_message({"text": "/ship test", "from": {"id": 42}, "chat": {"id": 42}}, off)
        self.assertIn("nie jest jeszcze włączone", off.sent[-1][1])


if __name__ == "__main__":
    unittest.main()
