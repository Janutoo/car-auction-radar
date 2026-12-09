"""Śledzenie statków po danych AIS z aisstream.io (darmowy klucz: https://aisstream.io, logowanie przez GitHub).

- Wątek "static" słucha globalnie komunikatów ShipStaticData (nazwa, IMO, MMSI, port docelowy, ETA) i buduje
  bazę statków, dzięki której /ship znajduje statek po nazwie albo IMO.
- Wątek "positions" słucha pozycji (PositionReport) tylko śledzonych statków (filtr MMSI, do 200).
- Dane są prawdziwe, ale tylko z sieci stacji brzegowych: na otwartym oceanie sygnału zwykle nie ma - wtedy
  pokazujemy ostatnią znaną pozycję. Port docelowy i ETA wpisuje załoga statku.
"""

from __future__ import annotations

import html
import json
import logging
import re
import sqlite3
import threading
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

log = logging.getLogger("watcher.ships")

AIS_URL = "wss://stream.aisstream.io/v0/stream"
WORLD = [[[-90.0, -180.0], [90.0, 180.0]]]
MAX_MMSI_FILTER = 200
STATIC_WRITE_EVERY_S = 6 * 3600  # niezmienione dane statku zapisujemy najwyżej co 6 h
NO_SIGNAL_ALERT_S = 24 * 3600
ETA_CHANGE_ALERT_S = 6 * 3600
CONTAINER_RE = re.compile(r"^[A-Z]{4}\d{7}$")

NAV_STATUS_PL = {
    0: "płynie (napęd silnikowy)",
    1: "na kotwicy",
    2: "bez napędu",
    3: "ograniczona zdolność manewrowa",
    4: "ograniczony zanurzeniem",
    5: "zacumowany w porcie",
    6: "na mieliźnie",
    7: "połów",
    8: "płynie (żagle)",
}


def ship_type_pl(t: int | None) -> str:
    if t is None:
        return ""
    if 70 <= t <= 79:
        return "statek towarowy (kontenerowiec / samochodowiec / drobnicowiec)"
    if 80 <= t <= 89:
        return "tankowiec"
    if 60 <= t <= 69:
        return "statek pasażerski / prom"
    return ""


def _norm_name(s: str) -> str:
    return re.sub(r"\s+", " ", re.sub(r"[^A-Z0-9 ]", " ", str(s or "").upper())).strip()


def eta_datetime(month: int | None, day: int | None, hour: int | None, minute: int | None,
                 now: datetime | None = None) -> datetime | None:
    """ETA z AIS nie ma roku - wybieramy rok najbliższy obecnej dacie (do 30 dni wstecz). Czas UTC."""
    now = now or datetime.now(timezone.utc)
    if not month or not day or not (1 <= int(month) <= 12) or not (1 <= int(day) <= 31):
        return None
    h = int(hour or 0) if hour is not None and int(hour) < 24 else 0
    mi = int(minute or 0) if minute is not None and int(minute) < 60 else 0
    for year in (now.year - 1, now.year, now.year + 1):
        try:
            cand = datetime(year, int(month), int(day), h, mi, tzinfo=timezone.utc)
        except ValueError:
            continue
        if now - timedelta(days=30) <= cand <= now + timedelta(days=335):
            return cand
    return None


def fmt_left(eta: datetime, now: datetime | None = None) -> str:
    now = now or datetime.now(timezone.utc)
    sec = (eta - now).total_seconds()
    if sec < 0:
        d = int(-sec // 86400)
        if d >= 1:
            return f"ETA minęło {d} dni temu (załoga nie zaktualizowała)"
        h = int(-sec // 3600)
        return f"ETA minęło {h} h temu" if h >= 1 else "ETA właśnie mija"
    d, h = int(sec // 86400), int(sec % 86400 // 3600)
    return f"za {d} dni {h} h" if d else f"za {h} h"


def fmt_ago(ts: float) -> str:
    m = int((time.time() - ts) // 60)
    if m < 60:
        return f"{m} min temu"
    if m < 48 * 60:
        return f"{m // 60} h temu"
    return f"{m // 1440} dni temu"


def _pl_time(dt: datetime) -> str:
    try:
        from zoneinfo import ZoneInfo

        loc = dt.astimezone(ZoneInfo("Europe/Warsaw"))
        return loc.strftime("%d.%m.%Y, %H:%M") + " (czas PL)"
    except Exception:  # noqa: BLE001
        return dt.strftime("%d.%m.%Y, %H:%M UTC")


class ShipDB:
    """Osobna baza data/ships.db (zapis z wątków AIS nie blokuje bazy ofert). Połączenie na wątek."""

    def __init__(self, path: Path):
        self.path = Path(path)
        self._local = threading.local()
        c = self.conn
        c.execute("PRAGMA journal_mode=WAL")
        c.executescript(
            """
            CREATE TABLE IF NOT EXISTS ships (
                mmsi TEXT PRIMARY KEY, imo TEXT, name TEXT, name_norm TEXT, callsign TEXT, type INTEGER,
                destination TEXT, eta_month INTEGER, eta_day INTEGER, eta_hour INTEGER, eta_minute INTEGER,
                draught REAL, static_ts REAL);
            CREATE INDEX IF NOT EXISTS ships_imo ON ships(imo);
            CREATE INDEX IF NOT EXISTS ships_name ON ships(name_norm);
            CREATE TABLE IF NOT EXISTS positions (
                mmsi TEXT PRIMARY KEY, lat REAL, lon REAL, sog REAL, cog REAL, heading INTEGER, nav INTEGER, ts REAL);
            CREATE TABLE IF NOT EXISTS tracking (
                user_id TEXT, mmsi TEXT, added_ts REAL, state TEXT, PRIMARY KEY(user_id, mmsi));
            CREATE TABLE IF NOT EXISTS kv (k TEXT PRIMARY KEY, v TEXT);
            CREATE TABLE IF NOT EXISTS viewed (mmsi TEXT PRIMARY KEY, ts REAL);
            """
        )
        c.commit()

    @property
    def conn(self) -> sqlite3.Connection:
        c = getattr(self._local, "c", None)
        if c is None:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            c = sqlite3.connect(self.path, timeout=30)
            c.row_factory = sqlite3.Row
            self._local.c = c
        return c

    # --- zapis z AIS
    def upsert_static(self, mmsi: str, d: dict[str, Any]) -> None:
        self.conn.execute(
            """INSERT INTO ships(mmsi, imo, name, name_norm, callsign, type, destination, eta_month, eta_day,
                                 eta_hour, eta_minute, draught, static_ts)
               VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?)
               ON CONFLICT(mmsi) DO UPDATE SET imo=excluded.imo, name=excluded.name, name_norm=excluded.name_norm,
                 callsign=excluded.callsign, type=excluded.type, destination=excluded.destination,
                 eta_month=excluded.eta_month, eta_day=excluded.eta_day, eta_hour=excluded.eta_hour,
                 eta_minute=excluded.eta_minute, draught=excluded.draught, static_ts=excluded.static_ts""",
            (mmsi, d.get("imo"), d.get("name"), _norm_name(d.get("name") or ""), d.get("callsign"), d.get("type"),
             d.get("destination"), d.get("eta_month"), d.get("eta_day"), d.get("eta_hour"), d.get("eta_minute"),
             d.get("draught"), time.time()),
        )
        self.conn.commit()

    def upsert_position(self, mmsi: str, p: dict[str, Any]) -> None:
        self.conn.execute(
            "INSERT OR REPLACE INTO positions(mmsi, lat, lon, sog, cog, heading, nav, ts) VALUES(?,?,?,?,?,?,?,?)",
            (mmsi, p["lat"], p["lon"], p.get("sog"), p.get("cog"), p.get("heading"), p.get("nav"), time.time()),
        )
        self.conn.commit()

    # --- odczyt
    def ship(self, mmsi: str) -> dict[str, Any] | None:
        r = self.conn.execute("SELECT * FROM ships WHERE mmsi=?", (mmsi,)).fetchone()
        return dict(r) if r else None

    def position(self, mmsi: str) -> dict[str, Any] | None:
        r = self.conn.execute("SELECT * FROM positions WHERE mmsi=?", (mmsi,)).fetchone()
        return dict(r) if r else None

    def by_imo(self, imo: str) -> list[dict[str, Any]]:
        return [dict(r) for r in self.conn.execute(
            "SELECT * FROM ships WHERE imo=? ORDER BY static_ts DESC", (imo,)).fetchall()]

    def search_name(self, q: str, limit: int = 8) -> list[dict[str, Any]]:
        n = _norm_name(q)
        if not n:
            return []
        exact = [dict(r) for r in self.conn.execute(
            "SELECT * FROM ships WHERE name_norm=? ORDER BY static_ts DESC LIMIT ?", (n, limit)).fetchall()]
        if exact:
            return exact
        return [dict(r) for r in self.conn.execute(
            "SELECT * FROM ships WHERE name_norm LIKE ? ORDER BY static_ts DESC LIMIT ?",
            (f"%{n}%", limit)).fetchall()]

    def count_ships(self) -> int:
        return int(self.conn.execute("SELECT COUNT(*) FROM ships").fetchone()[0])

    # --- śledzenie
    def track(self, user_id: str, mmsi: str) -> None:
        self.conn.execute("INSERT OR IGNORE INTO tracking(user_id, mmsi, added_ts, state) VALUES(?,?,?,?)",
                          (user_id, mmsi, time.time(), "{}"))
        self.conn.commit()

    def untrack(self, user_id: str, mmsi: str) -> None:
        self.conn.execute("DELETE FROM tracking WHERE user_id=? AND mmsi=?", (user_id, mmsi))
        self.conn.commit()

    def tracked_by(self, user_id: str) -> list[str]:
        return [r[0] for r in self.conn.execute(
            "SELECT mmsi FROM tracking WHERE user_id=? ORDER BY added_ts", (user_id,)).fetchall()]

    def is_tracked(self, user_id: str, mmsi: str) -> bool:
        return self.conn.execute("SELECT 1 FROM tracking WHERE user_id=? AND mmsi=?", (user_id, mmsi)).fetchone() \
            is not None

    def all_tracking(self) -> list[dict[str, Any]]:
        return [dict(r) for r in self.conn.execute("SELECT * FROM tracking ORDER BY added_ts").fetchall()]

    def mark_viewed(self, mmsi: str) -> bool:
        """Zapamiętuje oglądany statek (pozycję zbieramy przez dobę). True, gdy to nowy statek do nasłuchu."""
        new = self.conn.execute("SELECT 1 FROM viewed WHERE mmsi=? AND ts>?", (mmsi, time.time() - 86400)).fetchone() is None
        self.conn.execute("INSERT OR REPLACE INTO viewed(mmsi, ts) VALUES(?,?)", (mmsi, time.time()))
        self.conn.commit()
        return new

    def listen_mmsis(self) -> list[str]:
        """Śledzone statki + oglądane w ostatniej dobie (najpierw śledzone)."""
        out = self.tracked_mmsis()
        for r in self.conn.execute("SELECT mmsi FROM viewed WHERE ts>? ORDER BY ts DESC", (time.time() - 86400,)):
            if r[0] not in out:
                out.append(r[0])
        return out

    def tracked_mmsis(self) -> list[str]:
        return [r[0] for r in self.conn.execute("SELECT DISTINCT mmsi FROM tracking ORDER BY mmsi").fetchall()]

    def set_state(self, user_id: str, mmsi: str, state: dict[str, Any]) -> None:
        self.conn.execute("UPDATE tracking SET state=? WHERE user_id=? AND mmsi=?",
                          (json.dumps(state), user_id, mmsi))
        self.conn.commit()

    def get(self, k: str) -> str | None:
        r = self.conn.execute("SELECT v FROM kv WHERE k=?", (k,)).fetchone()
        return r[0] if r else None

    def set(self, k: str, v: str) -> None:
        self.conn.execute("INSERT OR REPLACE INTO kv(k, v) VALUES(?,?)", (k, v))
        self.conn.commit()


def parse_static(msg: dict[str, Any]) -> tuple[str, dict[str, Any]] | None:
    s = (msg.get("Message") or {}).get("ShipStaticData") or {}
    meta = msg.get("MetaData") or {}
    mmsi = str(s.get("UserID") or meta.get("MMSI") or "").strip()
    if not mmsi or not s:
        return None
    eta = s.get("Eta") or {}
    imo = s.get("ImoNumber")
    return mmsi, {
        "imo": str(imo) if imo and int(imo) > 0 else None,
        "name": str(s.get("Name") or meta.get("ShipName") or "").strip(" @"),
        "callsign": str(s.get("CallSign") or "").strip(" @"),
        "type": int(s["Type"]) if s.get("Type") is not None else None,
        "destination": str(s.get("Destination") or "").strip(" @"),
        "eta_month": eta.get("Month"),
        "eta_day": eta.get("Day"),
        "eta_hour": eta.get("Hour"),
        "eta_minute": eta.get("Minute"),
        "draught": s.get("MaximumStaticDraught"),
    }


def parse_position(msg: dict[str, Any]) -> tuple[str, dict[str, Any]] | None:
    m = msg.get("Message") or {}
    p = m.get("PositionReport") or m.get("StandardClassBPositionReport") or {}
    meta = msg.get("MetaData") or {}
    mmsi = str(p.get("UserID") or meta.get("MMSI") or "").strip()
    lat, lon = p.get("Latitude"), p.get("Longitude")
    if not mmsi or lat is None or lon is None or abs(float(lat)) > 90 or abs(float(lon)) > 180:
        return None  # 91/181 = brak pozycji w AIS
    hdg = p.get("TrueHeading")
    return mmsi, {
        "lat": float(lat), "lon": float(lon), "sog": p.get("Sog"), "cog": p.get("Cog"),
        "heading": hdg if hdg is not None and int(hdg) < 360 else None,
        "nav": p.get("NavigationalStatus"),
    }


class _AisStream(threading.Thread):
    """Jedno połączenie WebSocket z aisstream.io z automatycznym ponawianiem."""

    def __init__(self, name: str, api_key: str, db: ShipDB):
        super().__init__(name=f"ais-{name}", daemon=True)
        self.api_key = api_key
        self.db = db
        self.ws: Any = None
        self.connected = False
        self.messages = 0
        self.last_error = ""
        self._halt = threading.Event()

    def subscription(self) -> dict[str, Any] | None:
        raise NotImplementedError

    def handle(self, msg: dict[str, Any]) -> None:
        raise NotImplementedError

    def run(self) -> None:
        import websocket  # websocket-client

        delay = 5
        while not self._halt.is_set():
            sub = self.subscription()
            if sub is None:  # nic do słuchania (np. nikt nie śledzi statku)
                self._halt.wait(30)
                continue
            started = time.time()

            def on_open(ws: Any) -> None:
                ws.send(json.dumps(self.subscription() or sub))
                self.connected = True

            def on_message(_ws: Any, data: Any) -> None:
                if isinstance(data, (bytes, bytearray)):
                    data = data.decode("utf-8", "replace")
                try:
                    msg = json.loads(data)
                except ValueError:
                    return
                if "error" in msg:
                    self.last_error = str(msg.get("error"))[:200]
                    log.warning("AIS %s: %s", self.name, self.last_error)
                    return
                self.messages += 1
                try:
                    self.handle(msg)
                except Exception:  # noqa: BLE001 - pojedynczy zły komunikat nie może zatrzymać wątku
                    log.exception("AIS %s: komunikat", self.name)

            def on_error(_ws: Any, err: Any) -> None:
                self.last_error = str(err)[:200]

            self.ws = websocket.WebSocketApp(AIS_URL, on_open=on_open, on_message=on_message, on_error=on_error)
            try:
                self.ws.run_forever(ping_interval=30, ping_timeout=10)
            except Exception as err:  # noqa: BLE001
                self.last_error = str(err)[:200]
            self.connected = False
            if self._halt.is_set():
                break
            delay = 5 if time.time() - started > 120 else min(delay * 2, 300)
            log.info("AIS %s: rozłączono (%s) - ponawiam za %d s", self.name, self.last_error or "bez błędu", delay)
            self._halt.wait(delay)

    def resubscribe(self) -> None:
        sub = self.subscription()
        if self.ws is not None and self.connected and sub is not None:
            try:
                self.ws.send(json.dumps(sub))
            except Exception as err:  # noqa: BLE001
                log.info("AIS %s: zmiana subskrypcji: %s", self.name, err)
        elif self.ws is not None and self.connected and sub is None:
            self.ws.close()

    def stop(self) -> None:
        self._halt.set()
        if self.ws is not None:
            try:
                self.ws.close()
            except Exception:  # noqa: BLE001
                pass


class StaticStream(_AisStream):
    """Globalnie: dane statków (nazwa, IMO, port docelowy, ETA) - baza do wyszukiwania po nazwie / IMO."""

    def __init__(self, api_key: str, db: ShipDB):
        super().__init__("static", api_key, db)
        self._last: dict[str, tuple[str, float]] = {}

    def subscription(self) -> dict[str, Any]:
        return {"APIKey": self.api_key, "BoundingBoxes": WORLD, "FilterMessageTypes": ["ShipStaticData"]}

    def handle(self, msg: dict[str, Any]) -> None:
        parsed = parse_static(msg)
        if not parsed:
            return
        mmsi, d = parsed
        t = d.get("type")
        # do bazy tylko statki handlowe i pasażerskie (żeby nie rosła o jachty i kutry)
        if not d.get("imo") and not (t is not None and 60 <= t <= 89):
            return
        sig = json.dumps(d, sort_keys=True, default=str)
        prev = self._last.get(mmsi)
        if prev and prev[0] == sig and time.time() - prev[1] < STATIC_WRITE_EVERY_S:
            return
        self._last[mmsi] = (sig, time.time())
        self.db.upsert_static(mmsi, d)


class PositionStream(_AisStream):
    """Pozycje tylko śledzonych statków (filtr MMSI)."""

    def __init__(self, api_key: str, db: ShipDB):
        super().__init__("positions", api_key, db)
        self.mmsis: list[str] = []

    def subscription(self) -> dict[str, Any] | None:
        self.mmsis = [m for m in self.db.listen_mmsis() if re.fullmatch(r"\d{9}", m)][:MAX_MMSI_FILTER]
        if not self.mmsis:
            return None
        return {"APIKey": self.api_key, "BoundingBoxes": WORLD, "FiltersShipMMSI": self.mmsis,
                "FilterMessageTypes": ["PositionReport", "StandardClassBPositionReport", "ShipStaticData"]}

    def handle(self, msg: dict[str, Any]) -> None:
        if msg.get("MessageType") == "ShipStaticData":
            parsed = parse_static(msg)
            if parsed:
                self.db.upsert_static(*parsed)
            return
        parsed = parse_position(msg)
        if parsed:
            self.db.upsert_position(*parsed)


class ShipTracker:
    """Wszystko, czego potrzebuje bot: wątki AIS, wyszukiwanie, karta statku, powiadomienia."""

    def __init__(self, api_key: str, db_path: Path, max_per_user: int = 10, daily_hour: int = 9):
        self.api_key = api_key
        self.db = ShipDB(db_path)
        self.max_per_user = max_per_user
        self.daily_hour = daily_hour
        self.static = StaticStream(api_key, self.db)
        self.positions = PositionStream(api_key, self.db)
        self._resub_at = 0.0

    def start(self) -> None:
        self.static.start()
        self.positions.start()
        log.info("AIS: uruchomiono odbiór danych statków (aisstream.io)")

    def changed_tracking(self) -> None:
        # aisstream: najwyżej 1 zmiana subskrypcji na sekundę
        wait = self._resub_at + 1.5 - time.time()
        if wait > 0:
            time.sleep(wait)
        self._resub_at = time.time()
        self.positions.resubscribe()

    # ------------------------------------------------------------------ wyszukiwanie
    def find(self, query: str) -> tuple[str, list[dict[str, Any]]]:
        """('mmsi'|'imo'|'name'|'container'|'empty', wyniki)."""
        q = query.strip().upper()
        q_compact = re.sub(r"[\s-]", "", q)
        if not q:
            return "empty", []
        if CONTAINER_RE.match(q_compact):
            return "container", []
        if re.fullmatch(r"\d{9}", q_compact):
            ship = self.db.ship(q_compact) or {"mmsi": q_compact}
            return "mmsi", [ship]
        m = re.fullmatch(r"(?:IMO)?(\d{7})", q_compact)
        if m:
            return "imo", self.db.by_imo(m.group(1))
        return "name", self.db.search_name(q)

    # ------------------------------------------------------------------ prezentacja
    def card(self, mmsi: str, user_id: Any = None) -> tuple[str, dict[str, Any], tuple[float, float] | None]:
        """Tekst (HTML), przyciski i pozycja (do wysłania jako mapa)."""
        e = html.escape
        if self.db.mark_viewed(mmsi):  # zbieraj pozycję tego statku przez dobę, także bez 🔔 Śledź
            try:
                self.changed_tracking()
            except Exception as err:  # noqa: BLE001
                log.info("AIS: nasłuch %s: %s", mmsi, err)
        s = self.db.ship(mmsi) or {}
        p = self.db.position(mmsi)
        name = s.get("name") or f"MMSI {mmsi}"
        ids = [f"MMSI {mmsi}"] + ([f"IMO {s['imo']}"] if s.get("imo") else [])
        lines = [f"🚢 <b>{e(name)}</b>", f"🆔 {' · '.join(ids)}"]
        tp = ship_type_pl(s.get("type"))
        if tp:
            lines.append(f"🏷 {e(tp)}")
        loc = None
        if p:
            loc = (p["lat"], p["lon"])
            osm = f"https://www.openstreetmap.org/?mlat={p['lat']:.5f}&mlon={p['lon']:.5f}#map=7/{p['lat']:.4f}/{p['lon']:.4f}"
            lines.append(f"📍 <b>Pozycja:</b> {p['lat']:.4f}, {p['lon']:.4f} · {fmt_ago(p['ts'])} · "
                         f'<a href="{osm}">mapa</a>')
            mv = []
            if p.get("sog") is not None:
                mv.append(f"{float(p['sog']):.1f} węzła ({float(p['sog']) * 1.852:.0f} km/h)")
            if p.get("cog") is not None and float(p["cog"]) < 360:
                mv.append(f"kurs {float(p['cog']):.0f}°")
            if mv:
                lines.append("🧭 " + ", ".join(mv))
            nav = p.get("nav")
            if nav in NAV_STATUS_PL:
                lines.append(f"⚓ Status: {NAV_STATUS_PL[nav]}")
            if time.time() - p["ts"] > NO_SIGNAL_ALERT_S:
                lines.append("📡 Od dawna brak sygnału – statek jest pewnie na otwartym oceanie (poza zasięgiem "
                             "stacji AIS). To ostatnia znana pozycja.")
        else:
            lines.append("📍 <b>Pozycja:</b> jeszcze brak sygnału – właśnie zaczynam nasłuch. Statek w zasięgu stacji "
                         "AIS nadaje co kilka minut: kliknij 🔄 Odśwież za chwilę. Na otwartym oceanie sygnału "
                         "może nie być – wtedy kliknij 🔔 Śledź, a dam znać, gdy się pojawi.")
        if s.get("destination"):
            lines.append(f"🏁 <b>Port docelowy:</b> {e(s['destination'])}")
        eta = eta_datetime(s.get("eta_month"), s.get("eta_day"), s.get("eta_hour"), s.get("eta_minute"))
        if eta:
            lines.append(f"🕒 <b>ETA:</b> {_pl_time(eta)} · {fmt_left(eta)}")
        elif s:
            lines.append("🕒 <b>ETA:</b> załoga nie podała")
        if s.get("static_ts"):
            lines.append(f"<i>Port i ETA wpisuje załoga statku (dane z {fmt_ago(s['static_ts'])}).</i>")
        tracked = bool(user_id) and self.db.is_tracked(str(user_id), mmsi)
        vf = (f"https://www.vesselfinder.com/vessels/details/{s['imo']}" if s.get("imo")
              else f"https://www.vesselfinder.com/?mmsi={mmsi}")
        kb = {"inline_keyboard": [
            [{"text": "🔕 Przestań śledzić" if tracked else "🔔 Śledź", "callback_data": f"shp:{'u' if tracked else 'f'}:{mmsi}"},
             {"text": "🔄 Odśwież", "callback_data": f"shp:v:{mmsi}"}],
            [{"text": "🗺 VesselFinder", "url": vf},
             {"text": "🗺 MarineTraffic", "url": f"https://www.marinetraffic.com/en/ais/details/ships/mmsi:{mmsi}"}],
        ]}
        return "\n".join(lines), kb, loc

    def choices_keyboard(self, ships: list[dict[str, Any]]) -> dict[str, Any]:
        rows = []
        for s in ships[:8]:
            label = f"{s.get('name') or s['mmsi']}" + (f" · IMO {s['imo']}" if s.get("imo") else "")
            if s.get("destination"):
                label += f" → {s['destination']}"
            rows.append([{"text": label[:60], "callback_data": f"shp:v:{s['mmsi']}"}])
        return {"inline_keyboard": rows}

    def list_text(self, user_id: Any) -> tuple[str, dict[str, Any] | None]:
        mmsis = self.db.tracked_by(str(user_id))
        if not mmsis:
            return ("🚢 Nie śledzisz jeszcze żadnego statku.\nNapisz <code>/ship</code> i nazwę statku, IMO albo "
                    "MMSI, a potem kliknij 🔔 Śledź."), None
        lines = [f"🚢 <b>Twoje statki ({len(mmsis)}/{self.max_per_user})</b>", ""]
        rows = []
        for m in mmsis:
            lines.append(self.summary_line(m))
            s = self.db.ship(m) or {}
            rows.append([{"text": f"🔎 {s.get('name') or m}"[:40], "callback_data": f"shp:v:{m}"},
                         {"text": "🔕 Usuń", "callback_data": f"shp:u:{m}"}])
        return "\n".join(lines), {"inline_keyboard": rows}

    def summary_line(self, mmsi: str) -> str:
        e = html.escape
        s = self.db.ship(mmsi) or {}
        p = self.db.position(mmsi)
        txt = f"• <b>{e(s.get('name') or 'MMSI ' + mmsi)}</b>"
        if s.get("destination"):
            txt += f" → {e(s['destination'])}"
        eta = eta_datetime(s.get("eta_month"), s.get("eta_day"), s.get("eta_hour"), s.get("eta_minute"))
        if eta:
            txt += f"\n  🕒 ETA {_pl_time(eta)} · {fmt_left(eta)}"
        if p:
            osm = f"https://www.openstreetmap.org/?mlat={p['lat']:.5f}&mlon={p['lon']:.5f}#map=7/{p['lat']:.4f}/{p['lon']:.4f}"
            nav = NAV_STATUS_PL.get(p.get("nav"), "")
            txt += f'\n  📍 <a href="{osm}">{p["lat"]:.3f}, {p["lon"]:.3f}</a> · {fmt_ago(p["ts"])}' + (
                f" · {nav}" if nav else "")
        else:
            txt += "\n  📍 jeszcze brak sygnału"
        return txt

    # ------------------------------------------------------------------ śledzenie
    def follow(self, user_id: Any, mmsi: str) -> str:
        uid = str(user_id)
        if self.db.is_tracked(uid, mmsi):
            return "Już śledzisz ten statek"
        if len(self.db.tracked_by(uid)) >= self.max_per_user:
            return f"Możesz śledzić najwyżej {self.max_per_user} statków - usuń któryś w /statki"
        self.db.track(uid, mmsi)
        self.db.set_state(uid, mmsi, self._snapshot(mmsi, {}))
        self.changed_tracking()
        return "🔔 Śledzę - dam znać o zmianach i dopłynięciu"

    def unfollow(self, user_id: Any, mmsi: str) -> str:
        self.db.untrack(str(user_id), mmsi)
        self.changed_tracking()
        return "🔕 Już nie śledzę tego statku"

    def _snapshot(self, mmsi: str, old: dict[str, Any]) -> dict[str, Any]:
        s = self.db.ship(mmsi) or {}
        p = self.db.position(mmsi)
        eta = eta_datetime(s.get("eta_month"), s.get("eta_day"), s.get("eta_hour"), s.get("eta_minute"))
        return {
            **old,
            "dest": s.get("destination") or old.get("dest") or "",
            "eta": eta.isoformat() if eta else old.get("eta"),
            "had_pos": bool(p) or old.get("had_pos", False),
            "pos_ts": p["ts"] if p else old.get("pos_ts"),
        }

    def check_changes(self, send: Any) -> int:
        """Porównuje obecne dane z zapamiętanymi i wysyła powiadomienia: send(user_id, text). Zwraca liczbę."""
        e = html.escape
        sent = 0
        now = time.time()
        for row in self.db.all_tracking():
            uid, mmsi = row["user_id"], row["mmsi"]
            st = json.loads(row.get("state") or "{}")
            s = self.db.ship(mmsi) or {}
            p = self.db.position(mmsi)
            name = e(s.get("name") or f"MMSI {mmsi}")
            msgs: list[str] = []
            if p and not st.get("had_pos"):
                msgs.append(f"📍 <b>{name}</b> – pojawił się sygnał AIS.")
            dest = s.get("destination") or ""
            if dest and st.get("dest") and _norm_name(dest) != _norm_name(st["dest"]):
                msgs.append(f"🏁 <b>{name}</b> – zmiana portu docelowego: {e(st['dest'])} → <b>{e(dest)}</b>")
            eta = eta_datetime(s.get("eta_month"), s.get("eta_day"), s.get("eta_hour"), s.get("eta_minute"))
            if eta and st.get("eta"):
                old = datetime.fromisoformat(st["eta"])
                diff = (eta - old).total_seconds()
                if abs(diff) >= ETA_CHANGE_ALERT_S:
                    h = int(abs(diff) // 3600)
                    word = f"opóźnienie +{h // 24} dni {h % 24} h" if diff > 0 else f"szybciej o {h // 24} dni {h % 24} h"
                    msgs.append(f"⏰ <b>{name}</b> – zmiana ETA ({word}): {_pl_time(old)} → <b>{_pl_time(eta)}</b> "
                                f"· {fmt_left(eta)}")
            if p:
                nav, sog = p.get("nav"), float(p.get("sog") or 0)
                if nav == 5 and sog < 1 and not st.get("arrived"):
                    msgs.append(f"⚓ <b>{name}</b> zacumował" + (f" (port docelowy: {e(dest)})" if dest else "")
                                + f".\n📍 {p['lat']:.4f}, {p['lon']:.4f}")
                    st["arrived"] = True
                elif st.get("arrived") and nav == 0 and sog > 3:
                    msgs.append(f"🚢 <b>{name}</b> wypłynął z portu" + (f", kurs na {e(dest)}" if dest else "") + ".")
                    st["arrived"] = False
                if now - p["ts"] > NO_SIGNAL_ALERT_S and not st.get("nosig"):
                    msgs.append(f"📡 <b>{name}</b> – brak sygnału od ponad doby (pewnie otwarty ocean). "
                                f"Ostatnia pozycja: {p['lat']:.3f}, {p['lon']:.3f}.")
                    st["nosig"] = True
                elif st.get("nosig") and now - p["ts"] < 3600:
                    msgs.append(f"📶 <b>{name}</b> – sygnał wrócił: {p['lat']:.3f}, {p['lon']:.3f}.")
                    st["nosig"] = False
            for m in msgs:
                if send(uid, m):
                    sent += 1
            self.db.set_state(uid, mmsi, self._snapshot(mmsi, st))
        return sent

    def daily_summary(self, send: Any, now: datetime | None = None) -> int:
        """Raz dziennie (o daily_hour czasu PL) każdemu: gdzie są jego statki i ile dni do portu."""
        try:
            from zoneinfo import ZoneInfo

            loc = (now or datetime.now(timezone.utc)).astimezone(ZoneInfo("Europe/Warsaw"))
        except Exception:  # noqa: BLE001
            loc = now or datetime.now(timezone.utc)
        if loc.hour < self.daily_hour:
            return 0
        day = loc.strftime("%Y-%m-%d")
        if self.db.get("daily_day") == day:
            return 0
        self.db.set("daily_day", day)
        users: dict[str, list[str]] = {}
        for row in self.db.all_tracking():
            users.setdefault(row["user_id"], []).append(row["mmsi"])
        sent = 0
        for uid, mmsis in users.items():
            text = "🌅 <b>Twoje statki – raport dzienny</b>\n\n" + "\n".join(self.summary_line(m) for m in mmsis)
            if send(uid, text):
                sent += 1
        return sent

    def status_line(self) -> str:
        st = "✅" if self.static.connected else "⚠️"
        ps = ("✅" if self.positions.connected else "⚠️") if self.positions.mmsis else "–"
        err = f" · ostatni błąd: {html.escape(self.static.last_error or self.positions.last_error)}" if (
            self.static.last_error or self.positions.last_error) else ""
        return (f"🚢 AIS: baza {st} ({self.db.count_ships()} statków), pozycje {ps}, śledzonych "
                f"{len(self.db.tracked_mmsis())} statków przez {len({r['user_id'] for r in self.db.all_tracking()})} "
                f"osób{err}")


SHIP_HELP = (
    "🚢 <b>Śledzenie statku z Twoim autem</b>\n"
    "Napisz <code>/ship</code> i:\n"
    "• nazwę statku, np. <code>/ship GRANDE NAPOLI</code>\n"
    "• albo numer IMO (7 cyfr), np. <code>/ship 9246633</code>\n"
    "• albo MMSI (9 cyfr)\n"
    "Nazwę statku albo IMO znajdziesz w dokumentach przewozowych (B/L) albo u spedytora.\n\n"
    "Bot pokaże pozycję na mapie, port docelowy, ETA i ile dni zostało. Kliknij 🔔 <b>Śledź</b>, a bot sam "
    "napisze o zmianie ETA (opóźnieniu), porcie docelowym, braku sygnału i dopłynięciu, a codziennie rano "
    "wyśle krótki raport.\n"
    "<code>/statki</code> – Twoje śledzone statki.\n\n"
    "ℹ️ Dane są prawdziwe (AIS ze stacji brzegowych). Na środku oceanu zwykle nie ma zasięgu, wtedy widać "
    "ostatnią znaną pozycję. Port i ETA wpisuje załoga statku."
)
