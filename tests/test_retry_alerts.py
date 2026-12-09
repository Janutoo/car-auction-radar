from __future__ import annotations

import unittest

import watcher


class FakePage:
    def __init__(self, errors: list[str]):
        self.errors = list(errors)
        self.gotos = 0
        self.loads = 0

    def evaluate(self, js, arg=None):
        if self.errors:
            raise RuntimeError(self.errors.pop(0))
        return {"ok": True}

    def wait_for_load_state(self, state, timeout=None):
        self.loads += 1

    def wait_for_timeout(self, ms):
        pass

    def goto(self, url, **kw):
        self.gotos += 1


class FakeStore:
    def __init__(self):
        self.kv: dict[str, str] = {}

    def get(self, k):
        return self.kv.get(k)

    def set(self, k, v):
        self.kv[k] = v


class TestRetry(unittest.TestCase):
    def test_navigation_does_not_count_as_failed_try(self) -> None:
        nav = "Page.evaluate: Execution context was destroyed, most likely because of a navigation"
        page = FakePage(["Page.evaluate: TypeError: Failed to fetch", nav, nav, "Page.evaluate: TypeError: Failed to fetch"])
        self.assertEqual(watcher._evaluate_retry(page, "https://x/", "js", None), {"ok": True})
        self.assertEqual(page.gotos, 2)
        self.assertEqual(page.loads, 2)

    def test_gives_up_after_tries(self) -> None:
        page = FakePage(["Failed to fetch"] * 10)
        with self.assertRaises(RuntimeError):
            watcher._evaluate_retry(page, "https://x/", "js", None)
        self.assertEqual(page.gotos, 3)

    def test_transient_alert_only_on_second_pass(self) -> None:
        st = FakeStore()
        self.assertFalse(watcher._alert_source_error(st, "copart", True))
        self.assertTrue(watcher._alert_source_error(st, "copart", True))
        self.assertTrue(watcher._alert_source_error(st, "iaai_ca", False))  # prawdziwa blokada - od razu


if __name__ == "__main__":
    unittest.main()


class TestCollapse(unittest.TestCase):
    def test_hidden_old_offer_is_collapsed_not_replied(self) -> None:
        calls: list[tuple[str, dict]] = []
        tg = watcher.Telegram.__new__(watcher.Telegram)
        tg._call = lambda method, payload, **kw: calls.append((method, payload)) or {}  # type: ignore[attr-defined]
        msg = {"message_id": 5, "chat": {"id": -100}, "photo": [{}], "caption": "🚗 2020 Mini Hardtop, Cooper S\nreszta"}
        tg.collapse(msg, "🙈 <b>Ukryte</b>")
        method, payload = calls[-1]
        self.assertEqual(method, "editMessageCaption")
        self.assertIn("Ukryte", payload["caption"])
        self.assertIn("2020 Mini Hardtop", payload["caption"])
        self.assertNotIn("reszta", payload["caption"])
        self.assertEqual(payload["reply_markup"], '{"inline_keyboard": []}')

    def test_goto_retry(self) -> None:
        class P:
            n = 0

            def goto(self, url, **kw):
                P.n += 1
                if P.n < 2:
                    raise RuntimeError("net::ERR_NETWORK_CHANGED")

            def wait_for_timeout(self, ms):
                pass

        watcher._goto_retry(P(), "https://www.copart.com/")
        self.assertEqual(P.n, 2)
