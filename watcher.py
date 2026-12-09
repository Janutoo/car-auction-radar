#!/usr/bin/env python3
"""bid.cars watcher: szuka nowych aut wg filtrów z config.yaml i wysyła je na Telegram.

Uruchomienie:
    python watcher.py                 # pętla co `interval_minutes`
    python watcher.py --once          # jedno sprawdzenie (np. z crona)
    python watcher.py --once --dry-run            # wypisz w konsoli, nic nie wysyłaj/zapisuj
    python watcher.py --fixture tests/fixtures/volvo_search.json --dry-run   # test offline
    python watcher.py --test-telegram # wyślij wiadomość testową
    python watcher.py --login         # zaloguj się na bid.cars w oknie bota (dla Obserwowanych)
"""
from __future__ import annotations

import argparse
import html
import json
import logging
import math
import os
import random
import re
import socket
import sqlite3
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Any, Iterable, Iterator

import yaml

BASE = "https://bid.cars"
API_PATH = "/app/search/request"
KM_PER_MILE = 1.609344
UNKNOWN_ODOMETER = 999999  # bid.cars zwraca 999999 gdy przebieg nieznany / "exempt"

log = logging.getLogger("bidcars")

# Najpierw IPv4: na niektórych VPS połączenie IPv6 do części serwerów (Telegram, NBP) się nie
# zestawia i każde zapytanie czekałoby na nieudane połączenie. Dotyczy tylko zapytań Pythona (Chrome bez zmian).
_ORIG_GETADDRINFO = socket.getaddrinfo


def _getaddrinfo_prefer_v4(host: Any, *args: Any, **kwargs: Any) -> Any:
    res = _ORIG_GETADDRINFO(host, *args, **kwargs)
    if host == "api.telegram.org":  # Telegram: tylko IPv4
        return [r for r in res if r[0] == socket.AF_INET] or res
    return sorted(res, key=lambda r: r[0] != socket.AF_INET)  # reszta: IPv4 najpierw, IPv6 jako zapas


socket.getaddrinfo = _getaddrinfo_prefer_v4

COPART_CA = "https://www.copart.ca"
COPART_US = "https://www.copart.com"
# copart = copart.com (USA + Kanada, jedno źródło); copart_ca = tylko copart.ca
COPART_SITES = {"copart": COPART_US, "copart_ca": COPART_CA}
IAAI_CA = "https://ca.iaai.com"
PAST_AUCTION_GRACE_S = 3600  # po godzinie od startu aukcji uznajemy ją za rozegraną
SOURCES = ("bidcars", "copart", "copart_ca", "iaai_ca")
SOURCE_LABEL = {
    "bidcars": "bid.cars (USA)",
    "copart": "Copart USA+Kanada",
    "copart_ca": "Copart Canada",
    "iaai_ca": "IAAI Kanada",
}
# tytuły, z którymi auta nie zarejestrujesz (odpowiednik "czerwonego" dokumentu z bid.cars)
CA_TITLE_RED = [
    "IRREPAIRABLE", "IRREPARABLE", "NON-REPAIRABLE", "NON REPAIRABLE", "PARTS ONLY",
    "SCRAP", "JUNK", "DESTRUCTION", "HORS D'USAGE", "DISMANTLE", "IRRECUP",
]
# USA: te same kategorie, które bid.cars oznacza na czerwono (destruction/junk/parts only, bill of sale,
# dealer/export only, lien papers, repossession, nowojorskie MV-907A, non-repairable)
US_TITLE_RED = [
    "DESTRUCTION", "JUNK", "SCRAP", "PARTS ONLY", "NON-REPAIRABLE", "NON REPAIRABLE", "NONREPAIRABLE",
    "IRREPARABLE", "DISMANTL", "CRUSH", "BILL OF SALE", "BOS -", "BOS-", "907", "DIS/DLR", "DLR/EXP",
    "DEALER ONLY", "EXPORT ONLY", "LIEN PAPERS", "REPOSSESSION", "PERMIT TO SELL",
]
# Volvo XC60: znaki 4-6 VIN = silnik. Sprawdzone na autach z Copart, które mają silnik w nazwie
# (102=T5, A22=T6, BR0=T8 2018-21, H60=T8 Recharge 2022+ / Polestar, L12/M12=B5, 062=B6). Nowe XC60 (2023+)
# mają w nazwie samo "Plus/Ultimate/Ultra" - wtedy silnik bierzemy z VIN.
VOLVO_XC60_VIN_ENGINE = {"102": "T5", "A22": "T6", "BR0": "T8", "H60": "T8", "L12": "B5", "M12": "B5", "062": "B6"}
ENGINE_CODES = ("T4", "T5", "T6", "T8", "B4", "B5", "B6", "P6", "P8")
COPART_SORT = ["salelight_priority asc", "member_damage_group_priority asc", "auction_date_type desc",
               "auction_date_utc asc"]  # to samo sortowanie co strona: najpierw auta z wyznaczoną aukcją


# --------------------------------------------------------------------------- config


@dataclass
class Search:
    name: str
    make: str = "All"
    model: str = "All"
    year_from: int = 1900
    year_to: int = 2027
    max_km: int | None = None
    min_km: int | None = None
    hp_from: int | None = None
    hp_to: int | None = None
    keywords_any: list[str] = field(default_factory=list)
    keywords_exclude: list[str] = field(default_factory=list)
    # wersja wyposażenia: musi wystąpić jedna z nich (osobno od keywords_any, np. silnik ORAZ wersja)
    trims_any: list[str] = field(default_factory=list)
    exclude_damage: list[str] = field(default_factory=list)
    exclude_unknown_odometer: bool = True
    # stan auta, np. ["Run / Drive", "Starts"] (odpala i jeździ / odpala); puste = dowolny
    start_codes: list[str] = field(default_factory=list)
    # wyklucz sprzedawców zawierających ten tekst, np. ["Non-insurance"]
    exclude_sellers: list[str] = field(default_factory=list)
    # tylko auta z zielonym dokumentem na bid.cars: "Możliwość eksportu / Możliwa rejestracja w Polsce"
    require_export_ok: bool = False
    auction_type: str = "All"  # All / Copart / IAAI
    # Active = nadchodzące, jeszcze niesprzedane aukcje; Live = aukcja trwa teraz; można podać listę
    status: str | list[str] = "Active"
    # tylko aukcje w ciągu tylu najbliższych dni (Live zawsze przechodzi); puste = bez limitu
    max_days_ahead: float | None = None
    max_pages: int = 20
    extra_params: dict[str, Any] = field(default_factory=dict)
    # dodawaj nowe auta do "Obserwowane" na koncie bid.cars; None = ustawienie globalne
    add_to_watchlist: bool | None = None
    # ID wątku w grupie Telegram; puste = bot sam zakłada wątek "🚗 <name>"
    telegram_topic: int | None = None
    # osobna grupa Telegram dla tego wyszukiwania (np. grupa "Audi"); puste = TELEGRAM_CHAT_ID
    telegram_chat_id: str | None = None
    # skąd brać auta: bidcars (bid.cars: Copart+IAAI USA), copart (copart.com: USA + Kanada), copart_ca
    sources: list[str] = field(default_factory=lambda: ["bidcars"])
    # ustawienia tylko dla Copart: query, keywords_any, keywords_exclude, title_exclude,
    # accept_not_actual_odometer (domyślnie true). Copart nie podaje mocy, więc silnik po słowach z nazwy.
    copart: dict[str, Any] = field(default_factory=dict)
    copart_ca: dict[str, Any] = field(default_factory=dict)  # stara nazwa sekcji "copart"
    iaai: dict[str, Any] = field(default_factory=dict)  # słowa kluczowe tylko dla IAAI Kanada (opcjonalnie)
    # nazwy modelu w Copart / IAAI, gdy różnią się od bid.cars (np. BMW "3 Series" = "330I", "M340I");
    # wystarczy jedna z nich w nazwie auta. Puste = model musi zaczynać się od `model`.
    models_any: list[str] = field(default_factory=list)
    automatic_only: bool = False  # tylko automatyczna skrzynia biegów (manual odpada; brak informacji przechodzi)
    emoji: str = "🚗"  # emotka w nazwie wątku i w nagłówku oferty (np. 🚤 skutery wodne)
    enabled: bool = True  # False = wyszukiwanie wstrzymane (komenda admina /wylacz)
    # krótki opis wyposażenia wersji, dopisywany do oferty: {"Limited": "skóra, ...", "Trailhawk": "..."}
    # wartość może być słownikiem {"2018-2020": "...", "2021-2022 USA": "...", "2023+ CA": "..."} - wtedy opis
    # zależy od rocznika i kraju (USA = bid.cars, CA = Copart Kanada / IAAI Kanada)
    trim_notes: dict[str, Any] = field(default_factory=dict)
    info: str = ""  # dodatkowy tekst do przypiętej wiadomości z opisem filtra (opcjonalnie)
    vehicle_type: str = "Automobile"  # typ na bid.cars: Automobile, Personal Watercraft (skutery wodne), ATV (quady/UTV)

    @classmethod
    def from_dict(cls, d: dict[str, Any]) -> "Search":
        known = {f for f in cls.__dataclass_fields__}
        unknown = set(d) - known
        if unknown:
            raise ValueError(f"Nieznane pola w wyszukiwaniu {d.get('name')!r}: {sorted(unknown)}")
        s = cls(**d)
        s.keywords_any = [str(k) for k in s.keywords_any]
        s.keywords_exclude = [str(k) for k in s.keywords_exclude]
        s.trims_any = [str(k) for k in s.trims_any]
        s.exclude_damage = [str(k) for k in s.exclude_damage]
        s.start_codes = [str(k) for k in s.start_codes]
        if not s.statuses():
            raise ValueError(f"Puste pole status w wyszukiwaniu {s.name!r}")
        s.sources = [str(x) for x in (s.sources if isinstance(s.sources, list) else [s.sources])]
        bad = [x for x in s.sources if x not in SOURCES]
        if bad or not s.sources:
            raise ValueError(f"Nieznane źródło {bad} w wyszukiwaniu {s.name!r}; dostępne: {list(SOURCES)}")
        s.copart = {**dict(s.copart_ca or {}), **dict(s.copart or {})}
        s.exclude_sellers = [str(k) for k in s.exclude_sellers]
        if s.telegram_chat_id is not None:
            s.telegram_chat_id = str(s.telegram_chat_id).strip() or None
        return s

    # --- parametry wysyłane do bid.cars (wstępne zawężenie po stronie serwera)
    def statuses(self) -> list[str]:
        raw = self.status if isinstance(self.status, list) else [self.status]
        return [str(s) for s in raw if str(s).strip()]

    def api_params(self, status: str | None = None) -> dict[str, Any]:
        p: dict[str, Any] = {
            "search-type": "filters",
            "status": status or self.statuses()[0],
            "type": self.vehicle_type,
            "make": self.make,
            "model": self.model,
            "year-from": self.year_from,
            "year-to": self.year_to,
            "auction-type": self.auction_type,
            "order-by": "date",
        }
        # filtr przebiegu na bid.cars działa w milach
        if self.max_km is not None:
            p["odometer-to"] = math.ceil(self.max_km / KM_PER_MILE)
        if self.min_km is not None:
            p["odometer-from"] = math.floor(self.min_km / KM_PER_MILE)
        if self.hp_from is not None:
            p["engine-hp-from"] = self.hp_from
        if self.hp_to is not None:
            p["engine-hp-to"] = self.hp_to
        if self.automatic_only:
            p["transmission"] = "Automatic"
        p.update(self.extra_params)
        return p

    def api_url(self, page: int = 1, status: str | None = None) -> str:
        params = self.api_params(status)
        if page > 1:
            params["page"] = page
        return f"{BASE}{API_PATH}?{urllib.parse.urlencode(params)}"

    def copart_query(self) -> str:
        if self.copart.get("query"):
            return str(self.copart["query"])
        parts = [self.make] + ([] if self.model in ("All", "") else [self.base_model()])
        return " ".join(parts).lower()

    def trim_note(self, car: dict[str, Any]) -> str | None:
        """Opis wyposażenia wersji z nazwy auta (dłuższe nazwy najpierw: "High Altitude" przed "Altitude")."""
        name = f"{car.get('name_long') or car.get('name') or ''} {_vin_trim_text(car)}"
        for trim in sorted(self.trim_notes, key=len, reverse=True):
            if _word_in(trim, name) or ("-" in trim and _word_in(trim.replace("-", " "), name)):  # "R Design"
                note = _pick_trim_note(self.trim_notes[trim], car_year(car), car_country(car))
                return f"{trim}: {note}" if note else None
        return None

    def describe(self) -> str:
        """Przypinana na górze wątku wiadomość: jakie parametry ma filtr i co ma która wersja (HTML)."""
        e = html.escape
        num = lambda v: f"{int(v):,}".replace(",", " ")  # noqa: E731
        lines = [f"ℹ️ <b>Co trafia do wątku {e(self.topic_name())}</b>", ""]
        if not self.enabled:
            lines += ["⏸ <b>Wyszukiwanie chwilowo wstrzymane przez administratora.</b>", ""]
        what = {"Personal Watercraft": "skutery wodne", "ATV": "quady / UTV"}.get(self.vehicle_type)
        model = "wszystkie modele" if self.model in ("All", "") else self.base_model()
        make = "" if self.make in ("All", "") else f"{self.make} "
        lines.append(f"🚘 <b>Model:</b> {e(make + model)}" + (f" ({what})" if what else ""))
        if self.keywords_any:
            lines.append(f"🔤 <b>W nazwie jedno z:</b> {e(', '.join(self.keywords_any))}")
        if self.year_from > 1900 or self.year_to < 2027:
            yr = f"od {self.year_from}" if self.year_from > 1900 else ""
            yr += (" " if yr else "") + (f"do {self.year_to}" if self.year_to < 2027 else "")
            lines.append(f"📅 <b>Rocznik:</b> {yr.strip()}")
        else:
            lines.append("📅 <b>Rocznik:</b> wszystkie")
        if self.max_km is not None or self.min_km is not None:
            km = (f"od {num(self.min_km)} " if self.min_km else "") + (f"do {num(self.max_km)} km" if self.max_km else "km")
            lines.append(f"📏 <b>Przebieg:</b> {km}")
        if self.hp_from or self.hp_to:
            hp = (f"od {self.hp_from} " if self.hp_from else "") + (f"do {self.hp_to} " if self.hp_to else "") + "KM"
            lines.append(f"⚙️ <b>Moc:</b> {hp}")
        if self.trims_any:
            lines.append(f"⭐ <b>Wersje:</b> {e(', '.join(self.trims_any))}")
        if self.keywords_exclude:
            lines.append(f"🚫 <b>Bez:</b> {e(', '.join(self.keywords_exclude))}")
        if self.automatic_only:
            lines.append("🕹 <b>Skrzynia:</b> tylko automat")
        if self.start_codes:
            names = {"rundrive": "odpala i jeździ", "starts": "odpala"}
            st = [names.get(_norm_start(c), c) for c in self.start_codes]
            lines.append(f"🔑 <b>Stan:</b> {e(' / '.join(st))}")
        else:
            lines.append("🔑 <b>Stan:</b> dowolny (także nie odpala / brak informacji)")
        dmg_pl = {"flood": "powódź", "water": "zalanie", "burn": "pożar", "fire": "pożar"}
        dmg = list(dict.fromkeys(dmg_pl.get(d.lower(), d) for d in self.exclude_damage))
        if dmg:
            lines.append(f"💥 <b>Bez uszkodzeń:</b> {e(', '.join(dmg))}")
        if self.require_export_ok:
            lines.append("📄 <b>Dokument:</b> tylko z możliwością rejestracji w PL (zielony)")
        if self.exclude_sellers:
            lines.append(f"🏢 <b>Bez sprzedawcy:</b> {e(', '.join(self.exclude_sellers))}")
        lines.append(
            "⏰ <b>Aukcje:</b> "
            + (f"w ciągu {self.max_days_ahead:g} dni i trwające na żywo" if self.max_days_ahead else "wszystkie terminy")
        )
        src = {"bidcars": "bid.cars (całe USA)", "copart": "Copart Kanada" if "bidcars" in self.sources else "Copart",
               "copart_ca": "Copart Kanada", "iaai_ca": "IAAI Kanada"}
        lines.append(f"🌎 <b>Źródła:</b> {e(', '.join(src.get(x, x) for x in self.sources))}")
        if self.trim_notes:
            lines += ["", "🧾 <b>Co ma która wersja:</b>"]
            for t, n in self.trim_notes.items():
                if isinstance(n, dict):
                    lines += [f"• <b>{e(t)}</b> ({e(_sel_label(sel))}) – {e(str(v))}" for sel, v in n.items()]
                else:
                    lines.append(f"• <b>{e(t)}</b> – {e(str(n))}")
        if self.info:
            lines += ["", e(self.info)]
        text = "\n".join(lines)
        if len(html.unescape(re.sub(r"<[^>]+>", "", text))) > 3900 and self.trim_notes:  # limit Telegrama 4096
            cut = lines.index("🧾 <b>Co ma która wersja:</b>")
            lines = lines[:cut] + ["🧾 Opis wersji jest przy każdej ofercie (za długi na tę wiadomość)."] + (
                ["", e(self.info)] if self.info else [])
            text = "\n".join(lines)
        return text

    def topic_name(self) -> str:
        return f"{self.emoji} {self.name}"

    def base_model(self) -> str:
        """Model bez dopisku bid.cars "-Class" (GLC-Class -> GLC), bo Copart/IAAI piszą "GLC 300"."""
        return re.sub(r"[- ]class$", "", self.model.strip(), flags=re.I)

    copart_ca_query = copart_query

    def copart_filter(self) -> dict[str, list[str]]:
        """Wstępne zawężenie po stronie Copart (jak filtry na stronie): rocznik i przebieg.

        Przebieg aut z Kanady jest w km, z USA w milach - dlatego limit = liczba km (np. 120000). Nie wytnie
        żadnego auta z Kanady, a dokładny limit (mile -> km) i tak sprawdza matches().
        """
        f = {"YEAR": [f"lot_year:[{self.year_from} TO {self.year_to}]"]}
        if self.max_km is not None:
            f["ODM"] = [f"odometer_reading_received:[0 TO {int(self.max_km)}]"]
        return f

    def _kw(self, car: dict[str, Any], key: str) -> list[str]:
        """Słowa kluczowe; dla Copart/IAAI można je nadpisać w sekcji copart/iaai."""
        if is_copart(car) and key in self.copart:
            return [str(k) for k in self.copart[key] or []]
        if is_iaai(car) and key in self.iaai:
            return [str(k) for k in self.iaai[key] or []]
        return getattr(self, key)

    def page_url(self) -> str:
        return f"{BASE}/pl/search/results?{urllib.parse.urlencode(self.api_params())}"

    # --- dokładne filtrowanie po stronie skryptu
    def matches(self, car: dict[str, Any]) -> tuple[bool, str]:
        # name bywa ucięte ("Premium Plus S-..."), pełna nazwa jest w name_long
        # (name_long też bywa ucięte; wtedy krótkie name jest ucięte jeszcze bardziej, więc go nie dokładamy,
        # żeby ucięty fragment z name nie dawał fałszywych trafień)
        name = str(car.get("name_long") or car.get("name") or "")

        # na wszelki wypadek: nic, co już się zakończyło. (final_bid NIE oznacza sprzedaży - przy aktywnych
        # aukcjach to cena z poprzedniej, nieudanej aukcji tego samego auta wystawionego ponownie)
        if str(car.get("search_status") or "").lower() == "ended":
            return False, "aukcja zakończona"
        if is_copart(car) or is_iaai(car):
            # bid.cars zawęża markę/model/rocznik po swojej stronie, Copart/IAAI sprawdzamy tu
            if self.make not in ("All", "") and str(car.get("_make", "")).lower() != self.make.lower():
                return False, "inna marka"
            if self.models_any:
                car_model = str(car.get("_model", ""))
                if not any(_word_in(m, name) or car_model.upper().startswith(m.upper()) for m in self.models_any):
                    return False, "inny model"
            elif self.model not in ("All", "") and not str(car.get("_model", "")).upper().startswith(
                self.base_model().upper()
            ):
                return False, "inny model"
            year = int(car.get("_year") or 0)
            if not (self.year_from <= year <= self.year_to):
                return False, f"rocznik {year}"
            if car.get("_odometer_not_actual") and not self.copart.get("accept_not_actual_odometer", True):
                return False, "przebieg niepotwierdzony (Not Actual)"
        if is_iaai(car) and (self.hp_from is not None or self.hp_to is not None):
            # IAAI podaje moc w opisie silnika (albo bierzemy ją z VIN); gdy jej brak - silnik po słowach z sekcji copart
            hp = car.get("_hp") or _vin_hp(car)
            if hp is not None:
                if self.hp_from is not None and hp < self.hp_from:
                    return False, f"moc {hp} KM"
                if self.hp_to is not None and hp > self.hp_to:
                    return False, f"moc {hp} KM"
            else:
                engine_kw = [str(k) for k in self.copart.get("keywords_any") or []]
                if engine_kw and not any(_word_in(k, name) for k in engine_kw):
                    return False, "nieznana moc i brak kodu silnika w nazwie"
                for k in self.copart.get("keywords_exclude") or []:
                    if _word_in(str(k), name):
                        return False, f"wykluczone słowo {k}"
        if is_copart(car) and (self.hp_from is not None or self.hp_to is not None) and _vin_hp(car):
            hp = _vin_hp(car)  # Copart nie podaje mocy - gdy znamy ją z VIN, sprawdzamy dokładnie
            if (self.hp_from is not None and hp < self.hp_from) or (self.hp_to is not None and hp > self.hp_to):
                return False, f"moc {hp} KM (wg VIN)"
        if self.automatic_only and car_transmission(car) == "manual":
            return False, "skrzynia manualna"
        # aukcja już się odbyła (ponad godzinę temu), a źródło jeszcze nie zdjęło auta z listy (np. Copart po sprzedaży)
        past = _seconds_left(car)
        if not is_live(car) and past is not None and past < -PAST_AUCTION_GRACE_S:
            return False, "aukcja już się odbyła"
        if self.max_days_ahead is not None and not is_live(car):
            left = _seconds_left(car)
            if left is None and car.get("_auction_date_confirmed") is False:
                return False, "brak ustalonej daty aukcji"
            if left is not None and left > self.max_days_ahead * 86400:
                return False, f"aukcja za więcej niż {self.max_days_ahead:g} dni"
        odo = car.get("odometer")

        if odo is None or int(odo) >= UNKNOWN_ODOMETER:
            if self.exclude_unknown_odometer:
                return False, "nieznany przebieg"
        else:
            km = int(odo) * KM_PER_MILE
            if self.max_km is not None and km > self.max_km:
                return False, f"przebieg {km:.0f} km"
            if self.min_km is not None and km < self.min_km:
                return False, f"przebieg {km:.0f} km"

        # wersję sprawdzamy w nazwie ogłoszenia, a gdy jej tam nie ma - w wersji odczytanej z VIN
        strict = bool(self.trim_notes)  # wyszukiwania po wersji wyposażenia: niższa wersja w nazwie = odpada
        kw_any = self._kw(car, "keywords_any")
        if kw_any and not _trim_match(kw_any, name, car, strict):
            return False, "brak słowa kluczowego"
        trims = self._kw(car, "trims_any")
        if trims and not _trim_match(trims, name, car, strict):
            return False, "wersja wyposażenia spoza listy"
        for k in self._kw(car, "keywords_exclude"):
            if _word_in(k, name):
                return False, f"wykluczone słowo {k}"

        damage_text = " | ".join(
            str(car.get(f) or "")
            for f in ("primary_damage", "secondary_damage", "loss_type", "sale_document_external")
        ).lower()
        for dmg in self.exclude_damage:
            if dmg.lower() in damage_text:
                return False, f"uszkodzenie: {dmg}"

        if self.start_codes:
            code = _norm_start(car.get("start_code"))
            if code not in {_norm_start(s) for s in self.start_codes}:
                return False, f"stan: {car.get('start_code') or 'nieznany'}"

        seller = f"{car.get('seller_long') or ''} {car.get('seller') or ''}".lower()
        for s in self.exclude_sellers:
            if s.lower() in seller:
                return False, f"sprzedawca: {s}"

        if self.require_export_ok and not export_ok(car, self.copart.get("title_exclude")):
            return False, "dokument bez zielonego znaczka (eksport/rejestracja w PL)"
        return True, ""


def _word_in(word: str, text: str) -> bool:
    if re.search(rf"(?<![A-Za-z0-9]){re.escape(word)}(?![A-Za-z0-9])", text, re.I):
        return True
    # bid.cars ucina długie nazwy ("T8 Recharge Inscrip..."): ucięty koniec traktujemy jako początek słowa
    # kluczowego, jeśli ma co najmniej 4 znaki. Przy kluczach wielowyrazowych fragment musi sięgać ostatniego
    # słowa ("Premium P..." -> "Premium Plus"), bo samo "Premiu..." to równie dobrze zwykłe "Premium".
    need_words = len(word.split())
    for m in re.finditer(r"(?<![A-Za-z0-9])([A-Za-z0-9][A-Za-z0-9 \-/]*?)\s*(?:\.\.\.|…)", text):
        words = m.group(1).split()
        # sprawdzamy coraz dłuższe końcówki uciętego fragmentu ("Inscrip", "Recharge Inscrip", ...)
        for i in range(len(words)):
            tail = " ".join(words[i:])
            if (
                len(tail) >= 4
                and len(words) - i >= need_words
                and len(tail) < len(word)
                and word.lower().startswith(tail.lower())
            ):
                return True
    return False


def car_country(car: dict[str, Any]) -> str:
    """USA albo CA: Copart Kanada i IAAI Kanada to Kanada, bid.cars to USA."""
    if is_iaai(car) or str(car.get("_country") or "").upper() in ("CAN", "CA"):
        return "CA"
    return "USA"


def _sel_match(sel: str, year: int | None, country: str) -> int | None:
    """Dopasowanie klucza opisu wersji ("2018-2020", "2025+", "2021-2022 USA", "CA"); zwraca liczbę
    spełnionych warunków (im więcej, tym dokładniejszy opis) albo None, gdy nie pasuje."""
    score = 0
    for tok in str(sel).split():
        t = tok.upper()
        if t in ("USA", "US", "CA", "CAN"):
            if ("CA" if t in ("CA", "CAN") else "USA") != country:
                return None
        else:
            m = re.fullmatch(r"(\d{4})(?:-(\d{4})|(\+))?", t)
            if not m:
                return None
            lo = int(m.group(1))
            hi = 9999 if m.group(3) else int(m.group(2) or lo)
            if year is None or not (lo <= year <= hi):
                return None
        score += 1
    return score


def _pick_trim_note(note: Any, year: int | None, country: str) -> str | None:
    if not isinstance(note, dict):
        return str(note)
    best = None
    for sel, text in note.items():
        sc = _sel_match(sel, year, country)
        if sc is not None and (best is None or sc > best[0]):
            best = (sc, str(text))
    return best[1] if best else None


def _sel_label(sel: str) -> str:
    return " ".join({"USA": "USA", "US": "USA", "CA": "Kanada", "CAN": "Kanada"}.get(t.upper(), t) for t in str(sel).split())


def is_copart(car: dict[str, Any]) -> bool:
    return str(car.get("_source") or "") in COPART_SITES


def _norm_transmission(v: Any) -> str | None:
    """'Auto', 'AUTOMATIC', 'Automatic OVDR.', 'CVT' -> automatic; 'Std', 'STANDARD', 'Manual' -> manual."""
    t = str(v or "").strip().lower()
    if not t:
        return None
    if t.startswith(("auto", "cvt")) or "automatic" in t:
        return "automatic"
    if t.startswith(("man", "std", "stand")):
        return "manual"
    return None


def car_transmission(car: dict[str, Any]) -> str | None:
    """Skrzynia biegów auta z dowolnego źródła. bid.cars: specs.transmission 0 = automat, 1 = manual."""
    if car.get("_transmission"):
        return _norm_transmission(car["_transmission"])
    spec = (car.get("specs") or {}).get("transmission")
    if spec in (0, "0"):
        return "automatic"
    if spec in (1, "1"):
        return "manual"
    return _norm_transmission(spec) if isinstance(spec, str) else None


VPIC_URL = "https://vpic.nhtsa.dot.gov/api/vehicles/DecodeVinValues/{vin}?format=json&modelyear={year}"
VPIC_KEYS = ("ModelYear", "Make", "Model", "Trim", "Series", "DisplacementL", "EngineCylinders", "EngineHP",
             "FuelTypePrimary", "ElectrificationLevel", "DriveType", "TransmissionStyle", "PlantCountry", "PlantCity",
             "EngineModel", "CurbWeightLB", "AirBagLocFront", "AirBagLocSide", "AirBagLocCurtain", "AirBagLocKnee",
             "LowerBeamHeadlampLightSource")
# systemy, które dekoder oznacza jako "Standard" dla tego VIN
VPIC_SYSTEMS = {
    "AdaptiveCruiseControl": "aktywny tempomat", "CIB": "automatyczne hamowanie awaryjne",
    "PedestrianAutomaticEmergencyBraking": "hamowanie przed pieszymi", "ForwardCollisionWarning": "ostrzeganie o kolizji",
    "BlindSpotMon": "monitor martwego pola", "BlindSpotIntervention": "aktywny asystent martwego pola",
    "LaneDepartureWarning": "ostrzeganie o opuszczeniu pasa", "LaneKeepSystem": "asystent utrzymania pasa",
    "LaneCenteringAssistance": "centrowanie na pasie", "RearCrossTrafficAlert": "ostrzeganie o ruchu przy cofaniu",
    "RearAutomaticEmergencyBraking": "hamowanie przy cofaniu", "ParkAssist": "asystent parkowania",
    "AdaptiveDrivingBeam": "adaptacyjne światła drogowe", "SemiautomaticHeadlampBeamSwitching": "automatyczne światła drogowe",
    "KeylessIgnition": "start bez kluczyka", "CAN_AACN": "automatyczne powiadamianie o wypadku",
}
_VIN_COUNTRY = {"UNITED STATES (USA)": "USA", "CANADA": "Kanada", "MEXICO": "Meksyk", "GERMANY": "Niemcy",
                "BELGIUM": "Belgia", "SWEDEN": "Szwecja", "CHINA": "Chiny", "HUNGARY": "Węgry", "JAPAN": "Japonia",
                "UNITED KINGDOM (UK)": "Wielka Brytania", "AUSTRIA": "Austria", "SOUTH AFRICA": "RPA",
                "SOUTH KOREA": "Korea Płd.", "NETHERLANDS": "Holandia", "ITALY": "Włochy", "SLOVAKIA": "Słowacja"}


def car_year(car: dict[str, Any]) -> int | None:
    if car.get("_year"):
        return int(car["_year"])
    m = re.match(r"\s*(\d{4})\b", str(car.get("name") or ""))
    return int(m.group(1)) if m else None


def decode_vin(car: dict[str, Any], store: "Store | None" = None) -> dict[str, Any] | None:
    """Dekoduje VIN w oficjalnym dekoderze NHTSA (USA): wersja, silnik, moc, napęd, kraj produkcji.

    Działa też z uciętym VIN (Copart / IAAI Kanada pokazują pierwsze 11 znaków). Wynik zapamiętujemy w bazie,
    więc każdy VIN sprawdzamy tylko raz. None, gdy nie ma VIN albo dekoder nie odpowiada."""
    raw = re.sub(r"[^A-Z0-9*]", "", str(car.get("vin") or car.get("_vin") or "").upper())
    if len(raw.replace("*", "")) < 11:
        return None
    vin = raw[:17].ljust(17, "*")
    year = car_year(car) or ""
    key = f"vin_dec2:{vin}:{year}"
    if store is not None:
        cached = store.get(key)
        if cached is not None:
            return json.loads(cached) or None
    try:
        req = urllib.request.Request(VPIC_URL.format(vin=vin, year=year), headers={"User-Agent": "Mozilla/5.0"})
        with urllib.request.urlopen(req, timeout=15) as r:
            res = (json.loads(r.read()).get("Results") or [{}])[0]
    except Exception as err:  # noqa: BLE001 - dekoder niedostępny: spróbujemy przy następnym przebiegu
        log.info("Dekoder VIN %s: %s", vin, err)
        return None
    info = {k: str(res.get(k)).strip() for k in VPIC_KEYS if res.get(k) and str(res.get(k)).strip() not in ("0", "Not Applicable")}
    info["_systems"] = [pl for k, pl in VPIC_SYSTEMS.items() if str(res.get(k) or "").lower() == "standard"]
    if store is not None:
        store.set(key, json.dumps(info))
    return info or None


def has_vin(car: dict[str, Any]) -> bool:
    return len(re.sub(r"[^A-Z0-9]", "", str(car.get("vin") or car.get("_vin") or "").upper())) >= 11


def vin_details(car: dict[str, Any], info: dict[str, Any] | None) -> str:
    """Wiadomość prywatna po kliknięciu 🔢 VIN (HTML)."""
    e = html.escape
    raw = re.sub(r"[^A-Z0-9*]", "", str(car.get("vin") or car.get("_vin") or "").upper())
    full = len(raw) == 17 and "*" not in raw
    lines = [f"🔢 <b>VIN</b> <code>{e(raw)}</code>" + ("" if full else " (sprzedawca pokazuje tylko początek)")]
    if car.get("name"):
        lines.append(f"🚗 {e(str(car['name']))}")
    if not info:
        lines.append("Dekoder VIN (NHTSA) nie odczytał danych - spróbuj później.")
    else:
        make = str(info.get("Make") or "")
        head = " ".join(x for x in (info.get("ModelYear"), make if len(make) <= 3 else make.title(), info.get("Model")) if x)
        trim = " ".join(x for x in (info.get("Trim"), info.get("Series")) if x and x.lower() not in ("suv", "sedan", "coupe"))
        lines.append(f"📋 <b>Wg VIN:</b> {e(head)}" + (f", wersja <b>{e(trim)}</b>" if trim else ""))
        eng = []
        if info.get("DisplacementL"):
            try:
                eng.append(f"{float(info['DisplacementL']):.1f} l")
            except ValueError:
                pass
        if info.get("EngineCylinders"):
            eng.append(f"{info['EngineCylinders']} cyl.")
        if info.get("EngineHP"):
            try:
                eng.append(f"{round(float(info['EngineHP']))} KM")
            except ValueError:
                pass
        fuel = {"gasoline": "benzyna", "diesel": "diesel", "electric": "elektryczny"}.get(
            str(info.get("FuelTypePrimary") or "").lower(), info.get("FuelTypePrimary"))
        if fuel:
            eng.append(str(fuel))
        if eng:
            lines.append(f"⚙️ <b>Silnik:</b> {e(', '.join(eng))}"
                         + (f" (kod {e(info['EngineModel'])})" if info.get("EngineModel") else ""))
        summ = vin_summary({k: info.get(k) for k in ("DriveType", "ElectrificationLevel")})
        if summ:
            lines.append(f"🛞 <b>Napęd / hybryda:</b> {e(summ)}")
        if info.get("TransmissionStyle"):
            tr = {"automatic": "automatyczna", "manual": "manualna"}.get(info["TransmissionStyle"].lower(), info["TransmissionStyle"])
            lines.append(f"🕹 <b>Skrzynia:</b> {e(tr)}")
        if info.get("CurbWeightLB"):
            try:
                lines.append(f"⚖️ <b>Masa własna:</b> ok. {round(float(info['CurbWeightLB']) * 0.4536):,} kg".replace(",", " "))
            except ValueError:
                pass
        bags = [n for k, n in (("AirBagLocFront", "przednie"), ("AirBagLocSide", "boczne"),
                               ("AirBagLocCurtain", "kurtyny"), ("AirBagLocKnee", "kolanowa")) if info.get(k)]
        if bags:
            lines.append(f"🎈 <b>Poduszki:</b> {', '.join(bags)}")
        if info.get("LowerBeamHeadlampLightSource"):
            lines.append(f"💡 <b>Reflektory:</b> {e(info['LowerBeamHeadlampLightSource'])}")
        if info.get("_systems"):
            lines.append(f"🛡 <b>Systemy w standardzie:</b> {e(', '.join(info['_systems']))}")
        if info.get("PlantCountry"):
            c = str(info["PlantCountry"]).upper()
            city = f" ({str(info['PlantCity']).title()})" if info.get("PlantCity") else ""
            lines.append(f"🏭 <b>Produkcja:</b> {e(_VIN_COUNTRY.get(c, c.title()) + city)}")
    if full:
        lines.append(f'🔗 <a href="https://www.nhtsa.gov/recalls?vin={raw}">Akcje serwisowe (NHTSA)</a>')
    lines.append("<i>Źródło: oficjalny dekoder VIN NHTSA (USA). Wyposażenie dodatkowe (pakiety) nie jest zapisane w VIN.</i>")
    return "\n".join(lines)


def vin_summary(info: dict[str, Any] | None) -> str:
    """'Ultra Dark · 2.0 247 KM · 4x4 · miękka hybryda · prod. Belgia'"""
    if not info:
        return ""
    parts = []
    trim = " ".join(x for x in (info.get("Trim"), info.get("Series")) if x and x.lower() not in ("suv", "sedan"))
    if trim:
        parts.append(trim)
    eng = ""
    if info.get("DisplacementL"):
        try:
            eng = f"{float(info['DisplacementL']):.1f}"
        except ValueError:
            eng = str(info["DisplacementL"])
    if info.get("EngineHP"):
        try:
            eng += f" {round(float(info['EngineHP']))} KM"
        except ValueError:
            pass
    if eng.strip():
        parts.append(eng.strip())
    drive = str(info.get("DriveType") or "")
    if drive:
        d = drive.upper()
        parts.append("4x4" if d.startswith(("AWD", "4WD", "4X4")) else "przód" if d.startswith("FWD") else
                     "tył" if d.startswith("RWD") else drive)
    el = str(info.get("ElectrificationLevel") or "")
    if el:
        e = el.upper()
        parts.append("miękka hybryda" if "MILD" in e else "hybryda plug-in" if "PHEV" in e or "PLUG" in e else
                     "elektryczny" if "BEV" in e else "hybryda" if "HEV" in e else el)
    elif str(info.get("FuelTypePrimary") or "").lower() == "diesel":
        parts.append("diesel")
    if info.get("PlantCountry"):
        c = str(info["PlantCountry"]).upper()
        parts.append("prod. " + _VIN_COUNTRY.get(c, c.title()))
    return " · ".join(parts)


def _vin_hp(car: dict[str, Any]) -> int | None:
    try:
        return round(float((car.get("_vin_info") or {}).get("EngineHP")))
    except (TypeError, ValueError):
        return None


def _unambiguous_trims(text: str, keywords: list[str]) -> str:
    """Usuwa niepewne listy wersji typu "Premium/Premium Plus/Prestige" (dekoder VIN, IAAI) - taki fragment
    zostaje tylko wtedy, gdy KAŻDA z wymienionych wersji pasuje do filtra. Dzięki temu zwykła Premium nie
    przechodzi jako Premium Plus tylko dlatego, że VIN nie rozróżnia wersji."""
    text = re.sub(r"\bw/\s*", "with ", text, flags=re.I)  # "w/ Tech" to nie lista wersji
    out = []
    for chunk in re.split(r"[,;()|]", text):
        if "/" in chunk:
            alts = [a for a in chunk.split("/") if a.strip()]
            if not (alts and all(any(_word_in(k, a) for k in keywords) for a in alts)):
                continue
        out.append(chunk)
    return " ".join(out)


def _trim_match(keywords: list[str], name: str, car: dict[str, Any], strict: bool = False) -> bool:
    """Czy wersja pasuje: najpierw nazwa ogłoszenia, a gdy jej tam nie ma - wersja odczytana z VIN.
    strict: gdy nazwa wprost podaje niższą wersję (np. "Premium" przy filtrze "Premium Plus"), VIN jej nie
    nadpisuje. Z VIN liczy się tylko jednoznaczna wersja - lista kilku możliwych ("quattro Premium, quattro
    Premium Plus") przechodzi tylko wtedy, gdy każda z nich pasuje do filtra."""
    if any(_word_in(k, _unambiguous_trims(name, keywords)) for k in keywords):
        return True
    if strict:
        lower = {k.split()[0] for k in keywords if len(k.split()) > 1}
        if any(_word_in(w, name) for w in lower):
            return False
    info = car.get("_vin_info") or {}
    for fld in ("Trim", "Series"):
        val = re.sub(r"\bw/\s*", "with ", str(info.get(fld) or ""), flags=re.I)
        alts = [a for a in re.split(r"[,/]", val) if a.strip()]
        if alts and all(any(_word_in(k, a) for k in keywords) for a in alts):
            return True
    return False


def _vin_trim_text(car: dict[str, Any]) -> str:
    info = car.get("_vin_info") or {}
    return f"{info.get('Trim') or ''} {info.get('Series') or ''}".strip()


def full_vin(car: dict[str, Any]) -> str | None:
    """Pełny VIN (17 znaków, bez gwiazdek). Copart / IAAI Kanada pokazują tylko początek - wtedy None."""
    vin = str(car.get("vin") or car.get("_vin") or "").strip().upper()
    return vin if len(vin) == 17 and "*" not in vin else None


def is_iaai(car: dict[str, Any]) -> bool:
    return str(car.get("_source") or "") == "iaai_ca"


def is_live(car: dict[str, Any]) -> bool:
    return str(car.get("search_status") or "").lower() == "live"


def _seconds_left(car: dict[str, Any]) -> float | None:
    try:
        return float(car.get("time_left"))
    except (TypeError, ValueError):
        return None


def _norm_start(v: Any) -> str:
    """'Run / Drive', 'Run and Drive', 'run-drive' -> 'rundrive'."""
    s = re.sub(r"[^a-z]", "", str(v or "").lower())
    return s.replace("and", "")


def export_ok(car: dict[str, Any], ca_title_exclude: list[str] | None = None) -> bool:
    """Ta sama reguła co zielony znaczek na bid.cars ("Możliwość eksportu / Możliwa rejestracja w Polsce").

    Wszystko inne (Certificate of Destruction, Scrap, Junk, Parts only, bonded/flood itp.) to "czerwony" dokument.
    Dla Copart: tytuł nie może zawierać żadnego z CA_TITLE_RED (Kanada) / US_TITLE_RED (USA).
    """
    if is_iaai(car) and car.get("_parts_only"):
        return False
    if is_copart(car) or is_iaai(car):
        title = str(car.get("sale_document_external") or "").upper()
        default = CA_TITLE_RED if car.get("_country") == "CAN" else US_TITLE_RED
        red = [str(x).upper() for x in (ca_title_exclude if ca_title_exclude is not None else default)]
        return bool(title) and not any(r in title for r in red)
    try:
        status = int(car.get("sale_document_external_status"))
    except (TypeError, ValueError):
        return False
    if status != 1:
        return False
    doc = str(car.get("sale_document_external") or "")
    if "907" in doc:  # nowojorskie MV-907A tylko z odpowiednim statusem tytułu
        return str(car.get("title_has_lien")) == "9"
    return True


DEFAULT_WELCOME = (
    "👋 Cześć {name}! Witamy w grupie {group} z ofertami aut z aukcji w USA i Kanadzie.\n"
    "Oferty są w wątkach modeli (tylko do odczytu), rozmawiamy w 💬 Czat.\n"
    "Zanim dołączysz, przeczytaj regulamin poniżej i kliknij „Akceptuję”."
)
SHIP_RULES_LINE = (
    "🚢 <b>Śledzenie statku z autem</b> – napisz do bota na priv <code>/ship</code> i nazwę statku albo numer IMO: "
    "bot pokaże, gdzie płynie Twój samochód (pozycja na mapie, port docelowy, ETA i ile dni zostało), a po kliknięciu "
    "🔔 Śledź sam powiadomi o opóźnieniu i dopłynięciu."
)

DEFAULT_RULES = (
    "📜 Regulamin\n\n"
    "⏰ <b>NAJWAŻNIEJSZE: bot działa całą dobę, 7 dni w tygodniu.</b>\n"
    "Co ok. 3 godziny sprawdza rynek (bid.cars – całe USA, Copart i IAAI Kanada) "
    "i aktualizuje grupę: dodaje nowe oferty, odświeża ceny i usuwa zakończone aukcje.\n"
    "❤️ <b>Wyślij mi</b> – może kliknąć każdy: bot wyśle ofertę do Ciebie na prywatny czat "
    "(za pierwszym razem kliknij Start u bota).\n"
    "🙈 <b>Nie interesuje</b> – tylko dla administratorów (ukrywa ofertę wszystkim).\n"
    "Przyciski działają od razu, o każdej porze.\n"
    "🔢 <b>VIN</b> – przycisk pod ofertą: bot wyśle Ci na priv dane odczytane z VIN (oficjalny dekoder NHTSA): "
    "dokładną wersję, silnik, moc, napęd i kraj produkcji.\n"
    "⚡ <b>Szybkie strzały</b> – osobny wątek z nowymi ofertami, których aukcja jest za mniej niż dobę.\n"
    "🧾 <b>Każda oferta ma informację o wersji</b> – co zawiera dana wersja wyposażenia albo silnik. Na górze "
    "każdego wątku jest przypięta wiadomość: jakie parametry ma filtr i co ma która wersja.\n"
    "🔕 <b>Polecam wyciszyć powiadomienia</b> – ofert jest bardzo dużo. Wycisz całą grupę albo tylko wątki, "
    "które Cię nie interesują (przytrzymaj wątek → Wycisz), i zostaw włączone te, które chcesz śledzić.\n\n"
    "1. Oferty publikuje tylko bot - w wątkach z autami nie piszemy.\n"
    "2. Rozmowy i pytania: wątek 💬 Czat.\n"
    "3. Bez spamu, reklam, linków do innych grup i obrażania innych.\n"
    "4. Linki do aukcji są informacyjne - decyzje o zakupie podejmujesz sam.\n"
    "5. Admin może usunąć wiadomość lub osobę łamiącą regulamin."
)


@dataclass
class CommunityConfig:
    enabled: bool = True
    rules_topic: str = "📜 Regulamin"
    chat_topic: str = "💬 Czat"
    rules_in_general: bool = True  # regulamin w temacie General (zawsze pierwszy na liście), nazwa = rules_topic
    read_only_car_topics: bool = True
    hide_button_admin_only: bool = True
    join_fallback: str = "leave"
    join_reject_after_hours: float = 0
    welcome: str = DEFAULT_WELCOME
    rules: str = DEFAULT_RULES


@dataclass
class Config:
    searches: list[Search]
    interval_minutes: float = 15
    headless: bool = True
    browser_channel: str | None = None
    telegram_token: str = ""
    telegram_chat_id: str = ""
    notify_on_first_run: bool = False
    data_dir: Path = Path("data")
    add_to_watchlist: bool = False
    challenge_wait_minutes: float = 10
    telegram_topics: bool = True
    telegram_buttons: bool = True
    telegram_watch_button: bool = True
    # kursy walut NBP w osobnym wątku
    rates_enabled: bool = False
    rates_currencies: list[str] = field(default_factory=lambda: ["USD", "CAD"])
    rates_topic: str = "💱 Kursy walut"
    rates_chat_id: str | None = None
    community: CommunityConfig = field(default_factory=CommunityConfig)
    quick_enabled: bool = True  # wątek "⚡ Szybkie strzały": nowe oferty z aukcją za mniej niż quick_hours
    quick_hours: float = 24
    ships_api_key: str = ""  # klucz aisstream.io (AISSTREAM_API_KEY w .env) - śledzenie statków /ship
    ships_enabled: bool = True
    ships_daily_hour: int = 9
    ships_max_per_user: int = 10
    periodic_minutes: float = 10  # co ile minut zadania okresowe (kursy NBP, statki) między pełnymi przebiegami

    def watchlist_for(self, search: Search) -> bool:
        return self.add_to_watchlist if search.add_to_watchlist is None else bool(search.add_to_watchlist)


def _default_browser_channel() -> str | None:
    return "chrome" if sys.platform == "darwin" or sys.platform.startswith("linux") else None


def _env_optional_str(name: str, default: str | None) -> str | None:
    if name in os.environ:
        val = os.environ[name].strip()
        return val or None
    return default


def load_config(path: Path) -> Config:
    raw = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
    searches = [Search.from_dict(s) for s in raw.get("searches") or []]
    if not searches:
        raise SystemExit(f"Brak wyszukiwań (searches) w {path}")
    names = [s.name for s in searches]
    if len(set(names)) != len(names):
        raise SystemExit("Nazwy wyszukiwań (name) muszą być unikalne")
    tg = raw.get("telegram") or {}
    raw_channel = raw.get("browser_channel")
    default_channel = (str(raw_channel).strip() or None) if raw_channel is not None else _default_browser_channel()
    comm = raw.get("community") or {}
    join_fallback = str(comm.get("join_fallback") or "leave").strip().lower()
    if join_fallback not in ("approve", "leave"):
        raise ValueError(f"community.join_fallback musi być 'approve' albo 'leave', nie {join_fallback!r}")
    community = CommunityConfig(
        enabled=bool(comm.get("enabled", True)),
        rules_topic=str(comm.get("rules_topic") or "📜 Regulamin"),
        chat_topic=str(comm.get("chat_topic") or "💬 Czat"),
        rules_in_general=bool(comm.get("rules_in_general", True)),
        read_only_car_topics=bool(comm.get("read_only_car_topics", True)),
        hide_button_admin_only=bool(comm.get("hide_button_admin_only", True)),
        join_fallback=join_fallback,
        join_reject_after_hours=float(comm.get("join_reject_after_hours", 0)),
        welcome=str(comm.get("welcome") or DEFAULT_WELCOME).rstrip(),
        rules=str(comm.get("rules") or DEFAULT_RULES).rstrip(),
    )
    return Config(
        searches=searches,
        interval_minutes=float(raw.get("interval_minutes", 15)),
        headless=_env_bool("HEADLESS", raw.get("headless", True)),
        browser_channel=_env_optional_str("BROWSER_CHANNEL", default_channel),
        telegram_token=os.environ.get("TELEGRAM_BOT_TOKEN") or str(tg.get("bot_token") or ""),
        telegram_chat_id=os.environ.get("TELEGRAM_CHAT_ID") or str(tg.get("chat_id") or ""),
        notify_on_first_run=bool(raw.get("notify_on_first_run", False)),
        data_dir=Path(os.environ.get("DATA_DIR") or raw.get("data_dir") or "data"),
        add_to_watchlist=bool(raw.get("add_to_watchlist", False)),
        challenge_wait_minutes=float(raw.get("challenge_wait_minutes", 10)),
        telegram_topics=bool(tg.get("topics", True)),
        telegram_buttons=bool(tg.get("buttons", True)),
        telegram_watch_button=bool(tg.get("watch_button", True)),
        rates_enabled=bool((raw.get("rates") or {}).get("enabled", False)),
        ships_api_key=os.environ.get("AISSTREAM_API_KEY") or str((raw.get("ships") or {}).get("api_key") or ""),
        ships_enabled=bool((raw.get("ships") or {}).get("enabled", True)),
        ships_daily_hour=int((raw.get("ships") or {}).get("daily_hour", 9)),
        ships_max_per_user=int((raw.get("ships") or {}).get("max_per_user", 10)),
        rates_currencies=[str(c).upper() for c in (raw.get("rates") or {}).get("currencies") or ["USD", "CAD"]],
        rates_topic=str((raw.get("rates") or {}).get("topic") or "💱 Kursy walut"),
        rates_chat_id=(str((raw.get("rates") or {}).get("chat_id") or "").strip() or None),
        community=community,
        periodic_minutes=float(raw.get("periodic_minutes", 10)),
        quick_enabled=bool((raw.get("quick") or {}).get("enabled", True)),
        quick_hours=float((raw.get("quick") or {}).get("hours", 24)),
    )


def _env_bool(name: str, default: Any) -> bool:
    v = os.environ.get(name)
    if v is None:
        return bool(default)
    return v.strip().lower() in ("1", "true", "yes", "tak")


def load_dotenv(path: Path = Path(".env")) -> None:
    if not path.exists():
        return
    for line in path.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        k, v = line.split("=", 1)
        os.environ.setdefault(k.strip(), v.strip().strip('"').strip("'"))


# --------------------------------------------------------------------------- storage


class Store:
    def __init__(self, path: Path):
        path.parent.mkdir(parents=True, exist_ok=True)
        self.db = sqlite3.connect(path)
        self.db.executescript(
            """
            CREATE TABLE IF NOT EXISTS seen (
                search TEXT NOT NULL,
                lot TEXT NOT NULL,
                name TEXT,
                first_seen INTEGER NOT NULL,
                PRIMARY KEY (search, lot)
            );
            CREATE TABLE IF NOT EXISTS seeded (search TEXT PRIMARY KEY, at INTEGER NOT NULL);
            CREATE TABLE IF NOT EXISTS kv (k TEXT PRIMARY KEY, v TEXT);
            CREATE TABLE IF NOT EXISTS watchlisted (lot TEXT PRIMARY KEY, at INTEGER NOT NULL);
            CREATE TABLE IF NOT EXISTS posts (
                search TEXT NOT NULL,
                lot TEXT NOT NULL,
                source TEXT NOT NULL,
                chat TEXT NOT NULL,
                message_id INTEGER NOT NULL,
                kind TEXT NOT NULL,
                key TEXT,
                end_ts REAL,
                last_seen REAL NOT NULL,
                PRIMARY KEY (search, lot)
            );
            """
        )
        cols = [r[1] for r in self.db.execute("PRAGMA table_info(posts)").fetchall()]
        if "sent_ts" not in cols:  # kiedy wysłano wiadomość (do odświeżania przed limitem 48 h na usuwanie)
            self.db.execute("ALTER TABLE posts ADD COLUMN sent_ts REAL")
            self.db.commit()

    def is_watchlisted(self, lot: str) -> bool:
        return self.db.execute("SELECT 1 FROM watchlisted WHERE lot=?", (lot,)).fetchone() is not None

    def mark_watchlisted(self, lot: str) -> None:
        self.db.execute("INSERT OR IGNORE INTO watchlisted VALUES (?,?)", (lot, int(time.time())))
        self.db.commit()

    def unmark_watchlisted(self, lot: str) -> None:
        self.db.execute("DELETE FROM watchlisted WHERE lot=?", (lot,))
        self.db.commit()

    def is_seen(self, search: str, lot: str) -> bool:
        return self.db.execute("SELECT 1 FROM seen WHERE search=? AND lot=?", (search, lot)).fetchone() is not None

    def mark_seen(self, search: str, lot: str, name: str) -> None:
        self.db.execute(
            "INSERT OR IGNORE INTO seen VALUES (?,?,?,?)", (search, lot, name, int(time.time()))
        )
        self.db.commit()

    def is_seeded(self, search: str) -> bool:
        return self.db.execute("SELECT 1 FROM seeded WHERE search=?", (search,)).fetchone() is not None

    def mark_seeded(self, search: str) -> None:
        self.db.execute("INSERT OR REPLACE INTO seeded VALUES (?,?)", (search, int(time.time())))
        self.db.commit()

    def get(self, k: str) -> str | None:
        row = self.db.execute("SELECT v FROM kv WHERE k=?", (k,)).fetchone()
        return row[0] if row else None

    def set(self, k: str, v: str) -> None:
        self.db.execute("INSERT OR REPLACE INTO kv VALUES (?,?)", (k, v))
        self.db.commit()

    def list_prefix(self, prefix: str) -> list[tuple[str, str]]:
        return self.db.execute("SELECT k, v FROM kv WHERE k LIKE ?", (f"{prefix}%",)).fetchall()

    # --- wysłane oferty (do cichego odświeżania i usuwania po zakończeniu aukcji)
    _POST_COLS = ("search", "lot", "source", "chat", "message_id", "kind", "key", "end_ts", "last_seen", "sent_ts")

    def save_post(self, **post: Any) -> None:
        self.db.execute(
            "INSERT OR REPLACE INTO posts VALUES (?,?,?,?,?,?,?,?,?,?)", tuple(post.get(c) for c in self._POST_COLS)
        )
        self.db.commit()

    def get_post(self, search: str, lot: str) -> dict[str, Any] | None:
        row = self.db.execute("SELECT * FROM posts WHERE search=? AND lot=?", (search, lot)).fetchone()
        return dict(zip(self._POST_COLS, row)) if row else None

    def all_posts(self) -> list[dict[str, Any]]:
        return [dict(zip(self._POST_COLS, r)) for r in self.db.execute("SELECT * FROM posts").fetchall()]

    def drop_post(self, search: str, lot: str) -> None:
        self.db.execute("DELETE FROM posts WHERE search=? AND lot=?", (search, lot))
        self.db.commit()

    def drop_posts_for_lot(self, lot: str) -> None:
        self.db.execute("DELETE FROM posts WHERE lot=?", (lot,))
        self.db.commit()


# --------------------------------------------------------------------------- fetching


class BlockedError(RuntimeError):
    """bid.cars (Cloudflare) nie zwrócił danych - zwykle strona weryfikacji."""


class NotLoggedInError(RuntimeError):
    """bid.cars nie widzi zalogowanego konta w profilu przeglądarki bota."""


def _launch_browser_context(
    pw: Any,
    profile_dir: Path,
    *,
    headless: bool,
    channel: str | None = None,
) -> Any:
    """Uruchamia trwały kontekst przeglądarki z wyłączonymi podstawowymi sygnaturami automatyzacji."""
    profile_dir.mkdir(parents=True, exist_ok=True)
    args = ["--disable-blink-features=AutomationControlled"]
    kwargs: dict[str, Any] = {
        "headless": headless,
        "locale": "pl-PL",
        "args": args,
        "ignore_default_args": ["--enable-automation"],
    }
    if channel:
        kwargs["channel"] = channel
    if headless:
        kwargs["viewport"] = {"width": 1366, "height": 768}
    else:
        # w trybie widocznym (GNOME) okno zachowuje się jak standardowe okno systemowe
        args.append("--window-size=1366,768")
        kwargs["no_viewport"] = True
    return pw.chromium.launch_persistent_context(str(profile_dir), **kwargs)


class BrowserFetcher:
    """Pobiera JSON z wyszukiwarki bid.cars przez przeglądarkę Chrome/Chromium (Playwright).

    Najpierw otwiera stronę wyników, a potem wywołuje to samo API, które wywołuje strona.
    Profil przeglądarki (cookies, zalogowana sesja) jest trzymany w data/browser-profile.

    Weryfikacji Cloudflare skrypt NIE przechodzi sam. W trybie z oknem (HEADLESS=false) wywołuje
    `on_challenge`, czyli wysyła powiadomienie, i czeka, aż człowiek kliknie weryfikację w oknie.
    """

    def __init__(
        self,
        profile_dir: Path,
        headless: bool = True,
        browser_channel: str | None = None,
        on_challenge: Any = None,
        challenge_wait_s: float = 600,
    ):
        self.profile_dir = profile_dir
        self.headless = headless
        self.browser_channel = browser_channel
        self.on_challenge = on_challenge
        self.challenge_wait_s = challenge_wait_s
        self._pw = None
        self._ctx = None
        self._page = None
        self._copart: dict[str, Any] = {}

    def __enter__(self) -> "BrowserFetcher":
        from playwright.sync_api import sync_playwright

        self._pw = sync_playwright().start()
        self._ctx = _launch_browser_context(
            self._pw,
            self.profile_dir,
            headless=self.headless,
            channel=self.browser_channel,
        )
        self._page = self._ctx.pages[0] if self._ctx.pages else self._ctx.new_page()
        return self

    def __exit__(self, *exc: Any) -> None:
        try:
            if self._ctx:
                self._ctx.close()
        finally:
            if self._pw:
                self._pw.stop()

    def open(self, url: str) -> None:
        page = self._page
        page.goto(url, wait_until="domcontentloaded", timeout=60_000)
        # strona weryfikacji przeładowuje się sama po kilku sekundach, jeśli przeglądarka przejdzie
        if not self._is_challenge():
            return
        wait_s = random.uniform(4.0, 7.0)
        log.info("Wykryto ekran weryfikacji Cloudflare - czekam %.1f s na automatyczne rozwiązanie", wait_s)
        page.wait_for_timeout(int(wait_s * 1000))
        for _ in range(15):
            if not self._is_challenge():
                return
            page.wait_for_timeout(1000)
        if self.headless or not self.on_challenge:
            raise BlockedError("bid.cars pokazuje stronę weryfikacji Cloudflare zamiast wyników")
        # okno jest widoczne na pulpicie: prosimy człowieka o kliknięcie i czekamy
        log.warning("Cloudflare prosi o weryfikację - czekam do %.0f min na kliknięcie", self.challenge_wait_s / 60)
        self.on_challenge()
        deadline = time.time() + self.challenge_wait_s
        while time.time() < deadline:
            page.wait_for_timeout(3000)
            if not self._is_challenge():
                log.info("Weryfikacja przeszła, kontynuuję")
                return
        raise BlockedError("nikt nie kliknął weryfikacji Cloudflare w oknie przeglądarki")

    def _is_challenge(self) -> bool:
        try:
            content = self._page.content()
            title = self._page.title().strip().lower()
        except Exception:  # noqa: BLE001 - strona w trakcie przeładowania
            return True
        # tytuł strony weryfikacji zależy od języka przeglądarki ("Just a moment...", "Cierpliwości...")
        if title.startswith(("just a moment", "cierpliwości", "attention required")):
            return True
        return "challenges.cloudflare.com" in content or "_cf_chl_opt" in content

    def get_json(self, url: str, retry: bool = True) -> dict[str, Any]:
        res = self._page.evaluate(
            """async (url) => {
                const r = await fetch(url, {headers: {'x-requested-with': 'XMLHttpRequest'}});
                return {status: r.status, body: await r.text()};
            }""",
            url,
        )
        try:
            return json.loads(res["body"])
        except ValueError:
            if retry:  # chwilowo strona zamiast danych (np. odświeżenie Cloudflare) - raz otwieramy stronę od nowa
                log.info("bid.cars: HTTP %s zamiast JSON - otwieram stronę od nowa i ponawiam", res["status"])
                self._page.wait_for_timeout(20_000)
                self.open(f"{BASE}/pl/")
                return self.get_json(url, retry=False)
            raise BlockedError(f"bid.cars: API zwróciło HTTP {res['status']} zamiast danych") from None

    def copart_lots(
        self, source: str, query: str, max_pages: int = 15, filters: dict[str, list[str]] | None = None
    ) -> list[dict[str, Any]]:
        """Wyniki wyszukiwarki Copart (to samo API i sortowanie, którego używa strona copart.com / .ca)."""
        base = COPART_SITES[source]
        page = self._copart.get(source)
        if page is None:
            page = self._copart[source] = self._ctx.new_page()
            _goto_retry(page, f"{base}/")
            page.wait_for_timeout(2000)
        lots: list[dict[str, Any]] = []
        for page_no in range(max_pages):
            res = _evaluate_retry(
                page,
                f"{base}/",
                """async ([query, page, sort, filter]) => {
                    const r = await fetch('/public/lots/search-results', {
                        method: 'POST',
                        headers: {'content-type': 'application/json', 'x-requested-with': 'XMLHttpRequest'},
                        body: JSON.stringify({query: [query], filter: filter, sort: sort, defaultSort: true,
                                              page: page, size: 100, start: page * 100,
                                              watchListOnly: false, freeFormSearch: true}),
                    });
                    return {status: r.status, body: await r.text()};
                }""",
                [query, page_no, COPART_SORT, filters or {}],
            )
            try:
                results = json.loads(res["body"])["data"]["results"]
            except (ValueError, KeyError, TypeError):
                raise BlockedError(f"{SOURCE_LABEL[source]} zwrócił HTTP {res['status']} zamiast wyników") from None
            content = results.get("content") or []
            lots.extend(content)
            if not content or len(lots) >= int(results.get("totalElements") or 0):
                break
            time.sleep(1.5)  # nie zasypujemy serwera zapytaniami
        return lots

    def iaai_ca_lots(self, keyword: str, max_pages: int = 10) -> list[dict[str, Any]]:
        """Wyniki wyszukiwarki ca.iaai.com (to samo zapytanie, które wysyła strona przy szukaniu po słowie)."""
        page = self._copart.get("iaai_ca")
        if page is None:
            page = self._copart["iaai_ca"] = self._ctx.new_page()
            _goto_retry(page, f"{IAAI_CA}/Search/?keyword={urllib.parse.quote(keyword)}")
            page.wait_for_timeout(3000)
        lots: list[dict[str, Any]] = []
        for page_no in range(1, max_pages + 1):
            body = urllib.parse.urlencode({**IAAI_SEARCH_FORM, "Keyword": keyword, "RunlistPageIndex": page_no})
            res = _evaluate_retry(
                page,
                f"{IAAI_CA}/Search/?keyword={urllib.parse.quote(keyword)}",
                """async (body) => {
                    const r = await fetch('/Search/GetSearchResult/', {
                        method: 'POST',
                        headers: {'content-type': 'application/x-www-form-urlencoded; charset=UTF-8',
                                  'x-requested-with': 'XMLHttpRequest'},
                        body: body,
                    });
                    return {status: r.status, body: await r.text()};
                }""",
                body,
            )
            try:
                run = json.loads(res["body"])["RunList"] or []
            except (ValueError, KeyError, TypeError):
                raise BlockedError(f"IAAI Kanada zwrócił HTTP {res['status']} zamiast wyników") from None
            lots.extend(run)
            if len(run) < 100:
                break
            time.sleep(1.5)
        return lots

    def copart_ca_lots(self, query: str, max_pages: int = 15) -> list[dict[str, Any]]:
        return self.copart_lots("copart_ca", query, max_pages)

    def add_to_watchlist(self, lot: str) -> None:
        self.set_watchlist(lot, True)

    def set_watchlist(self, lot: str, add: bool) -> None:
        """To samo co przycisk "Obserwuj"/"Obserwowane" na stronie auta (wymaga zalogowanego konta)."""
        res = self._page.evaluate(
            """async ([lot, action]) => {
                const r = await fetch('/app/lot/' + encodeURIComponent(lot) + '/watchlist', {
                    method: 'POST',
                    headers: {
                        'x-requested-with': 'XMLHttpRequest',
                        'content-type': 'application/x-www-form-urlencoded; charset=UTF-8',
                    },
                    body: 'watchlist=' + action,
                });
                return {status: r.status, body: await r.text()};
            }""",
            [lot, "add" if add else "remove"],
        )
        try:
            data = json.loads(res["body"])
        except ValueError:
            raise BlockedError(f"Obserwowane: HTTP {res['status']} zamiast JSON") from None
        if data.get("ok"):
            return
        err = str(data.get("error") or data)
        if "zalogowany" in err.lower() or "logged" in err.lower():
            raise NotLoggedInError(err)
        raise RuntimeError(f"bid.cars nie zmienił Obserwowanych dla {lot}: {err}")


def _goto_retry(page: Any, url: str, tries: int = 3) -> None:
    """page.goto z ponawianiem: chwilowe błędy sieci serwera (np. net::ERR_NETWORK_CHANGED) zwykle mijają po chwili."""
    for attempt in range(tries):
        try:
            page.goto(url, wait_until="domcontentloaded", timeout=60_000)
            return
        except Exception as err:  # noqa: BLE001
            if attempt == tries - 1:
                raise
            log.info("Otwieranie %s: %s - ponawiam za %d s", url[:60], str(err).splitlines()[0][:80], 10 * (attempt + 1))
            page.wait_for_timeout(10_000 * (attempt + 1))


def _evaluate_retry(page: Any, reload_url: str, js: str, arg: Any, tries: int = 4) -> Any:
    """page.evaluate z ponawianiem: gdy serwis zerwie połączenie ("Failed to fetch"), odczekujemy, odświeżamy
    stronę i próbujemy jeszcze raz (adresy z serwerowni bywają chwilowo przyhamowywane). Gdy strona sama się
    przeładuje w trakcie zapytania ("Execution context was destroyed"), czekamy, aż się wczyta, i ponawiamy."""
    nav_retries = 0
    attempt = 0
    while True:
        try:
            return page.evaluate(js, arg)
        except Exception as err:  # noqa: BLE001
            msg = str(err)
            if ("context was destroyed" in msg or "navigat" in msg.lower()) and nav_retries < 3:
                nav_retries += 1  # strona przeładowała się sama - nie liczymy tego jako nieudanej próby
                log.info("Strona przeładowała się w trakcie zapytania - czekam, aż się wczyta")
                try:
                    page.wait_for_load_state("load", timeout=30_000)
                except Exception:  # noqa: BLE001
                    pass
                page.wait_for_timeout(3000)
                continue
            attempt += 1
            if attempt >= tries:
                raise
            wait_s = 15 * 2 ** (attempt - 1)  # 15, 30, 60 s
            log.info("Zerwane połączenie (%s) - ponawiam za %d s", msg.splitlines()[0][:80], wait_s)
            page.wait_for_timeout(wait_s * 1000)
            try:
                page.goto(reload_url, wait_until="load", timeout=60_000)
                page.wait_for_timeout(3000)
            except Exception:  # noqa: BLE001 - spróbujemy samo zapytanie
                pass


def _has_cf_clearance(ctx: Any) -> bool:
    try:
        return any(c.get("name") == "cf_clearance" for c in ctx.cookies(BASE))
    except Exception:  # noqa: BLE001
        return False


CHALLENGE_JS = """() => /Cierpliwości|Just a moment|Ensuring your connection|security check/i
    .test(document.title + ' ' + (document.body ? document.body.innerText.slice(0, 300) : ''))"""


def interactive_verify(profile_dir: Path, data_dir: Path, url: str, browser_channel: str | None = None) -> int:
    """Dowolna strona w oknie bota: weryfikację (Cloudflare itp.) klikasz sam, potwierdzenie zostaje w profilu bota,
    a strona zapisuje się do data/verify-sample.html (do przygotowania odczytu nowego źródła)."""
    from playwright.sync_api import sync_playwright

    print(f"Otwieram {url} w oknie bota. Jeśli pojawi się 'Potwierdź, że jesteś człowiekiem', kliknij pole.")
    print("Czekam do 10 minut; okno zamknie się samo, gdy strona się otworzy.")
    with sync_playwright() as pw:
        ctx = _launch_browser_context(pw, profile_dir, headless=False, channel=browser_channel)
        page = ctx.pages[0] if ctx.pages else ctx.new_page()
        page.goto(url, wait_until="domcontentloaded", timeout=60_000)
        deadline = time.time() + 600
        while time.time() < deadline:
            try:
                if not page.evaluate(CHALLENGE_JS) and page.evaluate("() => document.body.innerText.length > 500"):
                    page.wait_for_timeout(5000)  # niech dociągną się wyniki
                    out = data_dir / "verify-sample.html"
                    out.write_text(page.content(), encoding="utf-8")
                    ctx.close()
                    print(f"Strona otwarta i zapisana: {out}")
                    return 0
            except Exception:  # noqa: BLE001 - przeładowanie po weryfikacji albo zamknięte okno
                if page.is_closed():
                    break
            time.sleep(2)
        try:
            ctx.close()
        except Exception:  # noqa: BLE001
            pass
    print("Nie udało się otworzyć strony (weryfikacja nie przeszła albo okno zamknięte).")
    return 1


def interactive_login(profile_dir: Path, browser_channel: str | None = None) -> int:
    """Otwiera okno bid.cars w profilu bota. Rozwiąż Cloudflare i (opcjonalnie) zaloguj się; sesja zostaje w profilu."""
    from playwright.sync_api import sync_playwright

    print(
        "Otwieram okno bid.cars. Rozwiąż weryfikację Cloudflare (Turnstile), jeśli się pojawi,\n"
        "a następnie zaloguj się na swoje konto (opcjonalnie, dla Obserwowanych) lub zamknij okno."
    )
    print("Czekam do 10 minut; okno zamknie się samo po zalogowaniu.")
    has_cf_clearance = False
    with sync_playwright() as pw:
        ctx = _launch_browser_context(pw, profile_dir, headless=False, channel=browser_channel)
        page = ctx.pages[0] if ctx.pages else ctx.new_page()
        page.goto(f"{BASE}/", wait_until="domcontentloaded", timeout=60_000)
        deadline = time.time() + 600
        while time.time() < deadline:
            try:
                has_cf_clearance = _has_cf_clearance(ctx) or has_cf_clearance
                if page.evaluate("() => !!localStorage.getItem('userName')"):
                    page.wait_for_timeout(2000)  # niech strona dokończy zapis sesji
                    ctx.close()
                    print("Zalogowano i zapisano profil - bot będzie korzystał z zapisanej sesji.")
                    return 0
            except Exception:  # noqa: BLE001 - przeładowanie strony albo zamknięte okno
                if page.is_closed():
                    break
            time.sleep(2)
        try:
            has_cf_clearance = _has_cf_clearance(ctx) or has_cf_clearance
            ctx.close()
        except Exception:  # noqa: BLE001 - okno mogło zostać już zamknięte przez użytkownika
            pass
    if has_cf_clearance:
        print("Zapisano ciasteczko cf_clearance w profilu przeglądarki.")
        return 0
    print("Nie wykryto logowania ani ciasteczka cf_clearance. Uruchom ponownie: python watcher.py --login")
    return 1


class FixtureFetcher:
    """Do testów offline: zwraca zapisaną odpowiedź API zamiast pytać bid.cars."""

    def __init__(self, path: Path):
        self.data = json.loads(path.read_text(encoding="utf-8"))

    def __enter__(self) -> "FixtureFetcher":
        return self

    def __exit__(self, *exc: Any) -> None:
        pass

    def open(self, url: str) -> None:
        pass

    def get_json(self, url: str) -> dict[str, Any]:
        return {**self.data, "next_page_url": None}

    def add_to_watchlist(self, lot: str) -> None:
        self.set_watchlist(lot, True)

    def set_watchlist(self, lot: str, add: bool) -> None:
        log.info("[fixture] udaję %s %s w Obserwowanych", "dodanie" if add else "usunięcie", lot)


def _fmt_left(seconds: float) -> str:
    seconds = max(0, int(seconds))
    d, rest = divmod(seconds, 86400)
    h, rest = divmod(rest, 3600)
    return f"{d} d {h} h {rest // 60} min" if d else f"{h} h {rest // 60} min"


def _left_coarse(seconds: float) -> str:
    """Zgrubny czas do aukcji w treści oferty. Oferty odświeżamy co kilka godzin, więc dokładne minuty
    szybko byłyby nieaktualne (i wymuszały edycję każdej oferty przy każdym sprawdzeniu)."""
    seconds = max(0, int(seconds))
    if seconds < 3600:
        return "mniej niż godzinę"
    if seconds < 48 * 3600:
        return f"ok. {round(seconds / 3600)} h"
    return f"ok. {round(seconds / 86400)} dni"


def _warsaw_now(now: float | None = None) -> Any:
    from datetime import datetime
    from zoneinfo import ZoneInfo

    return datetime.fromtimestamp(time.time() if now is None else now, ZoneInfo("Europe/Warsaw"))


_PL_DAYS = ["pon.", "wt.", "śr.", "czw.", "pt.", "sob.", "niedz."]
_PL_MONTHS = ["sty", "lut", "mar", "kwi", "maj", "cze", "lip", "sie", "wrz", "paź", "lis", "gru"]


def _fmt_pl_date(ts: float) -> str:
    from datetime import datetime
    from zoneinfo import ZoneInfo

    dt = datetime.fromtimestamp(ts, ZoneInfo("Europe/Warsaw"))
    return f"{_PL_DAYS[dt.weekday()]} {dt.day} {_PL_MONTHS[dt.month - 1]}, {dt:%H:%M} (czas PL)"


def volvo_engine_from_vin(make: str, model: str, vin: str) -> str | None:
    """Silnik Volvo XC60 z VIN (znaki 4-6); Copart pokazuje pierwsze 11 znaków VIN."""
    if make.upper() != "VOLVO" or not model.upper().startswith("XC60") or len(vin) < 6:
        return None
    return VOLVO_XC60_VIN_ENGINE.get(vin[3:6].upper())


def copart_ca_to_car(x: dict[str, Any], now: float | None = None) -> dict[str, Any]:
    return copart_to_car(x, "copart_ca", now)


def copart_to_car(x: dict[str, Any], source: str = "copart", now: float | None = None) -> dict[str, Any]:
    """Zamienia lot z API Copart (copart.com / copart.ca) na format, którego używa reszta bota (jak bid.cars).

    Przebieg: auta z Kanady (CAN / CAD) w km, z USA w milach.
    """
    now = time.time() if now is None else now
    country = str(x.get("locCountry") or ("CAN" if x.get("cuc") == "CAD" or source == "copart_ca" else "USA"))
    currency = str(x.get("cuc") or ("CAD" if country == "CAN" else "USD"))
    ln = x.get("ln") or x.get("lotNumberStr")
    year = int(x.get("lcy") or 0)
    make = str(x.get("mkn") or "").title()
    model = str(x.get("lm") or "")
    trim = str(x.get("ltd") or "").strip()
    name = f"{year} {make} {model}" + (f", {trim}" if trim else "")
    vin_engine = volvo_engine_from_vin(make, model, str(x.get("fv") or ""))
    if vin_engine and not any(_word_in(code, trim) for code in ENGINE_CODES):
        name += f" [{vin_engine} wg VIN]"  # silnika nie ma w nazwie - dopisujemy ten z VIN
    ord_ = str(x.get("ord") or "").upper()
    reading = x.get("orr")
    known = reading is not None and float(reading) > 0 and ord_ != "EXEMPT"
    km = (float(reading) if country == "CAN" else float(reading) * KM_PER_MILE) if known else None
    lic = [str(c).upper() for c in x.get("lic") or []]
    start = "Run / Drive" if "CERT-D" in lic else "Starts" if "CERT-S" in lic else ""
    ad = x.get("ad")
    confirmed = bool(ad) and str(x.get("adt") or "") == "F"  # E / brak = "Future", data nieustalona
    left = (float(ad) / 1000 - now) if confirmed else None
    sold = bool((x.get("dynamicLotDetails") or {}).get("lotSold"))
    hb = float(x.get("hb") or 0)
    bnp = float(x.get("bnp") or 0)
    img = str(x.get("tims") or "")
    title = str(x.get("td") or "")
    return {
        "lot": f"copart-{ln}",  # te same numery na copart.com i copart.ca - bez duplikatów
        "_source": source,
        "_country": country,
        "_url": f"{COPART_SITES[source]}/lot/{ln}/{x.get('ldu') or ''}".rstrip("/"),
        "_year": year,
        "_make": make,
        "_model": model,
        "_km": km,
        "_odometer_status": ord_,
        "_odometer_not_actual": ord_ != "ACTUAL",
        "_vin": str(x.get("fv") or ""),
        "_transmission": str(x.get("tmtp") or x.get("transmission") or ""),
        "_auction_date_confirmed": confirmed,
        "name": name,
        "name_long": name,
        "odometer": round(km / KM_PER_MILE) if km is not None else UNKNOWN_ODOMETER,
        "start_code": start,
        "primary_damage": str(x.get("dd") or "").title(),
        "secondary_damage": str(x.get("sdd") or "").title() if x.get("sdd") and x.get("sdd") != x.get("dd") else None,
        "loss_type": "",
        "sale_document_external": title,
        "sale_document_split": f"{title.title()} ({x.get('ts')})" if x.get("ts") else title.title(),
        "search_status": "ended" if sold else "active",
        "time_left": left,
        "time_left_formatted": _fmt_left(left) if left is not None else None,
        "prebid_close_time_lang": {"pl": _fmt_pl_date(float(ad) / 1000)} if confirmed else {},
        "location": x.get("yn"),
        "seller": str(x.get("scn") or ""),
        "seller_long": str(x.get("scn") or ""),
        "prebid_price": f"{hb:,.0f} {currency}".replace(",", " ") if hb else None,
        "buy_now_price": f"{bnp:,.0f} {currency}".replace(",", " ") if bnp else None,
        "specs": {"engine_rendered": x.get("egn"), "key_info": "Present" if x.get("hk") == "YES" else None},
        "img": {"img_1": img.replace("_thb.", "_ful.")} if img else {},
    }


IAAI_SEARCH_FORM: dict[str, Any] = {
    "Url": "", "Keyword": "", "PageLoading": "false", "PageSize": "0", "IsKeywordSearch": "true",
    "IsNewSearch": "true", "RunlistSort": "STOCK ASC",  # stała kolejność stron (po roczniku auta się powtarzały i ginęły)
    "IgnoreKeywordYear": "false", "YearFrom": "", "YearTo": "",
    "VehicleAge": "-1", "AuctionToday": "false", "AuctionTomorrow": "false", "VehicleBrand": "", "StockFilter": "",
    "IsBuyNow": "false", "IsVehicleRemarketing": "false", "ShowOnlyPublicAuctions": "false", "VehicleTypeIds": "",
    "VehicleMakeIds": "", "VehicleModelIds": "", "VehicleBrandCodeIds": "", "BranchIds": "", "AuctionTypeIds": "",
    "AuctionIds": "", "RequestSource": "", "IsManagerPick": "false", "IsWatching": "false",
    "IsPreBidWinning": "false", "IsPreBidOutBid": "false", "AuctionMode": "", "IsSiteSale": "",
    "IsBuyNowOffer": "false", "VehicleTypeListPageIndex": "1", "BranchListPageIndex": "1",
    "MakeListPageIndex": "1", "ModelListPageIndex": "1", "VehicleProvinceIds": "", "VehicleProvincePageIndex": "1",
    "RunlistPageIndex": "1", "AttributePageSize": "100", "Caller": "dataDataSource_PageChange|DsChange",
    "RunlistPageSize": "100",
    "IsRepossession": "false", "page": "",
}
IAAI_CONDITION = {"runanddrive": "Run / Drive", "starts": "Starts", "stationary": "Stationary (nie odpala)"}


def _iaai_ts(v: Any) -> float | None:
    """'/Date(1795788000000)/' -> sekundy; puste daty IAAI (rok 0001) -> None."""
    m = re.search(r"-?\d+", str(v or ""))
    if not m or int(m.group()) <= 0:
        return None
    return int(m.group()) / 1000


def iaai_to_car(x: dict[str, Any], now: float | None = None) -> dict[str, Any]:
    """Zamienia auto z wyszukiwarki ca.iaai.com na format używany przez resztę bota."""
    now = time.time() if now is None else now
    stock_id = str(x.get("StockId") or "").strip()
    year = int(x.get("Year") or 0)
    make = str(x.get("Make") or "").strip()
    model_full = re.sub(r"^NEW\s+", "", str(x.get("Model") or "").strip(), flags=re.I)
    model = model_full.split()[0] if model_full else ""
    name = f"{year} {make.title()} {model_full}".strip()
    engine = str(x.get("Engine") or "").strip()
    # IAAI dopisuje rodzaj paliwa: "premium" = benzyna premium (98), nie wersja wyposażenia
    engine = re.sub(r",\s*premium\s*(?=,|$)", ", benzyna 98", engine, flags=re.I)
    engine = re.sub(r",\s*regular( unleaded)?\s*(?=,|$)", ", benzyna 95", engine, flags=re.I)
    hp_m = re.search(r"(\d{2,4})\s*HP", engine, re.I)
    vin_engine = volvo_engine_from_vin(make, model, str(x.get("Vin") or ""))
    if vin_engine and not any(_word_in(code, name) for code in ENGINE_CODES):
        name += f" [{vin_engine} wg VIN]"
    try:
        reading = float(str(x.get("OdometerReading") or "").replace(",", ""))
    except ValueError:
        reading = 0
    unit = str(x.get("OdometerUnit") or "Km").lower()
    km = (reading * KM_PER_MILE if unit.startswith("mi") else reading) if reading > 0 else None
    odo_src = str(x.get("OdometerSource") or "").strip()
    display = str(x.get("AuctionDateTimeDisplay") or "")
    sale_ts = _iaai_ts(x.get("AuctionDateUTC"))
    live = "in progress" in display.lower()
    ended = False
    if sale_ts is not None and not live:
        if sale_ts < now - 7 * 86400:
            sale_ts = None  # IAAI pokazuje czasem datę-zaślepkę (np. 1 stycznia) - traktujemy jak nieustaloną
        elif sale_ts < now - 3600:
            ended = True  # aukcja już się odbyła, IAAI jeszcze nie zdjął auta z listy
    left = (sale_ts - now) if sale_ts is not None else None
    cond = re.sub(r"[^a-z]", "", str(x.get("ConditionText") or "").lower())
    try:
        price_val = float(re.sub(r"[^0-9.]", "", str(x.get("HighPrebid") or "")) or 0)
    except ValueError:
        price_val = 0
    img_m = re.search(r"imageKeys=([^&]+)", str(x.get("ImageUrl") or ""))
    return {
        "lot": f"iaai_ca-{stock_id}",
        "_source": "iaai_ca",
        "_country": "CAN",
        "_url": f"{IAAI_CA}/vehicle-details/{stock_id}" if stock_id else IAAI_CA,
        "_year": year,
        "_make": make,
        "_model": model_full,
        "_km": km,
        "_hp": int(hp_m.group(1)) if hp_m else None,
        "_odometer_status": "ACTUAL" if odo_src.lower() == "actual" else (odo_src.upper() or "UNKNOWN"),
        "_odometer_not_actual": odo_src.lower() not in ("", "actual"),
        "_vin": str(x.get("Vin") or ""),
        "_transmission": str(x.get("Transmission") or ""),
        "_auction_date_confirmed": sale_ts is not None,
        "_parts_only": str(x.get("BrandCodeType") or "").lower() == "partsonly",
        "name": name,
        "name_long": name,
        "odometer": round(km / KM_PER_MILE) if km is not None else UNKNOWN_ODOMETER,
        "start_code": IAAI_CONDITION.get(cond, str(x.get("ConditionText") or "")),
        "primary_damage": str(x.get("PrimaryDamage") or "").strip(),
        "secondary_damage": str(x.get("SecondaryDamage") or "").strip() or None,
        "loss_type": "",
        "sale_document_external": str(x.get("Brand") or "").strip(),
        "sale_document_split": str(x.get("Brand") or "").strip(),
        "search_status": "live" if live else ("ended" if ended else "active"),
        "time_left": left,
        "time_left_formatted": _fmt_left(left) if left is not None else None,
        "prebid_close_time_lang": {"pl": _fmt_pl_date(sale_ts)} if sale_ts is not None else {},
        "location": str(x.get("VehicleLocation") or x.get("LocationName") or "").strip(),
        "seller": "",
        "seller_long": "",
        "prebid_price": f"{price_val:,.0f} CAD".replace(",", " ") if price_val else None,
        "specs": {"engine_rendered": engine} if engine else {},
        "img": {"img_1": f"https://anvis.iaai.com/resizer?imageKeys={img_m.group(1)}&width=800&height=600"}
        if img_m
        else {},
    }


def iter_cars(fetcher: Any, search: Search) -> Iterator[dict[str, Any]]:
    yielded: set[str] = set()  # to samo auto może być np. w Active i Live
    for status in search.statuses():
        url: str | None = search.api_url(status=status)
        pages = 0
        while url and pages < search.max_pages:
            data = fetcher.get_json(url)
            pages += 1
            cars = data.get("data") or []
            log.debug("%s [%s]: strona %d, %d aut", search.name, status, pages, len(cars))
            for car in cars:
                lot = str(car.get("lot"))
                if lot not in yielded:
                    yielded.add(lot)
                    yield car
            url = data.get("next_page_url")
            if url:
                time.sleep(1.5)  # nie zasypujemy serwera zapytaniami
        if url:
            log.warning("%s [%s]: osiągnięto max_pages=%d, zawęź filtry", search.name, status, search.max_pages)


# --------------------------------------------------------------------------- telegram


def lot_url(car: dict[str, Any]) -> str:
    if car.get("_url"):
        return str(car["_url"])
    return f"{BASE}/pl/lot/{car['lot']}/{car.get('tag', '')}".rstrip("/")


DAMAGE_PL = {
    "front end": "przód", "front": "przód", "rear end": "tył", "rear": "tył", "side": "bok", "left side": "lewy bok",
    "right side": "prawy bok", "left front": "lewy przód", "right front": "prawy przód", "left rear": "lewy tył",
    "right rear": "prawy tył", "all over": "całe auto", "hail": "grad", "minor dent/scratches": "drobne wgniecenia i rysy",
    "minor dents/scratches": "drobne wgniecenia i rysy", "mechanical": "mechaniczne", "undercarriage": "podwozie",
    "top/roof": "dach", "roof": "dach", "rollover": "dachowanie", "roll over": "dachowanie", "vandalism": "wandalizm",
    "theft": "kradzież", "stripped": "rozkradzione części", "normal wear": "normalne zużycie", "water/flood": "zalanie",
    "burn": "pożar", "burn - engine": "pożar silnika", "electrical": "elektryka", "collision": "kolizja",
    "biohazard": "skażenie", "possible mech.": "możliwa usterka mechaniczna", "replaced vin": "wymieniony VIN",
    "frame damage": "uszkodzona rama", "damage history": "historia szkód", "suspension": "zawieszenie",
    "engine damage": "uszkodzony silnik", "transmission damage": "uszkodzona skrzynia", "charity": "darowizna",
    "repossession": "windykacja", "comprehensive": "szkoda z AC",
}
START_PL = {"rundrive": "odpala i jeździ", "starts": "odpala", "stationary": "nie odpala",
            "stationarynieodpala": "nie odpala", "enginestartprogram": "odpala (program uruchomienia)",
            "enhancedvehicles": "odpala (pojazd po przeglądzie)"}


def damage_pl(v: Any) -> str:
    txt = str(v or "").strip()
    return DAMAGE_PL.get(txt.lower(), txt)


def start_pl(car: dict[str, Any]) -> str:
    code = str(car.get("start_code") or "").strip()
    if not code:
        return ""
    return START_PL.get(_norm_start(code), code)


def _fmt_money(v: Any) -> str:
    """'$13,650' / '13650' -> '$13 650'; inne waluty zostają jak są."""
    t = str(v or "").strip()
    return t.replace(",", " ") if t.startswith("$") or t.endswith(("CAD", "CHF", "USD")) else t


def format_car(car: dict[str, Any], search_name: str, note: str = "") -> str:
    """Oferta w wątku: najważniejsze na górze (cena, termin aukcji), potem auto, stan i dokument."""
    e = lambda v: html.escape(str(v))  # noqa: E731
    copart, iaai = is_copart(car), is_iaai(car)
    lines = [f"{car.get('_emoji') or '🚗'} <b>{e(car.get('name_long') or car.get('name'))}</b>"]

    # skąd i gdzie
    if copart:
        src = "🇨🇦 Copart Kanada" if car.get("_country") == "CAN" else "🇺🇸 Copart USA"
    elif iaai:
        src = "🇨🇦 IAAI Kanada"
    else:
        src = "🇺🇸 bid.cars"
    where = [src]
    if car.get("location"):
        where.append(e(car["location"]))
    lines.append(" · ".join(where))
    lines.append("━━━━━━━━━━━━━━")

    # cena i termin
    price = []
    if car.get("prebid_price") and str(car["prebid_price"]).strip() not in ("$0", "0"):
        price.append(f"oferta <b>{e(_fmt_money(car['prebid_price']))}</b>")
    if car.get("buy_now_price"):
        price.append(f"kup teraz <b>{e(_fmt_money(car['buy_now_price']))}</b>")
    if car.get("estimated_min") and car.get("estimated_max"):
        price.append(f"szac. ${e(car['estimated_min'])}–{e(car['estimated_max'])}".replace(",", " "))
    if price:
        lines.append("💵 " + " · ".join(price))
    close = (car.get("prebid_close_time_lang") or {}).get("pl")
    if is_live(car):
        lines.append("🔴 <b>Aukcja trwa TERAZ</b>")
    elif close:
        secs = _seconds_left(car)
        left = _left_coarse(secs) if secs is not None else car.get("time_left_formatted")
        soon = secs is not None and 0 < secs < 86400
        lines.append(("⚡" if soon else "⏰") + f" {e(close)}" + (f" · <b>za {e(left)}</b>" if left and str(left) != "0" else ""))

    # auto
    odo = car.get("odometer")
    if odo is None or int(odo) >= UNKNOWN_ODOMETER:
        odo_txt = "przebieg nieznany"
    else:
        km = car.get("_km") if (copart or iaai) and car.get("_km") is not None else int(odo) * KM_PER_MILE
        odo_txt = f"{km:,.0f} km".replace(",", " ")
        if copart and car.get("_odometer_status") == "NOT ACTUAL":
            odo_txt += " ⚠️ niepotwierdzony"
        elif copart and car.get("_odometer_status") not in ("ACTUAL", None):
            odo_txt += " ⚠️ status nieznany"
    tech = [f"📏 {e(odo_txt)}"]
    engine = (car.get("specs") or {}).get("engine_rendered")
    if engine:
        tech.append(f"⚙️ {e(str(engine).replace(', ,', ',').strip(' ,'))}")
    lines.append(" · ".join(tech))

    # stan
    state = []
    dmg = [damage_pl(car.get("primary_damage"))] if car.get("primary_damage") else []
    if car.get("secondary_damage"):
        dmg.append(damage_pl(car["secondary_damage"]))
    if dmg:
        state.append("💥 " + e(" / ".join(dict.fromkeys(dmg))))
    st = start_pl(car)
    if st:
        state.append(f"🔑 {e(st)}")
    if state:
        lines.append(" · ".join(state))
    if car.get("sale_document_split"):
        # znaczek tylko dla bid.cars (ich własna ocena); dla Kanady to nasza lista tytułów, więc bez "✅"
        ok_pl = not copart and not iaai and export_ok(car)
        lines.append(f"📄 {e(car['sale_document_split'])}" + (" ✅ rejestracja w PL" if ok_pl else ""))
    if car.get("seller"):
        lines.append(f"🏢 {e(car['seller'])}")
    if car.get("_trim_note"):
        lines.append(f"🧾 {e(car['_trim_note'])}")
    if note:
        lines.append(e(note))
    lines.append(f"🔎 #{e(re.sub(r'[^0-9A-Za-zĄĆĘŁŃÓŚŹŻąćęłńóśźż_]', '_', search_name))}")
    if not car.get("_buttons"):  # bez przycisków link w treści (z przyciskami jest 🔗 pod ofertą)
        if iaai:
            site = "ca.iaai.com"
        elif copart:
            site = COPART_SITES[car["_source"]].split("//www.")[-1]
        else:
            site = "bid.cars"
        lines.append(f'<a href="{e(lot_url(car))}">Otwórz na {site}</a>')
    return "\n".join(lines)


def car_photo(car: dict[str, Any]) -> str | None:
    for key in ("img", "img_large"):
        imgs = car.get(key) or {}
        if imgs.get("img_1"):
            return imgs["img_1"]
    return None


ALERTS_TOPIC = "⚠️ Alerty"


def car_keyboard(car: dict[str, Any], in_watchlist: bool = False, watch_button: bool = True) -> dict[str, Any]:
    """Przyciski pod ofertą. callback_data: fav:<lot> (❤️ wyślij mi na priv) / hide:<lot> (🙈 ukryj).

    Stare oferty mają jeszcze przyciski wl:add / wl:rm (Obserwowane na bid.cars) - nadal działają.
    """
    lot = str(car.get("lot"))
    if is_iaai(car):
        site = "ca.iaai.com"
    elif is_copart(car):
        site = COPART_SITES[car["_source"]].split("//www.")[-1]
    else:
        site = "bid.cars"
    link_row = [{"text": f"🔗 Otwórz na {site}", "url": lot_url(car)}]
    if has_vin(car):  # 🔢 VIN: bot wysyła klikającemu na priv dane odczytane z VIN
        link_row.insert(0, {"text": "🔢 VIN", "callback_data": f"vin:{lot}"})
    return {
        "inline_keyboard": [
            [
                {"text": "❤️ Wyślij mi", "callback_data": f"fav:{lot}"},
                {"text": "🙈 Nie interesuje", "callback_data": f"hide:{lot}"},
            ],
            link_row,
        ]
    }


def toggled_keyboard(markup: dict[str, Any] | None, lot: str, in_watchlist: bool) -> dict[str, Any]:
    """Ta sama klawiatura co w wiadomości, tylko z przełączonym przyciskiem Obserwuj/Usuń."""
    rows = (markup or {}).get("inline_keyboard") or [[]]
    out = []
    for row in rows:
        new_row = []
        for b in row:
            if str(b.get("callback_data", "")).startswith("wl:"):
                b = (
                    {"text": "💔 Usuń z Obserwowanych", "callback_data": f"wl:rm:{lot}"}
                    if in_watchlist
                    else {"text": "❤️ Obserwuj", "callback_data": f"wl:add:{lot}"}
                )
            new_row.append(b)
        out.append(new_row)
    return {"inline_keyboard": out}


class Telegram:
    def __init__(
        self,
        token: str,
        chat_id: str,
        store: "Store | None" = None,
        topics: bool = True,
        buttons: bool = True,
        watch_button: bool = True,
        community: CommunityConfig | None = None,
        rates_topic: str = "💱 Kursy walut",
    ):
        if not token or not chat_id:
            raise SystemExit("Brak TELEGRAM_BOT_TOKEN / TELEGRAM_CHAT_ID (ustaw w .env)")
        self.token = token
        self.chat_id = chat_id
        self.store = store
        self.topics = topics
        self.buttons = buttons
        self.watch_button = watch_button
        self.community = community or CommunityConfig()
        self.rates_topic = rates_topic
        self.extra_chats: set[str] = set()  # grupy z telegram_chat_id w wyszukiwaniach
        self.car_topics: set[str] = set()  # nazwy wątków wyszukiwań (np. "🚤 Skutery wodne") - tylko do odczytu
        self._topics_broken: set[str] = set()  # czaty bez Tematów albo bez uprawnień bota
        self._admin_cache: dict[tuple[str, str], tuple[bool, float]] = {}

    def all_chats(self) -> list[str]:
        main_chat = str(self.chat_id)
        return [main_chat, *sorted(str(c) for c in self.extra_chats if str(c) != main_chat)]

    def allowed_chat(self, chat_id: Any) -> bool:
        return str(chat_id) == str(self.chat_id) or str(chat_id) in self.extra_chats

    def is_admin(self, chat_id: Any, user_id: Any, ttl_s: float = 600) -> bool:
        key = (str(chat_id), str(user_id))
        cached = self._admin_cache.get(key)
        now = time.time()
        if cached and now - cached[1] < ttl_s:
            return cached[0]
        try:
            res = self._call("getChatMember", {"chat_id": str(chat_id), "user_id": int(user_id)})
            status = (res.get("result") or {}).get("status")
            ok = status in ("administrator", "creator")
            self._admin_cache[key] = (ok, now)
            return ok
        except RuntimeError as err:
            log.warning("getChatMember %s/%s: %s", chat_id, user_id, err)
            return False

    def _call(self, method: str, payload: dict[str, Any], timeout: float = 30) -> dict[str, Any]:
        url = f"https://api.telegram.org/bot{self.token}/{method}"
        data = urllib.parse.urlencode(payload).encode()
        for attempt in range(4):
            try:
                with urllib.request.urlopen(url, data=data, timeout=timeout) as r:
                    return json.loads(r.read())
            except urllib.error.HTTPError as err:
                body = json.loads(err.read() or b"{}")
                retry = (body.get("parameters") or {}).get("retry_after")
                if err.code == 429 and retry and attempt < 3:
                    time.sleep(int(retry) + 1)
                    continue
                raise RuntimeError(f"Telegram {method}: {err.code} {body.get('description')}") from None
            except (urllib.error.URLError, OSError) as err:
                # chwilowy problem z siecią (connection reset, timeout, DNS) - ponawiamy z odstępem
                reason = getattr(err, "reason", err)
                if attempt < 3:
                    log.info("Telegram %s: błąd sieci (%s), ponawiam za %ds", method, reason, 2 ** (attempt + 1))
                    time.sleep(2 ** (attempt + 1))
                    continue
                raise RuntimeError(f"Telegram {method}: błąd sieci ({reason})") from None
        raise RuntimeError(f"Telegram {method}: za dużo prób")

    # --- tematy (wątki) w grupie z włączonymi "Tematami"
    def _topic_key(self, name: str, chat: str) -> str:
        return f"topic:{name}" if chat == str(self.chat_id) else f"topic:{chat}:{name}"

    def _should_close_topic(self, name: str) -> bool:
        if not self.community.enabled or name == self.community.chat_topic:
            return False
        if name == self.community.rules_topic:
            return True
        if self.community.read_only_car_topics and (
            name.startswith("🚗 ") or name in self.car_topics or name in (ALERTS_TOPIC, self.rates_topic)
        ):
            return True
        return False

    def ensure_info(self, topic: str, text: str, chat: str | None = None) -> None:
        """Wiadomość z opisem filtra na górze wątku: wysyła i przypina raz, potem tylko poprawia przy zmianie."""
        chat = str(chat or self.chat_id)
        if self.store is None:
            return
        key = f"info:{chat}:{topic}"
        saved = json.loads(self.store.get(key) or "null")
        if saved and saved.get("text") == text:
            return
        if saved and saved.get("mid"):
            try:
                self._call("editMessageText", {"chat_id": chat, "message_id": int(saved["mid"]), "text": text,
                                               "parse_mode": "HTML", "disable_web_page_preview": "true"})
                self.store.set(key, json.dumps({"mid": saved["mid"], "text": text}))
                return
            except RuntimeError as err:
                if "not modified" in str(err).lower():
                    self.store.set(key, json.dumps({"mid": saved["mid"], "text": text}))
                    return
                log.info("Opis wątku %r: %s - wysyłam nowy", topic, err)
        res = self._send("sendMessage", {"chat_id": chat, "text": text, "parse_mode": "HTML",
                                         "disable_web_page_preview": "true", "disable_notification": "true"}, topic, None)
        mid = (res.get("result") or {}).get("message_id")
        if not mid:
            return
        self.store.set(key, json.dumps({"mid": mid, "text": text}))
        try:
            self._call("pinChatMessage", {"chat_id": chat, "message_id": int(mid), "disable_notification": "true"})
        except RuntimeError as err:
            log.warning("Przypięcie opisu wątku %r: %s", topic, err)
        log.info("Opis filtra przypięty w wątku %r", topic)

    def rename_topic(self, old: str, new: str, chat: str | None = None) -> None:
        """Zmienia nazwę wątku założonego wcześniej przez bota (np. "🚗 Skutery wodne" -> "🚤 Skutery wodne")."""
        chat = str(chat or self.chat_id)
        if self.store is None or old == new:
            return
        old_tid = self.store.get(self._topic_key(old, chat))
        if not old_tid or self.store.get(self._topic_key(new, chat)):
            return
        try:
            self._call("editForumTopic", {"chat_id": chat, "message_thread_id": int(old_tid), "name": new[:128]})
        except RuntimeError as err:
            if "not_modified" not in str(err).lower():
                log.warning("Zmiana nazwy wątku %r -> %r: %s", old, new, err)
                return
        self.store.set(self._topic_key(new, chat), str(old_tid))
        self.store.set(self._topic_key(old, chat), "")
        log.info("Zmieniono nazwę wątku %r -> %r w czacie %s", old, new, chat)

    def close_topic(self, tid: int, chat: str | None = None) -> None:
        try:
            self._call("closeForumTopic", {"chat_id": str(chat or self.chat_id), "message_thread_id": tid})
        except RuntimeError as err:
            low = str(err).lower()
            if _topic_gone(low):  # wątek usunięty ręcznie - zapominamy go, przy następnej ofercie powstanie nowy
                self._forget_topic(tid, str(chat or self.chat_id))
            elif "topic_not_modified" not in low:
                log.info("closeForumTopic %s/%s: %s", chat or self.chat_id, tid, err)

    def _forget_topic(self, tid: int, chat: str) -> None:
        if self.store is None:
            return
        for tname, saved in self._saved_topics_for_chat(chat):
            if int(saved) == int(tid):
                self.store.set(self._topic_key(tname, chat), "")
                log.info("Wątek %r (id %s) w czacie %s został usunięty - zapominam go", tname, tid, chat)

    def topic_id(self, name: str, chat: str | None = None) -> int | None:
        """ID wątku o tej nazwie w danej grupie; bot zakłada go sam przy pierwszym użyciu i zapamiętuje."""
        chat = str(chat or self.chat_id)
        if not self.topics or chat in self._topics_broken or self.store is None:
            return None
        saved = self.store.get(self._topic_key(name, chat))
        if saved:
            return int(saved)
        try:
            res = self._call("createForumTopic", {"chat_id": chat, "name": name[:128]})
        except RuntimeError as err:
            self._topics_broken.add(chat)
            log.warning(
                "Nie mogę założyć wątku %r w czacie %s (%s). Wysyłam tam bez wątków - włącz Tematy w grupie "
                "i daj botu uprawnienie 'Zarządzanie tematami'.",
                name,
                chat,
                err,
            )
            return None
        tid = int(res["result"]["message_thread_id"])
        self.store.set(self._topic_key(name, chat), str(tid))
        log.info("Założono wątek %r w czacie %s (id %d)", name, chat, tid)
        if self._should_close_topic(name):
            self.close_topic(tid, chat)
        return tid

    def _saved_topics_for_chat(self, chat: str) -> list[tuple[str, int]]:
        if self.store is None:
            return []
        out: list[tuple[str, int]] = []
        main_chat = str(self.chat_id)
        for k, v in self.store.list_prefix("topic:"):
            if not v:
                continue
            rest = k[len("topic:"):]
            if chat == main_chat:
                # klucze głównej grupy nie mają prefiksu "<chat_id>:"
                head, sep, tail = rest.partition(":")
                if sep and head.lstrip("-").isdigit():
                    continue
                tname = rest
            else:
                prefix = f"{chat}:"
                if not rest.startswith(prefix):
                    continue
                tname = rest[len(prefix):]
            try:
                out.append((tname, int(v)))
            except ValueError:
                continue
        return out

    def setup_community(self) -> None:
        """Zakłada/aktualizuje wątki Regulamin i Czat oraz zamyka wątki tylko do odczytu we wszystkich grupach."""
        if not self.community.enabled or not self.topics or self.store is None:
            return
        for chat in self.all_chats():
            if chat in self._topics_broken:
                continue
            in_general = self.community.rules_in_general
            msg_key = f"rules_msg:{chat}"
            txt_key = f"rules_text:{chat}"
            if in_general:
                rules_tid = None  # General nie ma message_thread_id
                if not self._setup_general(chat):
                    continue
            else:
                rules_tid = self.topic_id(self.community.rules_topic, chat)
                if rules_tid is None:
                    continue
            rules_text = self.community.rules
            if getattr(self, "ships", None) is not None and SHIP_RULES_LINE not in rules_text:
                rules_text = rules_text.replace("\n\n1. ", "\n" + SHIP_RULES_LINE + "\n\n1. ", 1)
            saved_msg_id = self.store.get(msg_key)
            saved_text = self.store.get(txt_key)
            if saved_msg_id and saved_text != rules_text:
                try:
                    self._call(
                        "editMessageText",
                        {
                            "chat_id": chat,
                            "message_id": int(saved_msg_id),
                            "text": rules_text,
                            "parse_mode": "HTML",
                            "disable_web_page_preview": "true",
                        },
                    )
                    self.store.set(txt_key, rules_text)
                except RuntimeError as err:
                    if "message is not modified" in str(err).lower():
                        self.store.set(txt_key, rules_text)
                    else:
                        log.info("editMessageText regulaminu (%s): %s - wysyłam nową wiadomość", chat, err)
                        saved_msg_id = None
            if not saved_msg_id:
                payload = {
                    "chat_id": chat,
                    "text": rules_text,
                    "parse_mode": "HTML",
                    "disable_web_page_preview": "true",
                }
                if rules_tid is not None:
                    payload["message_thread_id"] = rules_tid
                res = self._call("sendMessage", payload)
                new_id = int(res["result"]["message_id"])
                self.store.set(msg_key, str(new_id))
                self.store.set(txt_key, rules_text)
                try:
                    self._call(
                        "pinChatMessage",
                        {"chat_id": chat, "message_id": new_id, "disable_notification": "true"},
                    )
                except RuntimeError as err:
                    log.warning("pinChatMessage regulaminu (%s): %s", chat, err)
            if rules_tid is not None:
                self.close_topic(rules_tid, chat)
            # Wątek Czat zakładamy, ale zostawiamy otwarty
            self.topic_id(self.community.chat_topic, chat)
            # Zamykamy zapisane wcześniej wątki aut, Alerty i Kursy walut
            if self.community.read_only_car_topics:
                for tname, tid in self._saved_topics_for_chat(chat):
                    if self._should_close_topic(tname):
                        self.close_topic(tid, chat)
                for special in (self.rates_topic,):
                    tid = self.topic_id(special, chat)
                    if tid is not None:
                        self.close_topic(tid, chat)

    def _setup_general(self, chat: str) -> bool:
        """Temat General jako regulamin: nazwa = rules_topic, zamknięty dla członków (admini mogą pisać).
        Przy pierwszym przejściu usuwa stary osobny wątek regulaminu i każe wysłać regulamin od nowa."""
        assert self.store is not None
        name = self.community.rules_topic
        if self.store.get(f"general_name:{chat}") != name:
            try:
                self._call("editGeneralForumTopic", {"chat_id": chat, "name": name})
            except RuntimeError as err:
                if "topic_not_modified" not in str(err).lower():
                    log.warning("Zmiana nazwy tematu General (%s): %s", chat, err)
                    return False
            self.store.set(f"general_name:{chat}", name)
        if self.store.get(f"rules_where:{chat}") != "general":
            if self.store.get(self._topic_key(name, chat)):  # stary osobny wątek regulaminu (z wiadomością)
                self.delete_saved_topic(name, chat)
            self.store.set(f"rules_msg:{chat}", "")
            self.store.set(f"rules_text:{chat}", "")
            self.store.set(f"rules_where:{chat}", "general")
        try:
            self._call("closeGeneralForumTopic", {"chat_id": chat})
        except RuntimeError as err:
            if "topic_not_modified" not in str(err).lower():
                log.info("closeGeneralForumTopic (%s): %s", chat, err)
        return True

    def _send(self, method: str, payload: dict[str, Any], topic: str | None, topic_id: int | None) -> dict[str, Any]:
        chat = str(payload["chat_id"])
        tid = topic_id if topic_id is not None else (self.topic_id(topic, chat) if topic else None)
        if tid is not None:
            payload = {**payload, "message_thread_id": tid}
        try:
            return self._call(method, payload)
        except RuntimeError as err:
            # ktoś usunął wątek - zapominamy go i zakładamy na nowo (tylko dla wątków zakładanych przez bota)
            if tid is not None and topic_id is None and topic and _topic_gone(str(err).lower()):
                self.store.set(self._topic_key(topic, chat), "")
                return self._send(method, {k: v for k, v in payload.items() if k != "message_thread_id"}, topic, None)
            raise

    def send_text(
        self, text: str, topic: str | None = None, chat_id: str | None = None, silent: bool = False
    ) -> None:
        payload = {
            "chat_id": str(chat_id or self.chat_id),
            "text": text,
            "parse_mode": "HTML",
            "disable_web_page_preview": "true",
        }
        if silent:
            payload["disable_notification"] = "true"
        self._send("sendMessage", payload, topic, None)

    def send_car(
        self,
        car: dict[str, Any],
        search_name: str,
        note: str = "",
        in_watchlist: bool = False,
        topic_id: int | None = None,
        chat_id: str | None = None,
        topic_name: str | None = None,
        silent: bool = False,
    ) -> dict[str, Any] | None:
        """Wysyła ofertę. Zwraca {chat, message_id, kind}, żeby później móc ją odświeżyć albo usunąć."""
        chat = str(chat_id or self.chat_id)
        car = {**car, "_buttons": self.buttons}
        text = format_car(car, search_name, note)
        extra: dict[str, Any] = {}
        if silent:
            extra["disable_notification"] = "true"
        if self.buttons:
            extra["reply_markup"] = json.dumps(car_keyboard(car, in_watchlist, self.watch_button), ensure_ascii=False)
        topic = topic_name or f"🚗 {search_name}"
        photo = car_photo(car)
        if photo:
            try:
                res = self._send(
                    "sendPhoto",
                    {"chat_id": chat, "photo": photo, "caption": text, "parse_mode": "HTML", **extra},
                    topic,
                    topic_id,
                )
                return _sent_info(res, chat, "photo")
            except RuntimeError as err:
                log.info("Zdjęcie nie przeszło (%s), wysyłam sam tekst", err)
        res = self._send(
            "sendMessage",
            {"chat_id": chat, "text": text, "parse_mode": "HTML", "disable_web_page_preview": "true", **extra},
            topic,
            topic_id,
        )
        return _sent_info(res, chat, "text")

    def edit_car(self, post: dict[str, Any], car: dict[str, Any], search_name: str, in_watchlist: bool) -> str:
        """Po cichu poprawia treść wysłanej oferty (edycja nie wysyła powiadomienia).

        Zwraca "ok", "same" (bez zmian) albo "gone" (wiadomości już nie ma, np. ktoś ją usunął).
        """
        text = format_car({**car, "_buttons": self.buttons}, search_name)
        payload: dict[str, Any] = {"chat_id": post["chat"], "message_id": int(post["message_id"]), "parse_mode": "HTML"}
        if self.buttons:
            payload["reply_markup"] = json.dumps(car_keyboard(car, in_watchlist, self.watch_button), ensure_ascii=False)
        if post["kind"] == "photo":
            method, payload["caption"] = "editMessageCaption", text
        else:
            method, payload["text"] = "editMessageText", text
            payload["disable_web_page_preview"] = "true"
        try:
            self._call(method, payload)
            return "ok"
        except RuntimeError as err:
            low = str(err).lower()
            if "not modified" in low:
                return "same"
            if "not found" in low or "can't be edited" in low:
                return "gone"
            raise

    def remove_car(self, post: dict[str, Any]) -> None:
        """Usuwa ofertę po zakończeniu aukcji. Gdy Telegram nie pozwala usunąć, oznacza ją jako zakończoną."""
        target = {"chat": {"id": post["chat"]}, "message_id": int(post["message_id"])}
        if self.delete(target):
            return
        payload = {
            "chat_id": post["chat"],
            "message_id": int(post["message_id"]),
            "reply_markup": json.dumps({"inline_keyboard": []}),
        }
        mark = "🏁 <b>Aukcja zakończona</b>"
        method = "editMessageCaption" if post["kind"] == "photo" else "editMessageText"
        payload["caption" if post["kind"] == "photo" else "text"] = mark
        payload["parse_mode"] = "HTML"
        try:
            self._call(method, payload)
        except RuntimeError as err:
            log.info("Oznaczenie zakończonej oferty %s: %s", post["lot"], err)

    def collapse(self, message: dict[str, Any], mark: str) -> None:
        """Gdy Telegram nie pozwala usunąć oferty (starsza niż 48 h): zamiast nowej wiadomości w wątku
        zwijamy samą ofertę do jednej linii z tytułem i zdejmujemy przyciski."""
        is_photo = bool(message.get("photo") or message.get("video") or "caption" in message)
        title = str(message.get("caption") if is_photo else message.get("text") or "").split("\n", 1)[0][:200]
        body = mark + (f"\n<s>{html.escape(title)}</s>" if title else "")
        payload = {
            "chat_id": message["chat"]["id"],
            "message_id": message["message_id"],
            "reply_markup": json.dumps({"inline_keyboard": []}),
            "parse_mode": "HTML",
            ("caption" if is_photo else "text"): body,
        }
        try:
            self._call("editMessageCaption" if is_photo else "editMessageText", payload)
        except RuntimeError as err:
            log.info("Zwinięcie oferty: %s", err)
            if "not modified" not in str(err):
                _set_keyboard(self, message, {"inline_keyboard": []})

    # --- kliknięcia w przyciski
    def get_updates(self, timeout: int) -> list[dict[str, Any]]:
        offset = int(self.store.get("tg_offset") or 0) if self.store else 0
        res = self._call(
            "getUpdates",
            {
                "offset": offset,
                "timeout": timeout,
                "allowed_updates": json.dumps(["callback_query", "my_chat_member", "chat_join_request", "message"]),
            },
            timeout=timeout + 15,
        )
        updates = res.get("result") or []
        if updates and self.store:
            self.store.set("tg_offset", str(updates[-1]["update_id"] + 1))
        return updates

    def answer(self, callback_id: str, text: str) -> None:
        try:
            self._call("answerCallbackQuery", {"callback_query_id": callback_id, "text": text})
        except RuntimeError as err:  # zapytanie mogło już wygasnąć
            log.info("answerCallbackQuery: %s", err)

    def set_keyboard(self, message: dict[str, Any], markup: dict[str, Any]) -> None:
        self._call(
            "editMessageReplyMarkup",
            {
                "chat_id": message["chat"]["id"],
                "message_id": message["message_id"],
                "reply_markup": json.dumps(markup, ensure_ascii=False),
            },
        )

    def delete(self, message: dict[str, Any]) -> bool:
        self.last_delete_error = ""
        try:
            self._call("deleteMessage", {"chat_id": message["chat"]["id"], "message_id": message["message_id"]})
            return True
        except RuntimeError as err:  # np. wiadomość starsza niż 48 h
            log.info("deleteMessage: %s", err)
            self.last_delete_error = str(err)
            return False

    def _call_multipart(
        self, method: str, fields: dict[str, Any], files: dict[str, tuple[str, bytes, str]], timeout: float = 120
    ) -> dict[str, Any]:
        """Jak _call, ale z plikami (np. zdjęcia albo kopia bazy)."""
        import uuid

        url = f"https://api.telegram.org/bot{self.token}/{method}"
        boundary = uuid.uuid4().hex
        parts: list[bytes] = []
        for k, v in fields.items():
            parts.append(f'--{boundary}\r\nContent-Disposition: form-data; name="{k}"\r\n\r\n{v}\r\n'.encode())
        for k, (fname, data, ctype) in files.items():
            head = (f'--{boundary}\r\nContent-Disposition: form-data; name="{k}"; filename="{fname}"\r\n'
                    f"Content-Type: {ctype}\r\n\r\n")
            parts.append(head.encode() + data + b"\r\n")
        body = b"".join(parts) + f"--{boundary}--\r\n".encode()
        headers = {"Content-Type": f"multipart/form-data; boundary={boundary}"}
        for attempt in range(4):
            try:
                req = urllib.request.Request(url, data=body, headers=headers)
                with urllib.request.urlopen(req, timeout=timeout) as r:
                    return json.loads(r.read())
            except urllib.error.HTTPError as err:
                data = json.loads(err.read() or b"{}")
                retry = (data.get("parameters") or {}).get("retry_after")
                if err.code == 429 and retry and attempt < 3:
                    time.sleep(int(retry) + 1)
                    continue
                raise RuntimeError(f"Telegram {method}: {err.code} {data.get('description')}") from None
            except (urllib.error.URLError, OSError) as err:
                if attempt < 3:
                    time.sleep(2 ** (attempt + 1))
                    continue
                raise RuntimeError(f"Telegram {method}: błąd sieci ({getattr(err, 'reason', err)})") from None
        raise RuntimeError(f"Telegram {method}: za dużo prób")

    def delete_ids(self, chat: str, ids: list[int]) -> None:
        for mid in ids:
            self.delete({"chat": {"id": chat}, "message_id": int(mid)})

    def bot_username(self) -> str | None:
        if not getattr(self, "_username", None):
            try:
                self._username = (self._call("getMe", {}).get("result") or {}).get("username")
            except RuntimeError as err:
                log.warning("getMe: %s", err)
                return None
        return self._username

    def copy_to_user(self, user_id: Any, from_chat: Any, message_id: int, markup: dict[str, Any] | None) -> bool:
        """Kopiuje ofertę (zdjęcie + opis) do prywatnego czatu użytkownika. False, gdy bot nie może do niego
        napisać (użytkownik nigdy nie kliknął Start u bota albo go zablokował)."""
        payload: dict[str, Any] = {"chat_id": str(user_id), "from_chat_id": str(from_chat), "message_id": message_id}
        if markup and markup.get("inline_keyboard"):
            payload["reply_markup"] = json.dumps(markup, ensure_ascii=False)
        try:
            self._call("copyMessage", payload)
            return True
        except RuntimeError as err:
            low = str(err).lower()
            if "403" in low or "initiate" in low or "blocked" in low or "chat not found" in low:
                return False
            raise

    def answer_url(self, callback_id: str, url: str) -> None:
        """Odpowiedź na kliknięcie, która otwiera link - tu: czat z botem z parametrem /start."""
        try:
            self._call("answerCallbackQuery", {"callback_query_id": callback_id, "url": url})
        except RuntimeError as err:
            log.info("answerCallbackQuery (url): %s", err)

    def group_admins(self, ttl_s: float = 3600) -> list[str]:
        """Administratorzy głównej grupy (bez botów), pamiętani przez godzinę."""
        cached = getattr(self, "_admins_cache", None)
        if cached and time.time() - cached[1] < ttl_s:
            return cached[0]
        try:
            res = self._call("getChatAdministrators", {"chat_id": str(self.chat_id)}).get("result") or []
            admins = [str(m["user"]["id"]) for m in res if not (m.get("user") or {}).get("is_bot")]
        except RuntimeError as err:
            log.warning("getChatAdministrators: %s", err)
            admins = cached[0] if cached else []
        self._admins_cache = (admins, time.time())
        return admins

    def alert_admins(self, text: str) -> int:
        """Ostrzeżenie techniczne do administratorów grupy na priv (zamiast wątku w grupie).
        Dostanie je admin, który choć raz kliknął Start u bota. Zwraca liczbę doręczonych wiadomości."""
        sent = 0
        for uid in self.group_admins():
            try:
                sent += bool(self.send_dm(uid, text))
            except RuntimeError as err:
                log.info("Alert do %s: %s", uid, err)
        if not sent:
            log.warning("Alert nie doszedł do żadnego admina (niech napisze /start do bota): %s", re.sub(r"<[^>]+>", "", text)[:200])
        return sent

    def delete_saved_topic(self, name: str, chat: str | None = None) -> None:
        """Usuwa wątek założony wcześniej przez bota (razem z wiadomościami), np. stary "⚠️ Alerty"."""
        chat = str(chat or self.chat_id)
        if self.store is None:
            return
        tid = self.store.get(self._topic_key(name, chat))
        if not tid:
            return
        try:
            self._call("deleteForumTopic", {"chat_id": chat, "message_thread_id": int(tid)})
            log.info("Usunięto wątek %r w czacie %s", name, chat)
        except RuntimeError as err:
            if not _topic_gone(str(err).lower()):
                log.warning("Usuwanie wątku %r: %s", name, err)
                return
        self.store.set(self._topic_key(name, chat), "")

    def send_document(self, chat: Any, path: Path, caption: str = "") -> None:
        self._call_multipart(
            "sendDocument", {"chat_id": str(chat), "caption": caption},
            {"document": (path.name, path.read_bytes(), "application/octet-stream")},
        )

    def send_dm(self, user_id: Any, text: str) -> bool:
        """Wiadomość prywatna; False, gdy bot nie może napisać (użytkownik nie kliknął Start u bota)."""
        try:
            self._call("sendMessage", {"chat_id": str(user_id), "text": text, "parse_mode": "HTML",
                                       "disable_web_page_preview": "true"})
            return True
        except RuntimeError as err:
            low = str(err).lower()
            if "403" in low or "initiate" in low or "blocked" in low or "chat not found" in low:
                return False
            raise

    def send_kb(self, user_id: Any, text: str, keyboard: dict[str, Any] | None = None) -> bool:
        """Wiadomość prywatna z przyciskami; False, gdy bot nie może napisać."""
        payload: dict[str, Any] = {"chat_id": str(user_id), "text": text, "parse_mode": "HTML",
                                   "disable_web_page_preview": "true"}
        if keyboard:
            payload["reply_markup"] = json.dumps(keyboard)
        try:
            self._call("sendMessage", payload)
            return True
        except RuntimeError as err:
            log.info("Wiadomość prywatna do %s: %s", user_id, err)
            return False

    def edit_kb(self, chat: Any, message_id: int, text: str, keyboard: dict[str, Any] | None = None) -> None:
        payload: dict[str, Any] = {"chat_id": str(chat), "message_id": int(message_id), "text": text,
                                   "parse_mode": "HTML", "disable_web_page_preview": "true"}
        if keyboard:
            payload["reply_markup"] = json.dumps(keyboard)
        try:
            self._call("editMessageText", payload)
        except RuntimeError as err:
            if "not modified" not in str(err).lower():
                raise

    def send_location(self, user_id: Any, lat: float, lon: float) -> None:
        try:
            self._call("sendLocation", {"chat_id": str(user_id), "latitude": lat, "longitude": lon})
        except RuntimeError as err:
            log.info("sendLocation do %s: %s", user_id, err)

    def send_dm_safe(self, user_id: Any, text: str) -> bool:
        try:
            return self.send_dm(user_id, text)
        except RuntimeError as err:
            log.info("Wiadomość prywatna do %s: %s", user_id, err)
            return False

    def send_private(self, user_id: Any, text: str) -> None:
        try:
            self._call("sendMessage", {"chat_id": str(user_id), "text": text, "parse_mode": "HTML"})
        except RuntimeError as err:
            log.info("Wiadomość prywatna do %s: %s", user_id, err)

    def reply(self, message: dict[str, Any], text: str) -> None:
        payload: dict[str, Any] = {
            "chat_id": message["chat"]["id"],
            "text": text,
            "parse_mode": "HTML",
            "reply_to_message_id": message["message_id"],
        }
        if message.get("message_thread_id"):
            payload["message_thread_id"] = message["message_thread_id"]
        self._call("sendMessage", payload)


def _topic_gone(err_lower: str) -> bool:
    """Telegram zgłasza usunięty wątek jako "message thread not found" albo "TOPIC_ID_INVALID"."""
    return "thread not found" in err_lower or "topic_id_invalid" in err_lower


def _sent_info(res: dict[str, Any], chat: str, kind: str) -> dict[str, Any] | None:
    mid = (res.get("result") or {}).get("message_id") if isinstance(res, dict) else None
    return {"chat": chat, "message_id": int(mid), "kind": kind} if mid else None


class ConsoleNotifier:
    def send_text(self, text: str, topic: str | None = None, **_: Any) -> None:
        print(re.sub(r"<[^>]+>", "", html.unescape(text)), end="\n\n")

    def send_car(self, car: dict[str, Any], search_name: str, note: str = "", **_: Any) -> None:
        self.send_text(format_car(car, search_name, note))


# --------------------------------------------------------------------------- kursy walut (NBP)

NBP_API = "https://api.nbp.pl/api/exchangerates/rates/a/{code}/last/2/?format=json"
CURRENCY_FLAG = {"USD": "🇺🇸", "CAD": "🇨🇦", "EUR": "🇪🇺", "GBP": "🇬🇧", "CHF": "🇨🇭"}


def fetch_nbp_rates(codes: list[str]) -> list[dict[str, Any]]:
    """Średnie kursy NBP (tabela A): ostatni i poprzedni dzień publikacji."""
    out = []
    for code in codes:
        req = urllib.request.Request(NBP_API.format(code=code.lower()), headers={"Accept": "application/json"})
        with urllib.request.urlopen(req, timeout=20) as r:
            data = json.loads(r.read())
        rates = data.get("rates") or []
        if not rates:
            continue
        last = rates[-1]
        prev = rates[-2] if len(rates) > 1 else None
        out.append(
            {
                "code": code.upper(),
                "name": data.get("currency", code),
                "date": last["effectiveDate"],
                "table": last.get("no", ""),
                "mid": float(last["mid"]),
                "prev": float(prev["mid"]) if prev else None,
            }
        )
    return out


def _pl_num(v: float, digits: int = 4) -> str:
    return f"{v:.{digits}f}".replace(".", ",")


def format_rates(rates: list[dict[str, Any]]) -> str:
    date = max(r["date"] for r in rates)
    table = next((r["table"] for r in rates if r["date"] == date), "")
    lines = [f"💱 <b>Kursy NBP z {date}</b>" + (f" (tabela {html.escape(table)})" if table else "")]
    for r in rates:
        line = f"{CURRENCY_FLAG.get(r['code'], '💵')} 1 {r['code']} = <b>{_pl_num(r['mid'])} zł</b>"
        if r["prev"]:
            diff = r["mid"] - r["prev"]
            pct = diff / r["prev"] * 100
            arrow = "▲" if diff > 0 else "▼" if diff < 0 else "▬"
            sign = "+" if diff > 0 else "−" if diff < 0 else ""
            line += f"  {arrow} {sign}{_pl_num(abs(diff))} ({sign}{_pl_num(abs(pct), 2)}%)"
        lines.append(line)
    return "\n".join(lines)


def maybe_post_rates(cfg: Config, notifier: Any, store: Store | None, force: bool = False) -> bool:
    """Wysyła kursy raz na nową tabelę NBP (NBP publikuje w dni robocze ok. 12:00). Zwraca True, gdy wysłano."""
    if not cfg.rates_enabled and not force:
        return False
    if store and not force and time.time() - float(store.get("rates_checked_at") or 0) < 30 * 60:
        return False  # sprawdzamy NBP najwyżej co 30 min
    if store:
        store.set("rates_checked_at", str(time.time()))
    try:
        rates = fetch_nbp_rates(cfg.rates_currencies)
    except Exception as err:  # noqa: BLE001 - brak internetu / NBP niedostępne: spróbujemy później
        log.warning("Kursy NBP: %s", err)
        return False
    if not rates:
        return False
    date = max(r["date"] for r in rates)
    if store and not force and store.get("rates_posted_date") == date:
        return False
    try:
        notifier.send_text(format_rates(rates), topic=cfg.rates_topic, chat_id=cfg.rates_chat_id, silent=True)
    except RuntimeError as err:  # Telegram chwilowo niedostępny: spróbujemy w następnym przebiegu
        log.warning("Kursy NBP: nie udało się wysłać (%s)", err)
        if store:
            store.set("rates_checked_at", "0")
        return False
    if store:
        store.set("rates_posted_date", date)
    log.info("Wysłano kursy NBP z %s", date)
    return True


# --------------------------------------------------------------------------- main loop


VIN_RETRY_REASONS = ("wersja wyposażenia spoza listy", "brak słowa kluczowego", "nieznana moc i brak kodu silnika w nazwie")
QUICK_TOPIC = "⚡ Szybkie strzały"
QUICK_PREFIX = "⚡"  # posty w wątku szybkich strzałów zapisujemy jako wyszukiwanie "⚡<nazwa>"
QUICK_INFO = (
    "ℹ️ <b>⚡ Szybkie strzały</b>\n\n"
    "Tu trafiają <b>nowe oferty ze wszystkich wątków, których aukcja jest za mniej niż {hours} godzin</b> - "
    "żeby nie przegapić okazji, na które jest mało czasu.\n"
    "Każda oferta jest też w wątku swojego modelu (oznaczenie 🔎 #model). Po aukcji znika z obu miejsc.\n"
    "Przyciski działają tak samo: ❤️ Wyślij mi, 🙈 Nie interesuje, 🔢 VIN."
)
POST_ENDED_GRACE_S = 15 * 60  # tyle po czasie aukcji czekamy, zanim usuniemy ofertę, której już nie ma w wynikach
POST_VANISHED_S = 6 * 3600  # oferta bez znanej daty: usuwamy, gdy nie ma jej w wynikach od tylu sekund


KEYBOARD_VERSION = "kb3|"  # kb3: ❤️ Wyślij mi + 🙈 Nie interesuje + 🔢 VIN pod każdą ofertą


def _refresh_key(car: dict[str, Any], search_name: str) -> str:
    """Treść oferty do porównania: edytujemy tylko wtedy, gdy zmieniło się coś widocznego (cena, stan, zgrubny
    czas do aukcji "za ok. X h / dni"). Wersja przycisków: po jej zmianie wszystkie oferty raz dostają nowe przyciski."""
    return KEYBOARD_VERSION + format_car(car, search_name)


def _refresh_post(notifier: Any, store: Store, search: "Search", car: dict[str, Any], now: float) -> bool:
    """Ciche odświeżenie wysłanej oferty, tylko gdy coś się zmieniło. Zwraca True, gdy edytowano."""
    lot = str(car.get("lot"))
    post = store.get_post(search.name, lot)
    if not post or not hasattr(notifier, "edit_car"):
        return False
    left = _seconds_left(car)
    if left is not None:
        post["end_ts"] = now + left
    post["last_seen"] = now
    key = _refresh_key(car, search.name)
    edited = False
    if key != post["key"]:
        try:
            res = notifier.edit_car(post, car, search.name, store.is_watchlisted(lot))
        except RuntimeError as err:
            log.info("Odświeżenie oferty %s: %s", lot, err)
            res = "error"
        if res == "gone":  # ktoś usunął wiadomość ręcznie - przestajemy ją śledzić
            store.drop_post(search.name, lot)
            return False
        if res in ("ok", "same"):
            post["key"] = key
            edited = res == "ok"
            time.sleep(0.5)
            quick = store.get_post(QUICK_PREFIX + search.name, lot)
            if quick and edited:
                try:
                    if notifier.edit_car(quick, car, search.name, store.is_watchlisted(lot)) == "gone":
                        store.drop_post(QUICK_PREFIX + search.name, lot)
                except RuntimeError as err:
                    log.info("Odświeżenie szybkiego strzału %s: %s", lot, err)
    store.save_post(**post)
    return edited


REPOST_AFTER_S = 36 * 3600  # Telegram pozwala botowi usunąć wiadomość tylko do 48 h - wcześniej wysyłamy ją od nowa
REPOST_MAX_PER_PASS = 60  # przy ok. 360 ofertach potrzeba ok. 30 na przebieg; Telegram: ok. 20 wiad./min w grupie
UNDELETABLE = -1.0  # sent_ts: stara wiadomość, której już nie da się usunąć (sprzed odświeżania)


def _repost_due(notifier: Any, store: Store, alive_cars: dict[tuple[str, str], tuple["Search", dict[str, Any]]],
                limit: int = REPOST_MAX_PER_PASS) -> int:
    """Oferty trwające dłużej niż 36 h wysyła od nowa (po cichu, bez powiadomienia) i kasuje starą wiadomość,
    żeby każdą ofertę dało się zawsze usunąć (po zakończeniu aukcji albo "Nie interesuje")."""
    if not hasattr(notifier, "send_car") or not hasattr(notifier, "delete"):
        return 0
    now = time.time()
    due = []
    for (name, lot), (search, car) in alive_cars.items():
        post = store.get_post(name, lot)
        if not post or post.get("sent_ts") == UNDELETABLE or store.get(f"hidden:{lot}"):
            continue
        if now - float(post.get("sent_ts") or 0) > REPOST_AFTER_S:
            due.append((post, search, car))
    # najpierw najnowsze wiadomości: z ofert sprzed tej zmiany (bez daty wysłania) one jeszcze dają się usunąć
    due.sort(key=lambda d: (d[0].get("sent_ts") is not None, -int(d[0]["message_id"])))
    too_old: dict[str, int] = {}  # czat -> id wiadomości, której nie da się usunąć (starsze też nie)
    done = 0
    for post, search, car in due:
        if done >= limit:
            break
        if post.get("sent_ts") is None and int(post["message_id"]) <= too_old.get(str(post["chat"]), -1):
            post["sent_ts"] = UNDELETABLE
            store.save_post(**post)
            continue
        lot = str(post["lot"])
        try:
            info = notifier.send_car(car, search.name, "", in_watchlist=store.is_watchlisted(lot),
                                     topic_id=search.telegram_topic, chat_id=search.telegram_chat_id,
                                     topic_name=search.topic_name(), silent=True)
        except Exception as err:  # noqa: BLE001
            log.info("Ponowne wysłanie oferty %s: %s", lot, err)
            continue
        if not isinstance(info, dict):
            continue
        old = {"chat": {"id": post["chat"]}, "message_id": int(post["message_id"])}
        if notifier.delete(old):
            post.update(info, sent_ts=time.time(), key=_refresh_key(car, search.name))
            store.save_post(**post)
            done += 1
        else:
            err = getattr(notifier, "last_delete_error", "")
            notifier.delete({"chat": {"id": info["chat"]}, "message_id": info["message_id"]})  # nowa - z powrotem
            if "not found" in err:  # ktoś usunął ofertę ręcznie
                store.drop_post(post["search"], lot)
            else:  # starsza niż 48 h - zostaje, przy końcu aukcji zostanie zwinięta
                post["sent_ts"] = UNDELETABLE
                store.save_post(**post)
                too_old[str(post["chat"])] = max(too_old.get(str(post["chat"]), -1), int(post["message_id"]))
        time.sleep(1.5)
    return done


def _cleanup_posts(
    notifier: Any,
    store: Store,
    checked: set[tuple[str, str]],
    alive: set[tuple[str, str]],
    ended: set[tuple[str, str]],
    now: float,
) -> int:
    """Usuwa oferty, których aukcja się skończyła. Tylko dla źródeł, które w tym przebiegu odpowiedziały -
    gdy np. bid.cars blokuje, nie usuwamy niczego tylko dlatego, że nie było wyników."""
    if not hasattr(notifier, "remove_car"):
        return 0
    removed = 0
    for post in sorted(store.all_posts(), key=lambda p: p["search"].startswith(QUICK_PREFIX)):
        key = (post["search"], post["lot"])
        if post["search"].startswith(QUICK_PREFIX):
            main_gone = store.get_post(post["search"][len(QUICK_PREFIX):], post["lot"]) is None
            over = post["end_ts"] is not None and now > post["end_ts"] + POST_ENDED_GRACE_S
            if main_gone or over:
                notifier.remove_car(post)
                store.drop_post(*key)
                removed += 1
                time.sleep(0.5)
            continue
        if (post["search"], post["source"]) not in checked or key in alive:
            continue
        end_ts = post["end_ts"]
        finished = (
            key in ended
            or (end_ts is not None and now > end_ts + POST_ENDED_GRACE_S)
            or now - post["last_seen"] > POST_VANISHED_S
        )
        if not finished:
            continue
        notifier.remove_car(post)
        store.drop_post(*key)
        removed += 1
        time.sleep(0.5)
    return removed


def run_once(cfg: Config, fetcher: Any, notifier: Any, store: Store | None) -> int:
    """Jedno przejście po wszystkich wyszukiwaniach. Zwraca liczbę wysłanych powiadomień."""
    sent = 0
    logged_in = True  # po pierwszym "nie zalogowany" nie próbujemy dalej w tym przebiegu
    bidcars_error: BlockedError | None = None
    if any("bidcars" in s.sources for s in cfg.searches):
        try:
            fetcher.open(cfg.searches[0].page_url())
        except BlockedError as err:  # bid.cars zablokowane - Copart Canada i tak sprawdzamy
            bidcars_error = err
    copart_errors: dict[str, BlockedError] = {}
    iaai_raw: dict[str, list[dict[str, Any]]] = {}  # marka -> auta (jedno pobranie na markę w przebiegu)
    iaai_error: BlockedError | None = None
    seeded_now: list[str] = []  # wyszukiwania zapamiętane po raz pierwszy (bez powiadomień)
    now = time.time()
    checked: set[tuple[str, str]] = set()  # (wyszukiwanie, źródło), które w tym przebiegu się pobrały
    alive: set[tuple[str, str]] = set()  # (wyszukiwanie, lot) wciąż pasujące
    ended: set[tuple[str, str]] = set()  # (wyszukiwanie, lot) oznaczone przez źródło jako zakończone/sprzedane
    refreshed = 0
    alive_cars: dict[tuple[str, str], tuple[Search, dict[str, Any]]] = {}  # do odświeżania ofert przed 48 h
    for search, source in ((s, src) for s in cfg.searches if s.enabled for src in s.sources):
        # bid.cars zawiera już aukcje Copart USA - gdy działa, z Copart bierzemy tylko Kanadę (bez duplikatów)
        copart_ca_only = source == "copart" and "bidcars" in search.sources and bidcars_error is None
        if source == "bidcars":
            if bidcars_error:
                continue
            try:
                cars: Iterable[dict[str, Any]] = list(iter_cars(fetcher, search))
            except BlockedError as err:  # bid.cars przestało odpowiadać w trakcie - reszta źródeł dalej
                bidcars_error = err
                log.error("%s", err)
                continue
        elif source == "iaai_ca":
            if iaai_error or not hasattr(fetcher, "iaai_ca_lots"):
                continue
            # słowa do wyszukiwarki IAAI: z sekcji iaai.keywords (np. Sea-Doo, Waverunner), domyślnie marka
            iaai_kws = [str(k) for k in search.iaai.get("keywords") or []] or [
                search.make if search.make not in ("All", "") else search.model
            ]
            iaai_lots: dict[str, dict[str, Any]] = {}
            for make_kw in iaai_kws:
                if make_kw not in iaai_raw:
                    try:
                        iaai_raw[make_kw] = fetcher.iaai_ca_lots(make_kw)
                    except Exception as err:  # noqa: BLE001 - blokada albo zerwane połączenie: pomijamy IAAI
                        transient = not isinstance(err, BlockedError)
                        if transient:
                            err = BlockedError(f"IAAI Kanada: błąd pobierania ({str(err).splitlines()[0][:150]})")
                        iaai_error = err
                        log.error("%s", err)
                        if _alert_source_error(store, "iaai_ca", transient):
                            notify_once(notifier, store, "iaai_ca_blocked_at", f"⚠️ {html.escape(str(err))}")
                        break
                    time.sleep(1.5)
                for x in iaai_raw[make_kw]:
                    iaai_lots[str(x.get("StockId"))] = x
            if iaai_error:
                continue
            cars = [iaai_to_car(x) for x in iaai_lots.values()]
        else:
            if source in copart_errors or not hasattr(fetcher, "copart_lots"):
                continue
            try:
                # kilka zapytań (copart.queries, np. "sea-doo", "waverunner") albo jedno: marka + model
                raw_by_lot: dict[str, dict[str, Any]] = {}
                for cq in [str(q) for q in search.copart.get("queries") or []] or [search.copart_query()]:
                    for x in fetcher.copart_lots(source, cq, filters=search.copart_filter()):
                        raw_by_lot[str(x.get("ln") or x.get("lotNumberStr") or len(raw_by_lot))] = x
                raw = list(raw_by_lot.values())
                cars = [copart_to_car(x, source) for x in raw]
                if copart_ca_only:
                    cars = [c for c in cars if c.get("_country") == "CAN"]
            except Exception as err:  # noqa: BLE001 - blokada albo zerwane połączenie: pomijamy tylko to źródło
                transient = not isinstance(err, BlockedError)
                if transient:
                    err = BlockedError(f"{SOURCE_LABEL[source]}: błąd pobierania ({str(err).splitlines()[0][:150]})")
                copart_errors[source] = err
                log.error("%s", err)
                if _alert_source_error(store, source, transient):
                    notify_once(notifier, store, f"{source}_blocked_at", f"⚠️ {html.escape(str(err))}")
                continue
            time.sleep(1.5)
        # klucz "zapamiętania" osobno dla każdego źródła (bid.cars zostaje pod samą nazwą, jak dotąd)
        seed_key = search.name if source == "bidcars" else f"{search.name}|{source}"
        seeded = store.is_seeded(seed_key) if store else True
        silent = not seeded and not cfg.notify_on_first_run
        found = new = 0
        for car in cars:
            lot = str(car.get("lot"))
            car["_emoji"] = search.emoji
            ok, _why = search.matches(car)
            if ok or _why in VIN_RETRY_REASONS or _why.startswith("moc"):
                # VIN tylko dla aut, które przeszły resztę filtrów - każdy VIN sprawdzamy raz (pamięć w bazie)
                car["_vin_info"] = decode_vin(car, store)
                if store and has_vin(car):
                    store.set(f"vinraw:{lot}", json.dumps({"vin": car.get("vin") or car.get("_vin"),
                                                          "year": car_year(car), "name": car.get("name")}))
                if car["_vin_info"] and not ok:
                    ok, _why = search.matches(car)
            if search.trim_notes:
                car["_trim_note"] = search.trim_note(car)
            if not ok:
                if str(car.get("search_status") or "").lower() == "ended":
                    ended.add((search.name, lot))
                continue
            found += 1
            alive.add((search.name, lot))
            if store and store.is_seen(search.name, lot):
                refreshed += _refresh_post(notifier, store, search, car, now)
                alive_cars[(search.name, lot)] = (search, car)
                continue
            new += 1
            vin = full_vin(car)
            hidden = bool(  # kliknięto "Nie interesuje" - przy tym aucie albo przy tym samym VIN wcześniej
                store and (store.get(f"hidden:{lot}") or (vin and store.get(f"hidden_vin:{vin}")))
            )
            if not silent and not hidden:
                note = ""
                in_watchlist = bool(store and store.is_watchlisted(lot))
                if source == "bidcars" and cfg.watchlist_for(search):
                    note, logged_in, in_watchlist = watchlist_car(fetcher, notifier, store, lot, logged_in)
                if getattr(notifier, "buttons", False) and note.startswith("❤️"):
                    note = ""  # stan pokazuje przycisk pod ofertą
                info = notifier.send_car(
                    car,
                    search.name,
                    note,
                    in_watchlist=in_watchlist,
                    topic_id=search.telegram_topic,
                    chat_id=search.telegram_chat_id,
                    topic_name=search.topic_name(),
                )
                if store and vin:
                    store.set(f"vin:{lot}", vin)
                if store and isinstance(info, dict):
                    left = _seconds_left(car)
                    store.save_post(
                        search=search.name,
                        lot=lot,
                        source=source,
                        key=_refresh_key(car, search.name),
                        end_ts=now + left if left is not None else None,
                        last_seen=now,
                        sent_ts=time.time(),
                        **info,
                    )
                    # ⚡ Szybkie strzały: nowa oferta, a aukcja za mniej niż doba (albo trwa teraz)
                    if cfg.quick_enabled and (is_live(car) or (left is not None and 0 < left < cfg.quick_hours * 3600)):
                        try:
                            qinfo = notifier.send_car(
                                car, search.name, note, in_watchlist=in_watchlist,
                                chat_id=search.telegram_chat_id, topic_name=QUICK_TOPIC,
                            )
                            if isinstance(qinfo, dict):
                                store.save_post(
                                    search=QUICK_PREFIX + search.name, lot=lot, source=source,
                                    key=_refresh_key(car, search.name),
                                    end_ts=now + left if left is not None else now + 3600, last_seen=now,
                                    sent_ts=time.time(), **qinfo,
                                )
                        except Exception as err:  # noqa: BLE001 - kopia w szybkich strzałach nie może zatrzymać wysyłki
                            log.info("Szybkie strzały %s: %s", lot, err)
                sent += 1
                time.sleep(1)
            if store:
                store.mark_seen(search.name, lot, str(car.get("name")))
        if store and not seeded:
            store.mark_seeded(seed_key)
        checked.add((search.name, source))
        label = f"{search.name} [{'Copart Kanada' if copart_ca_only else SOURCE_LABEL[source]}]"
        if silent:
            log.info("%s: pierwsze uruchomienie - zapamiętano %d aut bez powiadamiania", label, new)
            seeded_now.append(f"{html.escape(search.name)}: {new}")
        else:
            log.info("%s: pasuje %d, nowych %d", label, found, new)
    if seeded_now and store:
        try:
            summary = ("🚀 Bot sprawdził aukcje po raz pierwszy i zapamiętał auta, które już teraz pasują do filtrów:\n"
                       + "\n".join(seeded_now) + "\nOd teraz wysyła tylko nowe auta.")
            if hasattr(notifier, "alert_admins"):
                notifier.alert_admins(summary)
            else:
                notifier.send_text(summary)
        except Exception as err:  # noqa: BLE001
            log.error("Nie udało się wysłać podsumowania: %s", err)
    if store:
        removed = _cleanup_posts(notifier, store, checked, alive, ended, now)
        reposted = _repost_due(notifier, store, alive_cars)
        if refreshed or removed or reposted:
            log.info("Oferty: odświeżono %d, wysłano ponownie (przed 48 h) %d, usunięto zakończonych %d",
                     refreshed, reposted, removed)
        for src in COPART_SITES:
            if src not in copart_errors:
                store.set(f"{src}_blocked_at", "0")
                store.set(f"{src}_transient_errors", "0")
        if iaai_raw and not iaai_error:
            store.set("iaai_ca_blocked_at", "0")
            store.set("iaai_ca_transient_errors", "0")
    if store:
        status = {"bid.cars": str(bidcars_error) if bidcars_error else "ok"}
        for src in COPART_SITES:
            if any(src in s.sources for s in cfg.searches):
                status["Copart Kanada" if src == "copart" else SOURCE_LABEL[src]] = (
                    str(copart_errors[src]) if src in copart_errors else "ok")
        if any("iaai_ca" in s.sources for s in cfg.searches):
            status["IAAI Kanada"] = str(iaai_error) if iaai_error else "ok"
        store.set("status_sources", json.dumps(status, ensure_ascii=False))
    if bidcars_error:
        raise bidcars_error
    return sent


def watchlist_car(
    fetcher: Any, notifier: Any, store: Store | None, lot: str, logged_in: bool
) -> tuple[str, bool, bool]:
    """Dodaje auto do Obserwowanych.

    Zwraca (dopisek do powiadomienia, czy konto jest zalogowane, czy auto jest w Obserwowanych).
    """
    if lot.startswith(("copart-", "copartca-")):
        return "", logged_in, False  # Obserwowane działają tylko na bid.cars
    if store is None:
        return "❤️ (dry-run) dodałbym do Obserwowanych", logged_in, False
    if store.is_watchlisted(lot):
        return "❤️ Już w Obserwowanych", logged_in, True
    if store.get(f"removed:{lot}"):
        return "", logged_in, False  # ktoś usunął je przyciskiem - nie dodajemy ponownie
    if not logged_in:
        return "⚠️ Nie dodano do Obserwowanych - bot nie jest zalogowany", False, False
    try:
        fetcher.add_to_watchlist(lot)
    except NotLoggedInError:
        log.warning("Obserwowane: bot nie jest zalogowany na bid.cars")
        notify_once(
            notifier,
            store,
            "login_notified_at",
            "🔐 Bot nie jest zalogowany na bid.cars, więc nie dodaje aut do Obserwowanych.\n" + LOGIN_HINT,
        )
        return "⚠️ Nie dodano do Obserwowanych - bot nie jest zalogowany", False, False
    except BlockedError:
        raise
    except Exception as err:  # noqa: BLE001 - powiadomienie o aucie i tak wysyłamy
        log.error("Obserwowane %s: %s", lot, err)
        return "⚠️ Nie udało się dodać do Obserwowanych", logged_in, False
    store.mark_watchlisted(lot)
    store.set("login_notified_at", "0")
    time.sleep(1)  # nie zasypujemy serwera zapytaniami
    return "❤️ Dodano do Obserwowanych", True, True


LOGIN_HINT = "Na komputerze z botem uruchom: <code>python watcher.py --login</code> i zaloguj się w oknie."


def _handle_join_request(cjr: dict[str, Any], tg: "Telegram", store: Store) -> None:
    chat = cjr.get("chat") or {}
    chat_id = str(chat.get("id") or "")
    if not tg.community.enabled or not tg.allowed_chat(chat_id):
        return
    user = cjr.get("from") or {}
    user_id = str(user.get("id") or "")
    if not user_id:
        return
    if store.get(f"join:{chat_id}:{user_id}") or store.get(f"join_sent:{chat_id}:{user_id}"):
        return
    user_chat_id = cjr.get("user_chat_id") or user.get("id")
    req_date = float(cjr.get("date") or 0)
    group_title = str(chat.get("title") or chat_id)
    req_meta = json.dumps({"date": int(req_date or time.time()), "user_chat_id": user_chat_id, "group": group_title})

    def _apply_fallback(reason: str) -> None:
        if tg.community.join_fallback == "approve":
            try:
                tg._call("approveChatJoinRequest", {"chat_id": chat_id, "user_id": int(user_id)})
            except RuntimeError as err:
                log.info("approveChatJoinRequest fallback (%s/%s): %s", chat_id, user_id, err)
            store.set(f"join:{chat_id}:{user_id}", "approved_fallback")
            store.set(f"join_req:{chat_id}:{user_id}", "")
        else:
            store.set(f"join_req:{chat_id}:{user_id}", req_meta)
            store.set(f"join_sent:{chat_id}:{user_id}", reason)

    if req_date > 0 and time.time() - req_date > 300:
        _apply_fallback("expired")
        return

    name_escaped = html.escape(str(user.get("first_name") or user.get("username") or "Użytkowniku"))
    group_escaped = html.escape(group_title)
    welcome_txt = tg.community.welcome.format(name=name_escaped, group=group_escaped)
    full_txt = f"{welcome_txt}\n\n{tg.community.rules}"
    markup = {"inline_keyboard": [[{"text": "✅ Akceptuję regulamin", "callback_data": f"join:ok:{chat_id}"}]]}
    try:
        tg._call(
            "sendMessage",
            {
                "chat_id": user_chat_id,
                "text": full_txt,
                "parse_mode": "HTML",
                "disable_web_page_preview": "true",
                "reply_markup": json.dumps(markup, ensure_ascii=False),
            },
        )
        store.set(f"join_sent:{chat_id}:{user_id}", str(int(time.time())))
        store.set(f"join_req:{chat_id}:{user_id}", req_meta)
    except RuntimeError as err:
        log.info("Nie można wysłać powitania do %s (%s): %s", user_id, chat_id, err)
        _apply_fallback("dm_failed")


def _handle_join_accept(cq: dict[str, Any], target_chat_id: str, tg: "Telegram", store: Store) -> None:
    if not tg.allowed_chat(target_chat_id):
        tg.answer(cq["id"], "Ten bot działa tylko w swojej grupie")
        return
    msg = cq.get("message") or {}
    clicker_id = str((cq.get("from") or {}).get("id") or "")
    msg_chat_id = str((msg.get("chat") or {}).get("id") or "")
    if not clicker_id or clicker_id != msg_chat_id:
        tg.answer(cq["id"], "Ten przycisk jest tylko dla osoby składającej prośbę")
        return
    if store.get(f"join:{target_chat_id}:{clicker_id}"):
        tg.answer(cq["id"], "Prośba została już zaakceptowana")
        return
    try:
        tg._call("approveChatJoinRequest", {"chat_id": target_chat_id, "user_id": int(clicker_id)})
    except RuntimeError as err:
        low = str(err).lower()
        if "user_already_participant" not in low and "hide_requester_missing" not in low:
            log.warning("approveChatJoinRequest (%s/%s): %s", target_chat_id, clicker_id, err)
            tg.answer(cq["id"], "Nie udało się zatwierdzić prośby")
            return
    group_name = target_chat_id
    req_raw = store.get(f"join_req:{target_chat_id}:{clicker_id}")
    if req_raw:
        try:
            group_name = str(json.loads(req_raw).get("group") or target_chat_id)
        except ValueError:
            pass
    store.set(f"join:{target_chat_id}:{clicker_id}", str(int(time.time())))
    store.set(f"join_req:{target_chat_id}:{clicker_id}", "")
    tg.answer(cq["id"], "✅ Zaakceptowano!")
    if msg.get("message_id") and msg_chat_id:
        try:
            tg._call(
                "editMessageText",
                {
                    "chat_id": msg_chat_id,
                    "message_id": msg["message_id"],
                    "text": f"✅ Witamy w grupie {html.escape(group_name)}!",
                    "parse_mode": "HTML",
                },
            )
        except RuntimeError as err:
            log.info("editMessageText (join accept): %s", err)


def reject_expired_join_requests(tg: "Telegram", store: Store) -> None:
    """Odrzuca niezaakceptowane prośby o dołączenie starsze niż `join_reject_after_hours`."""
    if not tg.community.enabled or tg.community.join_reject_after_hours <= 0:
        return
    cutoff = time.time() - tg.community.join_reject_after_hours * 3600
    for key, val in store.list_prefix("join_req:"):
        if not val:
            continue
        parts = key.split(":", 2)
        if len(parts) != 3:
            continue
        _, chat_id, user_id = parts
        if store.get(f"join:{chat_id}:{user_id}"):
            store.set(key, "")
            continue
        try:
            req_date = float(json.loads(val).get("date") or 0)
        except (ValueError, TypeError, AttributeError):
            continue
        if req_date > 0 and req_date <= cutoff:
            try:
                tg._call("declineChatJoinRequest", {"chat_id": chat_id, "user_id": int(user_id)})
            except RuntimeError as err:
                log.info("declineChatJoinRequest (%s/%s): %s", chat_id, user_id, err)
            store.set(key, "")
            store.set(f"join_sent:{chat_id}:{user_id}", "rejected")


def handle_callbacks(updates: list[dict[str, Any]], tg: "Telegram", store: Store, make_fetcher: Any) -> None:
    """Obsługuje kliknięcia w przyciski pod ofertami, prośby o dołączenie i komunikaty systemowe."""
    jobs: list[tuple[str, str, dict[str, Any]]] = []
    for u in updates:
        report_new_chat(u, tg)
        if cjr := u.get("chat_join_request"):
            _handle_join_request(cjr, tg, store)
            continue
        if um := u.get("message"):
            if (um.get("chat") or {}).get("type") == "private":
                _handle_private_message(um, tg, store, make_fetcher)
                continue
            if tg.community.enabled and tg.allowed_chat((um.get("chat") or {}).get("id")):
                # komunikaty systemowe: dołączenia/wyjścia oraz "bot zamknął/otworzył temat" (bot zamyka wątki
                # z ofertami, żeby były tylko do odczytu - ten komunikat jest zbędny i zaśmieca wątek)
                if (
                    um.get("new_chat_members")
                    or um.get("left_chat_member")
                    or "forum_topic_closed" in um
                    or "forum_topic_reopened" in um
                    or ("pinned_message" in um and (um.get("from") or {}).get("is_bot"))
                ):
                    tg.delete(um)
            continue
        cq = u.get("callback_query")
        if not cq:
            continue
        data = str(cq.get("data") or "")
        if data.startswith("join:ok:"):
            _handle_join_accept(cq, data[len("join:ok:"):], tg, store)
            continue
        msg = cq.get("message") or {}
        chat_id = (msg.get("chat") or {}).get("id")
        if data.startswith("shp:"):  # karta statku w prywatnym czacie
            _handle_ship_callback(cq, data, tg)
            continue
        if not tg.allowed_chat(chat_id):
            tg.answer(cq["id"], "Ten bot działa tylko w swojej grupie")
            continue
        if data.startswith("fav:"):
            _handle_fav(cq, msg, tg)
            continue
        if data.startswith("vin:"):
            _handle_vin(cq, data[len("vin:"):], tg, store)
            continue
        for prefix, action in (("wl:add:", "add"), ("wl:rm:", "rm"), ("hide:", "hide")):
            if data.startswith(prefix):
                lot = data[len(prefix):]
                break
        else:
            tg.answer(cq["id"], "")
            continue
        if action == "hide" and tg.community.enabled and tg.community.hide_button_admin_only:
            user_id = (cq.get("from") or {}).get("id")
            if not user_id or not tg.is_admin(chat_id, user_id):
                tg.answer(cq["id"], "Tylko administrator może ukrywać oferty")
                continue
        tg.answer(
            cq["id"],
            {"add": "⏳ Dodaję do Obserwowanych…", "rm": "⏳ Usuwam z Obserwowanych…", "hide": "🙈 Ukrywam"}[action],
        )
        jobs.append((action, lot, msg))
    if not jobs:
        return

    needs_browser = any(a in ("add", "rm") or (a == "hide" and store.is_watchlisted(lot)) for a, lot, _ in jobs)
    fetcher = None
    try:
        if needs_browser:
            fetcher = make_fetcher()
            fetcher.__enter__()
            fetcher.open(f"{BASE}/pl/")
        for action, lot, msg in jobs:
            try:
                if action == "add":
                    fetcher.set_watchlist(lot, True)
                    store.mark_watchlisted(lot)
                    store.set(f"removed:{lot}", "")
                    _set_keyboard(tg, msg, toggled_keyboard(msg.get("reply_markup"), lot, True))
                elif action == "rm":
                    fetcher.set_watchlist(lot, False)
                    store.unmark_watchlisted(lot)
                    store.set(f"removed:{lot}", "1")
                    _set_keyboard(tg, msg, toggled_keyboard(msg.get("reply_markup"), lot, False))
                else:
                    if store.is_watchlisted(lot):
                        fetcher.set_watchlist(lot, False)
                        store.unmark_watchlisted(lot)
                        store.set(f"removed:{lot}", "1")
                    store.set(f"hidden:{lot}", "1")
                    if vin := store.get(f"vin:{lot}"):  # to samo auto wystawione ponownie też będzie ukryte
                        store.set(f"hidden_vin:{vin}", "1")
                    for qp in [p for p in store.all_posts() if p["lot"] == lot and p["search"].startswith(QUICK_PREFIX)]:
                        tg.remove_car(qp)  # kopia z ⚡ Szybkich strzałów znika razem z ofertą
                    store.drop_posts_for_lot(lot)
                    if not tg.delete(msg):
                        tg.collapse(msg, "🙈 <b>Ukryte</b> (nie interesuje)")
                log.info("Przycisk: %s %s", action, lot)
            except NotLoggedInError:
                tg.reply(msg, "🔐 Bot nie jest zalogowany na bid.cars. " + LOGIN_HINT)
            except BlockedError:
                raise
            except Exception as err:  # noqa: BLE001
                log.error("Przycisk %s %s: %s", action, lot, err)
                tg.reply(msg, f"⚠️ Nie udało się: {html.escape(str(err))}")
            if needs_browser:
                time.sleep(1)
    except BlockedError as err:
        log.error("Przyciski: %s", err)
        tg.reply(jobs[0][2], "🛡 bid.cars teraz blokuje (Cloudflare) - kliknij ponownie za chwilę.")
    finally:
        if fetcher is not None:
            fetcher.__exit__(None, None, None)


def _url_buttons(markup: dict[str, Any] | None) -> dict[str, Any]:
    """Z klawiatury oferty zostawiamy tylko przyciski-linki (na priv nie ma sensu ❤️ ani 🙈)."""
    rows = [[b for b in row if b.get("url")] for row in (markup or {}).get("inline_keyboard") or []]
    return {"inline_keyboard": [r for r in rows if r]}


def _handle_fav(cq: dict[str, Any], msg: dict[str, Any], tg: "Telegram") -> None:
    """❤️ pod ofertą: bot wysyła tę ofertę klikającemu na prywatny czat."""
    user_id = (cq.get("from") or {}).get("id")
    chat_id = (msg.get("chat") or {}).get("id")
    if not user_id or not msg.get("message_id"):
        tg.answer(cq["id"], "")
        return
    try:
        sent = tg.copy_to_user(user_id, chat_id, int(msg["message_id"]), _url_buttons(msg.get("reply_markup")))
    except RuntimeError as err:
        log.error("❤️ dla %s: %s", user_id, err)
        tg.answer(cq["id"], "⚠️ Nie udało się wysłać, spróbuj za chwilę")
        return
    if sent:
        tg.answer(cq["id"], "❤️ Wysłałem ofertę do Ciebie na prywatny czat z botem")
        log.info("Przycisk: fav %s -> użytkownik %s", (cq.get("data") or "")[4:], user_id)
        return
    # bot nie może sam zacząć rozmowy - otwieramy czat z botem z parametrem, po "Start" oferta przyjdzie od razu
    name = tg.bot_username()
    if name:
        tg.answer_url(cq["id"], f"https://t.me/{name}?start=f{abs(int(chat_id))}_{int(msg['message_id'])}")
    else:
        tg.answer(cq["id"], "Najpierw otwórz czat z botem i kliknij Start, potem kliknij ❤️ jeszcze raz")


def _vin_text_for_lot(lot: str, store: Store | None) -> str | None:
    saved = json.loads((store.get(f"vinraw:{lot}") if store else None) or "null")
    if not saved or not saved.get("vin"):
        return None
    car = {"_vin": saved["vin"], "_year": saved.get("year"), "name": saved.get("name")}
    return vin_details(car, decode_vin(car, store))


def _handle_vin(cq: dict[str, Any], lot: str, tg: "Telegram", store: Store | None) -> None:
    """🔢 VIN pod ofertą: bot wysyła klikającemu na priv dane odczytane z VIN."""
    user_id = (cq.get("from") or {}).get("id")
    text = _vin_text_for_lot(lot, store)
    if not text or not user_id:
        tg.answer(cq["id"], "Brak VIN dla tej oferty")
        return
    try:
        sent = tg.send_dm(user_id, text)
    except RuntimeError as err:
        log.error("🔢 VIN dla %s: %s", user_id, err)
        tg.answer(cq["id"], "⚠️ Nie udało się wysłać, spróbuj za chwilę")
        return
    if sent:
        tg.answer(cq["id"], "🔢 Wysłałem dane z VIN na prywatny czat z botem")
        log.info("Przycisk: vin %s -> użytkownik %s", lot, user_id)
        return
    name = tg.bot_username()
    if name:
        tg.answer_url(cq["id"], f"https://t.me/{name}?start=v_{lot}"[:200])
    else:
        tg.answer(cq["id"], "Najpierw otwórz czat z botem i kliknij Start, potem kliknij 🔢 VIN jeszcze raz")


# /ustaw <wyszukiwanie> <parametr> <wartość>: polska nazwa -> (pole Search, typ)
OVR_PARAMS = {
    "przebieg": ("max_km", int), "km": ("max_km", int), "rocznik": ("year_from", int), "od": ("year_from", int),
    "rocznik_do": ("year_to", int), "do": ("year_to", int), "moc_od": ("hp_from", int), "moc_do": ("hp_to", int),
    "dni": ("max_days_ahead", float),
}
_ORIGINALS: dict[str, dict[str, Any]] = {}


def apply_overrides(cfg: "Config", store: Store | None) -> None:
    """Nakłada zmiany zrobione komendami admina (zapisane w bazie) na wyszukiwania z config.yaml."""
    if store is None:
        return
    for s in cfg.searches:
        orig = _ORIGINALS.setdefault(s.name, {f: getattr(s, f) for f, _ in OVR_PARAMS.values()} | {"enabled": s.enabled})
        for f, v in orig.items():  # najpierw wartości z pliku, potem zmiany
            setattr(s, f, v)
        for f, v in json.loads(store.get(f"ovr:{s.name}") or "{}").items():
            setattr(s, f, v)


def _find_search(cfg: "Config", name: str) -> "Search | None":
    name = name.strip().lower()
    return next((s for s in cfg.searches if s.name.lower() == name), None)


def admin_status_text(cfg: "Config", store: Store | None, ships: Any = None) -> str:
    def ago(key: str) -> str:
        t = float((store.get(key) if store else None) or 0)
        if not t:
            return "jeszcze nie"
        m = int((time.time() - t) // 60)
        return f"{m // 60} h {m % 60} min temu" if m >= 60 else f"{m} min temu"

    lines = ["📊 <b>Status bota</b>", ""]
    nxt = float((store.get("status_next_run") if store else None) or 0)
    lines.append(f"🕐 Ostatnie sprawdzenie: {ago('status_last_run')}"
                 + (f" (wysłano {store.get('status_last_sent') or 0} ofert)" if store and store.get("status_last_ok") else ""))
    if nxt:
        lines.append(f"⏭ Następne: za ok. {max(0, int((nxt - time.time()) // 60))} min (co {cfg.interval_minutes:g} min)")
    src = json.loads((store.get("status_sources") if store else None) or "{}")
    if src:
        lines += ["", "<b>Źródła:</b>"]
        lines += [f"{'✅' if v == 'ok' else '⚠️'} {html.escape(k)}" + ("" if v == "ok" else f": {html.escape(v[:120])}")
                  for k, v in src.items()]
    off = [s.name for s in cfg.searches if not s.enabled]
    changed = [s.name for s in cfg.searches if store and store.get(f"ovr:{s.name}") not in (None, "", "{}")]
    lines += ["", f"🔎 Wyszukiwań: {len(cfg.searches)}" + (f", wyłączone: {html.escape(', '.join(off))}" if off else "")]
    if changed:
        lines.append(f"✏️ Zmienione komendami: {html.escape(', '.join(changed))}")
    lines.append(f"💾 Kopia bazy: {(store.get('backup_date') if store else None) or 'jeszcze nie'}")
    lines.append("🔔 Ostrzeżenia: do administratorów grupy na priv")
    if ships is not None:
        lines.append(ships.status_line())
    elif cfg.ships_enabled:
        lines.append("🚢 Śledzenie statków: wyłączone (brak AISSTREAM_API_KEY w .env)")
    return "\n".join(lines)


def admin_filters_text(cfg: "Config") -> str:
    num = lambda v: f"{int(v) // 1000} tys." if v else "bez limitu"  # noqa: E731
    lines = ["🔎 <b>Wyszukiwania</b> (zmiana: <code>/ustaw nazwa parametr wartość</code>)", ""]
    for s in cfg.searches:
        yr = f"od {s.year_from}" if s.year_from > 1900 else "każdy rocznik"
        bits = [yr, f"km: {num(s.max_km)}"]
        if s.hp_from or s.hp_to:
            bits.append(f"moc {s.hp_from or ''}–{s.hp_to or ''} KM")
        bits.append(f"aukcje: {s.max_days_ahead:g} dni" if s.max_days_ahead else "aukcje: wszystkie")
        lines.append(f"{'⏸' if not s.enabled else s.emoji} <b>{html.escape(s.name)}</b> – {html.escape(', '.join(bits))}")
    lines += ["", "Parametry: <code>przebieg</code>, <code>rocznik</code>, <code>rocznik_do</code>, <code>moc_od</code>, "
              "<code>moc_do</code>, <code>dni</code>. Np. <code>/ustaw Q5 przebieg 100000</code>",
              "Inne: <code>/wylacz Q5</code>, <code>/wlacz Q5</code>, <code>/reset Q5</code>"]
    return "\n".join(lines)


ADMIN_HELP = (
    "🛠 <b>Komendy admina</b>\n"
    "<code>/status</code> – czy wszystko działa, kiedy było i będzie sprawdzanie\n"
    "<code>/filtry</code> – lista wyszukiwań z parametrami\n"
    "<code>/ustaw Q5 przebieg 100000</code> – zmiana parametru (przebieg, rocznik, rocznik_do, moc_od, moc_do, dni)\n"
    "<code>/wylacz Q5</code> / <code>/wlacz Q5</code> – wstrzymaj / wznów wyszukiwanie\n"
    "<code>/reset Q5</code> – wróć do ustawień z pliku\n"
    "<code>/sprawdz</code> – sprawdź aukcje teraz\n"
    "🔔 Ostrzeżenia o problemach przychodzą automatycznie do administratorów na priv\n"
    "<code>/vin NUMER</code> – sprawdź VIN\n"
    "<code>/ship NAZWA</code> / <code>/statki</code> – śledzenie statków (dla wszystkich); stan AIS w /status"
)


def handle_admin_command(text: str, user_id: Any, tg: "Telegram", store: Store | None) -> bool:
    """Komendy admina w prywatnym czacie. True, gdy to była komenda admina (obsłużona albo odrzucona)."""
    cmd, _, rest = text.strip().partition(" ")
    cmd = cmd.lower().split("@")[0]
    if cmd not in ("/admin", "/pomoc", "/status", "/filtry", "/ustaw", "/wylacz", "/wlacz", "/reset", "/sprawdz", "/alerty"):
        return False
    cfg = getattr(tg, "cfg", None)
    if not tg.is_admin(tg.chat_id, user_id):
        tg.send_private(user_id, "🔒 Ta komenda jest tylko dla administratorów grupy.")
        return True
    if cfg is None or store is None:
        tg.send_private(user_id, "⚠️ Bot jeszcze się uruchamia - spróbuj za chwilę.")
        return True
    if cmd in ("/admin", "/pomoc"):
        tg.send_private(user_id, ADMIN_HELP)
    elif cmd == "/status":
        tg.send_private(user_id, admin_status_text(cfg, store, getattr(tg, "ships", None)))
    elif cmd == "/filtry":
        tg.send_private(user_id, admin_filters_text(cfg))
    elif cmd == "/sprawdz":
        store.set("force_check", "1")
        tg.send_private(user_id, "🔄 Zaczynam sprawdzanie aukcji (pełne przejście trwa ok. 15-20 min).")
    elif cmd == "/alerty":
        tg.send_private(user_id, "🔔 Ostrzeżenia (blokada źródła, wylogowanie, błąd bota) przychodzą automatycznie "
                                 "do wszystkich administratorów grupy na priv - nic nie trzeba włączać.")
    else:
        words = rest.split()
        if cmd == "/ustaw":
            if len(words) < 3:
                tg.send_private(user_id, "Użycie: <code>/ustaw nazwa parametr wartość</code>, np. <code>/ustaw Q5 przebieg 100000</code>")
                return True
            name, param, value = " ".join(words[:-2]), words[-2].lower(), words[-1]
        else:
            name, param, value = rest, "", ""
        search = _find_search(cfg, name)
        if search is None:
            tg.send_private(user_id, f"Nie znam wyszukiwania <b>{html.escape(name)}</b>. Lista: <code>/filtry</code>")
            return True
        ovr = json.loads(store.get(f"ovr:{search.name}") or "{}")
        if cmd == "/ustaw":
            if param not in OVR_PARAMS:
                tg.send_private(user_id, "Nieznany parametr. Dostępne: " + ", ".join(sorted(set(OVR_PARAMS))))
                return True
            field_name, typ = OVR_PARAMS[param]
            try:
                ovr[field_name] = None if value.lower() in ("brak", "bez", "-", "0") and field_name != "year_from" else typ(value.replace(" ", ""))
            except ValueError:
                tg.send_private(user_id, f"Wartość <b>{html.escape(value)}</b> musi być liczbą.")
                return True
            msg = f"✅ <b>{html.escape(search.name)}</b>: {param} = {html.escape(value)}. Obowiązuje od najbliższego sprawdzenia."
        elif cmd == "/reset":
            ovr = {}
            msg = f"↩️ <b>{html.escape(search.name)}</b>: przywrócone ustawienia z pliku."
        else:
            ovr["enabled"] = cmd == "/wlacz"
            msg = f"{'▶️ Wznowione' if cmd == '/wlacz' else '⏸ Wstrzymane'}: <b>{html.escape(search.name)}</b>."
        store.set(f"ovr:{search.name}", json.dumps(ovr))
        apply_overrides(cfg, store)
        try:  # przypięty opis filtra w wątku od razu po zmianie
            tg.ensure_info(search.topic_name(), search.describe(), search.telegram_chat_id)
        except Exception as err:  # noqa: BLE001
            log.info("Opis wątku po zmianie: %s", err)
        log.info("Admin %s: %s", user_id, text.strip())
        tg.send_private(user_id, msg)
    return True


BIDFAX_SEARCH = "https://en.bidfax.info/index.php?do=search&subaction=search&story={vin}"


def vin_auction_history(vin: str, make_fetcher: Any) -> list[dict[str, Any]]:
    """Aukcje tego VIN w bid.cars (przez przeglądarkę bota, z jej zalogowanym kontem): trwające oraz -
    jeśli konto widzi archiwum - zakończone z ceną sprzedaży."""
    if make_fetcher is None:
        return []
    out: dict[str, dict[str, Any]] = {}
    fetcher = make_fetcher()
    with fetcher:
        fetcher.open(f"{BASE}/pl/")
        for status in ("All", "Ended"):
            params = {"search-type": "typing", "query": vin, "status": status}
            try:
                data = fetcher.get_json(f"{BASE}{API_PATH}?{urllib.parse.urlencode(params)}")
            except BlockedError as err:
                log.info("/vin %s (%s): %s", vin, status, err)
                continue
            for car in data.get("data") or []:
                if str(car.get("vin") or "").upper() == vin:
                    out.setdefault(str(car.get("lot")), car)
    return list(out.values())


def vin_command_text(vin: str, store: Store | None, make_fetcher: Any) -> str:
    """Odpowiedź na /vin <VIN> w prywatnym czacie: dane z VIN + historia aukcji + linki do sprawdzenia."""
    e = html.escape
    car = {"vin": vin}
    lines = [vin_details(car, decode_vin(car, store))]
    try:
        history = vin_auction_history(vin, make_fetcher)
    except Exception as err:  # noqa: BLE001 - bid.cars chwilowo niedostępne
        log.info("/vin %s: historia z bid.cars: %s", vin, err)
        history = None
    lines += ["", "📈 <b>Aukcje tego auta (bid.cars):</b>"]
    if history is None:
        lines.append("bid.cars chwilowo nie odpowiada - spróbuj później.")
    elif not history:
        lines.append("brak w bid.cars (ani trwającej aukcji, ani zakończonych widocznych dla konta bota).")
    for c in history or []:
        status = str(c.get("search_status") or c.get("status") or "").lower()
        when = (c.get("prebid_close_time_lang") or {}).get("pl") or ""
        if c.get("final_bid_formatted") or c.get("final_bid"):
            price = f"💰 sprzedane / ostatnia oferta: <b>{e(str(c.get('final_bid_formatted') or c.get('final_bid')))}</b>"
        elif status in ("active", "live"):
            price = f"🟢 aukcja trwa, oferta {e(str(c.get('prebid_price') or '-'))}"
        else:
            price = f"⚪ {e(status or 'zakończona')}"
        lines.append(f"• {e(str(c.get('name_long') or c.get('name') or ''))}\n  {price}" + (f" · {e(when)}" if when else "")
                     + f'\n  <a href="{e(lot_url(c))}">Otwórz ofertę</a>')
    lines += ["", "🔗 <b>Sprawdź też sam:</b> "
              f'<a href="{BIDFAX_SEARCH.format(vin=vin)}">bidfax</a> · '
              f'<a href="{BASE}/pl/search/results?search-type=typing&query={vin}&status=All">bid.cars</a>']
    return "\n".join(lines)


def _handle_private_message(
    um: dict[str, Any], tg: "Telegram", store: Store | None = None, make_fetcher: Any = None
) -> None:
    """Prywatny czat z botem: /start (także z linku po kliknięciu ❤️)."""
    text = str(um.get("text") or "").strip()
    user_id = (um.get("from") or {}).get("id") or (um.get("chat") or {}).get("id")
    low = text.lower().split("@")[0]
    if text.startswith("/") and handle_admin_command(text, user_id, tg, store):
        return
    if low.startswith("/ship") or low.startswith("/statek"):
        _handle_ship_command(text.split(None, 1)[1] if len(text.split(None, 1)) > 1 else "", user_id, tg)
        return
    if low.startswith("/statki"):
        ships = getattr(tg, "ships", None)
        if ships is None:
            tg.send_private(user_id, SHIPS_OFF_TEXT)
            return
        txt, kb = ships.list_text(user_id)
        tg.send_kb(user_id, txt, kb)
        return
    if text.lower().startswith("/vin"):
        vin = re.sub(r"[^A-Z0-9]", "", text[4:].upper())
        if len(vin) != 17:
            tg.send_private(user_id, "🔢 Napisz: <code>/vin</code> i 17-znakowy numer VIN, np.\n"
                                     "<code>/vin YV4L12UM7T2816678</code>")
            return
        tg.send_private(user_id, f"⏳ Sprawdzam VIN <code>{vin}</code>…")
        tg.send_dm(user_id, vin_command_text(vin, store, make_fetcher))
        log.info("/vin %s -> użytkownik %s", vin, user_id)
        return
    if not text.startswith("/start"):
        return
    arg = text[len("/start"):].strip()
    if arg.startswith("v_"):  # z przycisku 🔢 VIN
        vin_text = _vin_text_for_lot(arg[2:], store)
        tg.send_private(user_id, vin_text or "⚠️ Nie znalazłem VIN dla tej oferty.")
        return
    m = re.fullmatch(r"f(\d+)_(\d+)", arg)
    if m:
        from_chat = f"-{m.group(1)}"
        if tg.allowed_chat(from_chat):
            try:
                if tg.copy_to_user(user_id, from_chat, int(m.group(2)), None):
                    log.info("Przycisk: fav (start) -> użytkownik %s", user_id)
                    return
            except RuntimeError as err:
                log.info("/start fav: %s", err)
                tg.send_private(user_id, "⚠️ Tej oferty nie ma już w grupie (mogła się zakończyć).")
                return
    tg.send_private(
        user_id,
        "👋 Cześć! Tutaj będę wysyłać oferty, przy których klikniesz ❤️ <b>Wyślij mi</b> w grupie.\n"
        "🔢 Możesz też sprawdzić dowolny VIN: napisz <code>/vin</code> i numer, np. <code>/vin YV4L12UM7T2816678</code>.\n"
        "🚢 Gdzie płynie Twoje auto: <code>/ship</code> i nazwa statku albo IMO (więcej: <code>/ship</code>).\n"
        "🛠 Administratorzy grupy: <code>/admin</code> - lista komend.",
    )


SHIPS_OFF_TEXT = "🚢 Śledzenie statków nie jest jeszcze włączone - administrator musi dodać klucz aisstream.io."


def _send_ship_card(tg: "Telegram", user_id: Any, mmsi: str, with_map: bool = True) -> None:
    txt, kb, loc = tg.ships.card(mmsi, user_id)
    if with_map and loc:
        tg.send_location(user_id, loc[0], loc[1])
    tg.send_kb(user_id, txt, kb)


def _handle_ship_command(arg: str, user_id: Any, tg: "Telegram") -> None:
    """/ship <nazwa | IMO | MMSI | kontener> w prywatnym czacie."""
    ships = getattr(tg, "ships", None)
    if ships is None:
        tg.send_private(user_id, SHIPS_OFF_TEXT)
        return
    from ships import SHIP_HELP

    kind, found = ships.find(arg)
    log.info("/ship %r (%s, wyników %d) -> użytkownik %s", arg[:40], kind, len(found), user_id)
    if kind == "empty":
        tg.send_private(user_id, SHIP_HELP)
    elif kind == "container":
        tg.send_private(user_id, (
            f"📦 <code>{html.escape(arg.strip().upper())}</code> to numer kontenera. Śledzenie po numerze kontenera "
            "wymaga danych armatora (Maersk, MSC, Hapag-Lloyd…) – tej opcji jeszcze nie ma.\n"
            "Zapytaj spedytora o <b>nazwę statku</b> albo <b>numer IMO</b> (są w dokumencie B/L) i napisz "
            "<code>/ship NAZWA</code>."))
    elif kind == "mmsi":
        _send_ship_card(tg, user_id, found[0]["mmsi"])
    elif not found:
        what = "o tym numerze IMO" if kind == "imo" else "o tej nazwie"
        tg.send_private(user_id, (
            f"🔎 Nie znam jeszcze statku {what}. Bot uczy się statków z sygnałów AIS – statek musi choć raz "
            "przepłynąć w zasięgu stacji brzegowej, a dane nadaje co kilka minut. Spróbuj za jakiś czas albo podaj "
            "<b>MMSI</b> (9 cyfr, np. z VesselFinder) – po MMSI mogę śledzić od razu."))
    elif len(found) == 1:
        _send_ship_card(tg, user_id, found[0]["mmsi"])
    else:
        tg.send_kb(user_id, f"🔎 Znalazłem {len(found)} statków – wybierz:", ships.choices_keyboard(found))


def _handle_ship_callback(cq: dict[str, Any], data: str, tg: "Telegram") -> None:
    """Przyciski przy karcie statku: shp:v (pokaż/odśwież), shp:f (śledź), shp:u (przestań)."""
    ships = getattr(tg, "ships", None)
    user_id = (cq.get("from") or {}).get("id")
    msg = cq.get("message") or {}
    if ships is None or not user_id:
        tg.answer(cq["id"], "Śledzenie statków jest wyłączone")
        return
    _, action, mmsi = (data.split(":", 2) + ["", ""])[:3]
    if not re.fullmatch(r"\d{9}", mmsi):
        tg.answer(cq["id"], "")
        return
    try:
        if action == "f":
            tg.answer(cq["id"], ships.follow(user_id, mmsi))
        elif action == "u":
            tg.answer(cq["id"], ships.unfollow(user_id, mmsi))
        else:
            tg.answer(cq["id"], "")
        txt, kb, loc = ships.card(mmsi, user_id)
        if action == "v" and not str(msg.get("text") or "").startswith("🚢"):  # wybór z listy -> nowa karta z mapą
            _send_ship_card(tg, user_id, mmsi)
        elif msg.get("message_id"):
            tg.edit_kb(msg["chat"]["id"], msg["message_id"], txt, kb)
    except RuntimeError as err:
        log.info("Przycisk statku %s: %s", data, err)


def report_new_chat(update: dict[str, Any], tg: "Telegram") -> None:
    """Gdy ktoś doda bota do grupy, bot pisze adminom na priv jej nazwę i ID do wpisania w config.yaml."""
    mcm = update.get("my_chat_member")
    if not mcm:
        return
    chat = mcm.get("chat") or {}
    status = (mcm.get("new_chat_member") or {}).get("status")
    if status not in ("member", "administrator") or tg.allowed_chat(chat.get("id")):
        return
    title = html.escape(str(chat.get("title") or chat.get("id")))
    tg.alert_admins(
        f"➕ Bot dodany do grupy <b>{title}</b>.\n"
        f"ID grupy: <code>{chat.get('id')}</code>\n"
        "Wpisz je w config.yaml jako <code>telegram_chat_id</code> w wyszukiwaniach dla tej grupy "
        "i zrestartuj bota. Pamiętaj: włączone Tematy i bot jako administrator."
    )


def _set_keyboard(tg: "Telegram", msg: dict[str, Any], markup: dict[str, Any]) -> None:
    try:
        tg.set_keyboard(msg, markup)
    except RuntimeError as err:  # np. "message is not modified" przy podwójnym kliknięciu
        log.info("editMessageReplyMarkup: %s", err)


def wait_for_clicks(
    tg: "Telegram",
    store: Store,
    make_fetcher: Any,
    seconds: float,
    periodic: Any = None,
    periodic_every_s: float = 0,
) -> None:
    """Czeka do następnego sprawdzenia, w tym czasie od razu obsługuje kliknięcia w przyciski.

    `periodic` (np. kursy NBP, statki) uruchamia co `periodic_every_s` sekund w tym czasie.
    """
    deadline = time.time() + seconds
    next_periodic = time.time() + periodic_every_s if periodic and periodic_every_s > 0 else None
    while (left := deadline - time.time()) > 1:
        if store is not None and store.get("force_check") == "1":  # admin: /sprawdz
            store.set("force_check", "0")
            log.info("Wymuszone sprawdzenie (komenda /sprawdz)")
            return
        if next_periodic is not None and time.time() >= next_periodic:
            try:
                periodic()
            except Exception:  # noqa: BLE001 - nie przerywamy czekania na kliknięcia
                log.exception("Okresowe sprawdzenie")
            next_periodic = time.time() + periodic_every_s
            continue
        try:
            timeout = min(50, left) if next_periodic is None else min(50, left, max(1, next_periodic - time.time()))
            updates = tg.get_updates(timeout=int(max(1, timeout)))
            if updates:
                handle_callbacks(updates, tg, store, make_fetcher)
            reject_expired_join_requests(tg, store)
        except Exception as err:  # noqa: BLE001 - brak internetu itp., nie chcemy przerywać pętli
            log.warning("Telegram (przyciski): %s", err)
            time.sleep(min(30, max(0, deadline - time.time())))


def maybe_backup(store: Store | None, data_dir: Path, notifier: Any = None, keep_days: int = 14) -> None:
    """Raz dziennie kopia bazy bota do data/backups (14 ostatnich dni); raz w tygodniu plik idzie adminom na priv."""
    if store is None:
        return
    today = datetime.now().strftime("%Y-%m-%d")
    if store.get("backup_date") == today:
        return
    folder = data_dir / "backups"
    folder.mkdir(parents=True, exist_ok=True)
    target = folder / f"seen-{today}.db"
    dst = sqlite3.connect(target)
    with dst:
        store.db.backup(dst)
    dst.close()
    for old in sorted(folder.glob("seen-*.db"))[:-keep_days]:
        old.unlink(missing_ok=True)
    store.set("backup_date", today)
    log.info("Kopia zapasowa bazy: %s", target)
    if notifier is not None and hasattr(notifier, "send_document") and time.time() - float(store.get("backup_sent_at") or 0) > 7 * 86400:
        for uid in (notifier.group_admins() if hasattr(notifier, "group_admins") else alert_subscribers(store)):
            try:
                notifier.send_document(uid, target, f"💾 Cotygodniowa kopia bazy bota ({today})")
            except Exception as err:  # noqa: BLE001
                log.info("Kopia do %s: %s", uid, err)
        store.set("backup_sent_at", str(time.time()))


def alert_subscribers(store: Store | None) -> list[str]:
    return [str(x) for x in json.loads((store.get("alert_subs") if store else None) or "[]")]


def _alert_source_error(store: Store | None, source: str, transient: bool) -> bool:
    """Czy ostrzec adminów o błędzie źródła. Chwilowy błąd sieci (zerwane połączenie, przeładowana strona)
    zgłaszamy dopiero, gdy powtórzy się w dwóch sprawdzeniach z rzędu - pojedynczy zwykle mija sam."""
    if not transient or store is None:
        return True
    n = int(store.get(f"{source}_transient_errors") or 0) + 1
    store.set(f"{source}_transient_errors", str(n))
    return n >= 2


def notify_once(notifier: Any, store: Store | None, key: str, text: str, every_s: float = 6 * 3600) -> None:
    """Wysyła ostrzeżenie najwyżej raz na `every_s` sekund, żeby nie spamować - administratorom grupy na priv."""
    if store is None:
        notifier.send_text(text)
        return
    last = float(store.get(key) or 0)
    if time.time() - last > every_s:
        try:
            if hasattr(notifier, "alert_admins"):
                notifier.alert_admins(text)  # ostrzeżenia tylko do administratorów, na priv
            else:
                notifier.send_text(text)
            store.set(key, str(time.time()))
        except Exception as e:  # noqa: BLE001
            log.error("Nie udało się wysłać ostrzeżenia: %s", e)


def notify_blocked_once(notifier: Any, store: Store, err: Exception) -> None:
    """Powiadamia o blokadzie maksymalnie raz na 6 godzin, żeby nie spamować."""
    notify_once(
        notifier, store, "blocked_notified_at", f"⚠️ bid.cars watcher nie może pobrać danych: {html.escape(str(err))}"
    )


def make_challenge_alert(notifier: Any, store: Store | None, wait_minutes: float) -> Any:
    def alert() -> None:
        notify_once(
            notifier,
            store,
            "challenge_notified_at",
            "🛡 bid.cars (Cloudflare) prosi o weryfikację „czy jesteś człowiekiem”.\n"
            f"Kliknij ją w oknie przeglądarki na komputerze z botem (np. przez RustDesk z telefonu). "
            f"Czekam {wait_minutes:.0f} min.",
            every_s=30 * 60,
        )

    return alert


def list_chats(token: str) -> int:
    """Wypisuje grupy/kanały, z których bot dostał ostatnio jakąś aktywność (bez potwierdzania aktualizacji)."""
    if not token:
        print("Brak TELEGRAM_BOT_TOKEN w .env")
        return 1
    url = f"https://api.telegram.org/bot{token}/getUpdates?" + urllib.parse.urlencode(
        {"allowed_updates": json.dumps(["message", "my_chat_member", "callback_query", "channel_post"])}
    )
    try:
        with urllib.request.urlopen(url, timeout=30) as r:
            data = json.loads(r.read())
    except urllib.error.HTTPError as err:
        body = json.loads(err.read() or b"{}")
        print(f"Telegram: {err.code} {body.get('description')} (sprawdź token w .env)")
        return 1
    chats: dict[str, dict[str, Any]] = {}
    for u in data.get("result") or []:
        for key in ("message", "my_chat_member", "channel_post"):
            chat = (u.get(key) or {}).get("chat")
            if chat:
                chats[str(chat["id"])] = chat
        cq = (u.get("callback_query") or {}).get("message") or {}
        if cq.get("chat"):
            chats[str(cq["chat"]["id"])] = cq["chat"]
    groups = {k: c for k, c in chats.items() if c.get("type") in ("group", "supergroup", "channel")}
    if not groups:
        print("Bot nie widzi jeszcze żadnej grupy. Dodaj go do grupy, napisz w niej coś (np. test) i uruchom ponownie.")
        print("Jeśli bot już działa w tle, odbiera wiadomości pierwszy - wtedy ID nowej grupy poda w wątku ⚠️ Alerty.")
        return 1
    print("Grupy, w których jest bot:")
    for cid, c in groups.items():
        forum = " (Tematy włączone ✅)" if c.get("is_forum") else " (Tematy wyłączone - włącz w ustawieniach grupy)"
        print(f"  {c.get('title') or '?'}: TELEGRAM_CHAT_ID={cid}{forum if c.get('type') != 'channel' else ' (kanał)'}")
    return 0


def main(argv: Iterable[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("-c", "--config", default="config.yaml", type=Path)
    ap.add_argument("--once", action="store_true", help="jedno sprawdzenie i koniec")
    ap.add_argument("--dry-run", action="store_true", help="wypisz w konsoli, nie wysyłaj i nie zapisuj")
    ap.add_argument("--fixture", type=Path, help="użyj zapisanej odpowiedzi API zamiast bid.cars")
    ap.add_argument("--test-telegram", action="store_true", help="wyślij wiadomość testową i zakończ")
    ap.add_argument("--login", action="store_true", help="otwórz okno i zaloguj się na bid.cars (dla Obserwowanych)")
    ap.add_argument("--verify", metavar="URL", help="otwórz stronę w oknie bota (weryfikację klikasz sam) i zapisz próbkę")
    ap.add_argument("--chats", action="store_true", help="pokaż grupy, w których jest bot, z ich ID (do .env/config)")
    ap.add_argument("--rates", action="store_true", help="wyślij teraz kursy walut NBP i zakończ")
    ap.add_argument(
        "--notify-existing",
        action="store_true",
        help="wyślij też auta, które już teraz pasują (zapomina listę widzianych; zwykle z --once)",
    )
    ap.add_argument("-v", "--verbose", action="store_true")
    args = ap.parse_args(list(argv) if argv is not None else None)

    logging.basicConfig(
        level=logging.DEBUG if args.verbose else logging.INFO,
        format="%(asctime)s %(levelname)s %(message)s",
    )
    load_dotenv()
    cfg = load_config(args.config)

    if args.login:
        return interactive_login(cfg.data_dir / "browser-profile", browser_channel=cfg.browser_channel)

    if args.verify:
        cfg.data_dir.mkdir(parents=True, exist_ok=True)
        return interactive_verify(cfg.data_dir / "browser-profile", cfg.data_dir, args.verify, browser_channel=cfg.browser_channel)

    if args.chats:
        return list_chats(cfg.telegram_token)

    if args.test_telegram:
        tg = Telegram(cfg.telegram_token, cfg.telegram_chat_id)
        tg.extra_chats = {s.telegram_chat_id for s in cfg.searches if s.telegram_chat_id}
        if cfg.rates_chat_id:
            tg.extra_chats.add(cfg.rates_chat_id)
        tg.send_text("✅ bid.cars watcher działa", topic=None)
        print("Wysłano wiadomość testową")
        # uprawnienia bota w każdej grupie
        try:
            me = tg._call("getMe", {})["result"]
        except RuntimeError as err:
            print(f"Nie udało się pobrać danych bota: {err}")
            return 0
        for chat_id in tg.all_chats():
            try:
                member = tg._call("getChatMember", {"chat_id": chat_id, "user_id": me["id"]})["result"]
                chat = tg._call("getChat", {"chat_id": chat_id})["result"]
            except RuntimeError as err:
                print(f"\nGrupa {chat_id}: nie udało się sprawdzić uprawnień ({err})")
                continue
            title = chat.get("title") or chat_id
            print(f"\nGrupa: {title} ({chat_id})")
            admin = member.get("status") in ("administrator", "creator")
            checks = [
                ("Tematy włączone w grupie", bool(chat.get("is_forum"))),
                ("Bot jest administratorem", admin),
                ("Zarządzanie tematami (can_manage_topics)", admin and bool(member.get("can_manage_topics"))),
                ("Usuwanie wiadomości (can_delete_messages)", admin and bool(member.get("can_delete_messages"))),
                ("Przypinanie wiadomości (can_pin_messages)", admin and bool(member.get("can_pin_messages"))),
                ("Dodawanie użytkowników (can_invite_users)", admin and bool(member.get("can_invite_users"))),
            ]
            for label, ok in checks:
                print(f"  {'✅' if ok else '❌'} {label}")
            if not all(ok for _, ok in checks):
                print("  Popraw brakujące uprawnienia w ustawieniach tej grupy.")
        return 0

    store = None if args.dry_run else Store(cfg.data_dir / "seen.db")
    if args.notify_existing:
        cfg.notify_on_first_run = True
        if store:  # wątki Telegrama (kv) zostają, zapominamy tylko widziane auta
            store.db.execute("DELETE FROM seen")
            store.db.execute("DELETE FROM seeded")
            store.db.commit()
    notifier: Any = (
        ConsoleNotifier()
        if args.dry_run
        else Telegram(
            cfg.telegram_token,
            cfg.telegram_chat_id,
            store=store,
            topics=cfg.telegram_topics,
            buttons=cfg.telegram_buttons,
            watch_button=cfg.telegram_watch_button,
            community=cfg.community,
            rates_topic=cfg.rates_topic,
        )
    )
    if isinstance(notifier, Telegram):
        notifier.extra_chats = {s.telegram_chat_id for s in cfg.searches if s.telegram_chat_id}
        notifier.car_topics = {s.topic_name() for s in cfg.searches}
        notifier.cfg = cfg  # dla komend admina (/status, /ustaw...)
        notifier.ships = None
        if cfg.ships_enabled and cfg.ships_api_key and not args.dry_run and not args.once:
            try:
                from ships import ShipTracker

                notifier.ships = ShipTracker(cfg.ships_api_key, cfg.data_dir / "ships.db",
                                             max_per_user=cfg.ships_max_per_user, daily_hour=cfg.ships_daily_hour)
                notifier.ships.start()
            except Exception:  # noqa: BLE001 - statki nie mogą zatrzymać bota z aukcjami
                log.exception("Śledzenie statków: nie udało się uruchomić")
                notifier.ships = None
        if not args.dry_run:
            try:  # menu komend w prywatnym czacie z botem
                cmds = [{"command": "vin", "description": "Sprawdź VIN"}]
                if notifier.ships is not None:
                    cmds = [{"command": "ship", "description": "Gdzie jest statek z moim autem"},
                            {"command": "statki", "description": "Moje śledzone statki"}] + cmds
                notifier._call("setMyCommands", {"commands": json.dumps(cmds),
                                                 "scope": json.dumps({"type": "all_private_chats"})})
            except RuntimeError as err:
                log.info("setMyCommands: %s", err)
        if cfg.quick_enabled:
            notifier.car_topics.add(QUICK_TOPIC)
        if not args.dry_run:
            for chat in notifier.all_chats():  # ostrzeżenia idą teraz do adminów na priv - wątek Alerty niepotrzebny
                notifier.delete_saved_topic(ALERTS_TOPIC, chat)
        apply_overrides(cfg, store)
        if cfg.rates_chat_id:
            notifier.extra_chats.add(cfg.rates_chat_id)
        try:
            notifier.setup_community()
        except Exception:  # noqa: BLE001 - nie blokujemy startu przy chwilowym błędzie sieci
            log.exception("Błąd konfiguracji wątków społeczności")
        # wątek każdego wyszukiwania ("🚗 XC60", "🚗 GLC"...) od razu przy starcie, a nie dopiero przy 1. ofercie
        if not args.dry_run:
            for s in cfg.searches:
                if s.telegram_topic is None:
                    try:
                        notifier.rename_topic(f"🚗 {s.name}", s.topic_name(), s.telegram_chat_id)
                        notifier.topic_id(s.topic_name(), s.telegram_chat_id)
                        notifier.ensure_info(s.topic_name(), s.describe(), s.telegram_chat_id)
                    except Exception as err:  # noqa: BLE001
                        log.warning("Nie udało się założyć wątku %r: %s", s.name, err)
            if cfg.quick_enabled:
                try:
                    notifier.topic_id(QUICK_TOPIC)
                    notifier.ensure_info(QUICK_TOPIC, QUICK_INFO.format(hours=f"{cfg.quick_hours:g}"))
                except Exception as err:  # noqa: BLE001
                    log.warning("Nie udało się założyć wątku %r: %s", QUICK_TOPIC, err)

    if args.rates:
        sent = maybe_post_rates(cfg, notifier, store, force=True)
        print("Wysłano kursy NBP" if sent else "Nie udało się pobrać kursów NBP (sprawdź internet)")
        return 0 if sent else 1

    def make_fetcher() -> Any:
        if args.fixture:
            return FixtureFetcher(args.fixture)
        return BrowserFetcher(
            cfg.data_dir / "browser-profile",
            headless=cfg.headless,
            browser_channel=cfg.browser_channel,
            on_challenge=make_challenge_alert(notifier, store, cfg.challenge_wait_minutes),
            challenge_wait_s=cfg.challenge_wait_minutes * 60,
        )

    while True:
        try:
            fetcher = make_fetcher()
            with fetcher:
                sent = run_once(cfg, fetcher, notifier, store)
            log.info("Gotowe, wysłano %d powiadomień", sent)
            if store:
                store.set("blocked_notified_at", "0")
                store.set("challenge_notified_at", "0")
                store.set("status_last_ok", str(time.time()))
                store.set("status_last_sent", str(sent))
        except BlockedError as err:
            log.error("%s", err)
            if store:
                notify_blocked_once(notifier, store, err)
            if args.once:
                return 2
        except Exception as err:  # noqa: BLE001 - w pętli serwerowej nie chcemy umierać na pojedynczym błędzie
            log.exception("Błąd podczas sprawdzania")
            notify_once(notifier, store, "pass_failed_at",
                        f"⚠️ Sprawdzanie aukcji przerwane błędem: <code>{html.escape(str(err)[:300])}</code>")
            if args.once:
                return 1
        if store:
            store.set("status_last_run", str(time.time()))
            store.set("status_next_run", str(time.time() + cfg.interval_minutes * 60))
            try:
                maybe_backup(store, cfg.data_dir, notifier)
            except Exception:  # noqa: BLE001
                log.exception("Kopia zapasowa bazy")
        try:
            maybe_post_rates(cfg, notifier, store)
        except Exception:  # noqa: BLE001 - kursy nie mogą zatrzymać szukania aut
            log.exception("Kursy NBP")
        if args.once:
            return 0
        if isinstance(notifier, Telegram) and cfg.telegram_buttons and store:
            def periodic_check() -> None:  # kursy NBP i statki między pełnymi sprawdzeniami
                try:
                    maybe_post_rates(cfg, notifier, store)  # nowe kursy NBP (ok. 12:00) bez czekania 3 h
                except Exception:  # noqa: BLE001
                    log.exception("Kursy NBP")
                if notifier.ships is not None:
                    try:  # statki: zmiany ETA / portu, dopłynięcie, brak sygnału + raport dzienny
                        notifier.ships.check_changes(notifier.send_dm_safe)
                        notifier.ships.daily_summary(notifier.send_dm_safe)
                    except Exception:  # noqa: BLE001
                        log.exception("Śledzenie statków")

            wait_for_clicks(
                notifier,
                store,
                make_fetcher,
                cfg.interval_minutes * 60,
                periodic=periodic_check if (cfg.rates_enabled or notifier.ships is not None) else None,
                periodic_every_s=cfg.periodic_minutes * 60,
            )
        else:
            time.sleep(cfg.interval_minutes * 60)


if __name__ == "__main__":
    sys.exit(main())
