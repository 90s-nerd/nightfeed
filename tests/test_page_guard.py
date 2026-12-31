import unittest
from unittest.mock import patch

from rss_site_bridge.page_guard import PageGuard, site

HERE = "https://www.site.example/topic"
AD = "https://win.ads.example/x"


class PageGuardTests(unittest.TestCase):
    def setUp(self):
        clock = patch("rss_site_bridge.page_guard.time.monotonic", side_effect=lambda: self.now)
        self.now = 100.0
        clock.start()
        self.addCleanup(clock.stop)
        self.guard = PageGuard()

    def test_site(self):
        self.assertEqual(site("https://a.b.site.example/x"), "site.example")
        self.assertEqual(site("https://news.site.co.uk"), "site.co.uk")
        self.assertNotEqual(site("https://one.co.uk"), site("https://two.co.uk"))
        self.assertEqual(site("http://203.0.113.9:80/"), "203.0.113.9")
        self.assertEqual(site("about:blank"), "")

    def test_a_page_moves_only_within_its_own_site(self):
        self.assertTrue(self.guard.allows("https://cdn.site.example/next", HERE))
        self.assertFalse(self.guard.allows(AD, HERE))
        self.guard.tapped()
        self.assertFalse(self.guard.allows(AD, HERE))

    def test_a_tapped_link_opens_only_its_own_site(self):
        self.guard.tapped("https://other.example/a")
        self.assertFalse(self.guard.allows(AD, HERE))
        self.assertTrue(self.guard.allows("https://other.example/a", HERE))
        self.assertTrue(self.guard.allows(HERE + "?back", "https://other.example/a") is False)
        self.now += 60
        self.assertTrue(self.guard.allows("https://other.example/again", HERE), "a chosen site stays chosen")

    def test_a_link_tapped_long_ago_does_not_count(self):
        self.guard.tapped("https://other.example/a")
        self.now += 60
        self.assertFalse(self.guard.allows("https://other.example/a", HERE))

    def test_a_request_covers_one_navigation(self):
        self.guard.request("https://typed.example/")
        self.assertTrue(self.guard.allows("https://typed.example/", HERE))
        self.assertFalse(self.guard.allows(AD, "https://typed.example/"))
        self.assertTrue(self.guard.allows("https://typed.example/", HERE))
        self.guard.request()
        self.guard.request_done()
        self.assertFalse(self.guard.allows(AD, HERE))

    def test_forms_and_typing(self):
        self.assertFalse(self.guard.allows(AD, HERE, form=True), "a form sent by itself")
        self.guard.tapped()
        self.assertTrue(self.guard.allows("https://signin.example/", HERE, form=True))
        self.guard.typed()
        self.assertTrue(self.guard.allows("https://results.example/", HERE))
        self.now += 60
        self.assertFalse(self.guard.allows("https://results.example/", HERE))

    def test_offers(self):
        for number in range(5):
            self.guard.offer(f"https://a{number}.example/")
        self.guard.offer("https://a3.example/new")
        self.guard.offer("about:blank")
        self.guard.offer("javascript:alert(1)")
        self.assertEqual(self.guard.offers, ["https://a3.example/new", "https://a4.example/", "https://a2.example/"])
        self.guard.tapped()
        self.assertEqual(self.guard.offers, [])


if __name__ == "__main__":
    unittest.main()
