from __future__ import annotations

import dataclasses
import unittest
from unittest import mock

import watcher


class FlakyFetcher:
    """bid.cars działa dla pierwszego wyszukiwania, potem zwraca stronę zamiast danych; Copart działa."""

    def __init__(self):
        self.calls = 0
        self.copart_queries: list[str] = []

    def open(self, url):
        pass

    def get_json(self, url):
        self.calls += 1
        if self.calls > 1:
            raise watcher.BlockedError("bid.cars: API zwróciło HTTP 200 zamiast danych")
        return {"data": [], "next_page_url": None}

    def copart_lots(self, source, query, filters=None):
        self.copart_queries.append(query)
        return []


class TestPassResilience(unittest.TestCase):
    def test_bidcars_error_mid_pass_does_not_stop_other_sources(self) -> None:
        cfg = watcher.Config.__new__(watcher.Config)
        for f in watcher.Config.__dataclass_fields__.values():
            if f.default is not dataclasses.MISSING:
                setattr(cfg, f.name, f.default)
            elif f.default_factory is not dataclasses.MISSING:  # type: ignore[misc]
                setattr(cfg, f.name, f.default_factory())  # type: ignore[misc]
        cfg.searches = [
            watcher.Search(name="A", make="Audi", model="Q5", sources=["bidcars", "copart"]),
            watcher.Search(name="B", make="Audi", model="Q3", sources=["bidcars", "copart"]),
        ]
        f = FlakyFetcher()
        with mock.patch.object(watcher.time, "sleep", lambda s: None):
            with self.assertRaises(watcher.BlockedError):  # błąd zgłaszany na końcu, po całym przebiegu
                watcher.run_once(cfg, f, watcher.ConsoleNotifier(), None)
        self.assertEqual(len(f.copart_queries), 2)  # Copart sprawdzony dla obu wyszukiwań


if __name__ == "__main__":
    unittest.main()
