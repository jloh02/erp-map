import json
import unittest
from unittest import mock

from erpmap import browser

DASH = browser.DASHBOARD_URL
KNOWN = "1Known00000000000000000000000000aa"
NEW = "1New00000000000000000000000000bb"
OTHER = "1Other00000000000000000000000000cc"
EDITOR = "https://www.google.com/maps/d/u/0/edit?mid="


class FakeChrome:
    def __init__(self, tabs, cards, on_urls=None):
        self.tabs = dict(tabs)
        self.cards = dict(cards)
        self.on_urls = on_urls
        self.url_calls = 0

    def applescript(self, script):
        if "set index of window" in script:
            return "focused"
        if "set out to out &" in script:
            self.url_calls += 1
            if self.on_urls and self.url_calls == 2:
                self.on_urls(self)
            return "\n".join(f"{tab} {url}" for tab, url in self.tabs.items())
        if "return (id of tab ti of window wi) as string" in script:
            for tab, url in self.tabs.items():
                if browser._is_dashboard(url):
                    return tab
            return "notfound"
        return ""

    def evaluate(self, tab, js):
        if "readyState" in js:
            mid = js.split('div[data-mid="')[1].split('"]')[0]
            target = 1 if mid in self.cards else 0
            return json.dumps(["complete", target, len(self.cards)])
        if "seen" in js:
            return json.dumps(self.cards)
        if "Create a new map" in js:
            return "present"
        raise AssertionError("unexpected js: " + js[:80])


def run_with(fake, fn, *args, assist=2, corroborate=2, **kwargs):
    with (
        mock.patch.object(browser, "run_applescript", side_effect=fake.applescript),
        mock.patch.object(browser, "evaluate", side_effect=fake.evaluate),
        mock.patch.object(browser, "ASSIST_SECONDS", assist),
        mock.patch.object(browser, "CORROBORATE_SECONDS", corroborate),
        mock.patch("time.sleep"),
    ):
        return fn(*args, **kwargs)


class CreateFlowTests(unittest.TestCase):
    def test_success_with_corroboration(self):
        def click(fake):
            fake.tabs["2"] = EDITOR + NEW
            fake.cards[NEW] = "Untitled map"

        fake = FakeChrome({"1": DASH, "2": DASH}, {KNOWN: "ERP marker update test"}, on_urls=click)
        result = run_with(fake, browser.run_create, "1")
        self.assertEqual(result["map_id"], NEW)
        self.assertTrue(result["corroborated"])

    def test_existing_map_opened_is_rejected(self):
        fake = FakeChrome(
            {"1": DASH, "2": DASH},
            {KNOWN: "ERP marker update test"},
            on_urls=lambda f: f.tabs.__setitem__("2", EDITOR + KNOWN),
        )
        with self.assertRaisesRegex(browser.BrowserTestError, "existing map"):
            run_with(fake, browser.run_create, "1")

    def test_ambiguous_new_editors_are_rejected(self):
        def double_click(fake):
            fake.tabs["2"] = EDITOR + NEW
            fake.tabs["3"] = EDITOR + OTHER

        fake = FakeChrome({"1": DASH, "2": DASH, "3": DASH}, {KNOWN: "ERP marker update test"}, on_urls=double_click)
        with self.assertRaisesRegex(browser.BrowserTestError, "Multiple new editors"):
            run_with(fake, browser.run_create, "1")

    def test_uncorroborated_result_reports_false(self):
        fake = FakeChrome({"1": DASH}, {}, on_urls=lambda f: f.tabs.__setitem__("1", EDITOR + NEW))
        result = run_with(fake, browser.run_create, "1", corroborate=1)
        self.assertEqual(result["map_id"], NEW)
        self.assertFalse(result["corroborated"])

    def test_wait_seconds_overrides_assist_window(self):
        fake = FakeChrome({"1": DASH}, {})
        with self.assertRaisesRegex(browser.BrowserTestError, "No new editor"):
            run_with(fake, browser.run_create, "1", wait_seconds=0, assist=999)


class TrashFlowTests(unittest.TestCase):
    def test_verified_trash(self):
        fake = FakeChrome({"1": DASH}, {KNOWN: "a", OTHER: "b"}, on_urls=lambda f: f.cards.pop(KNOWN, None))
        result = run_with(fake, browser.run_trash, "1", KNOWN)
        self.assertTrue(result["trashed"])

    def test_evidence_tab_closed_fails_loudly(self):
        def close_and_trash(fake):
            fake.cards.pop(KNOWN, None)
            fake.tabs.pop("1", None)

        fake = FakeChrome({"1": DASH, "2": DASH}, {KNOWN: "a", OTHER: "b"}, on_urls=close_and_trash)
        with self.assertRaisesRegex(browser.BrowserTestError, "closed"):
            run_with(fake, browser.run_trash, "1", KNOWN)

    def test_empty_list_cannot_corroborate(self):
        fake = FakeChrome({"1": DASH}, {KNOWN: "a", OTHER: "b"}, on_urls=lambda f: f.cards.clear())
        with self.assertRaisesRegex(browser.BrowserTestError, "corroborate"):
            run_with(fake, browser.run_trash, "1", KNOWN, assist=1)

    def test_malformed_card_list_raises(self):
        with (
            mock.patch.object(browser, "evaluate", return_value="not json"),
            self.assertRaisesRegex(browser.BrowserTestError, "unreadable"),
        ):
            browser._card_map("1")


if __name__ == "__main__":
    unittest.main()
