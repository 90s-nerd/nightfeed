from pathlib import Path
from tempfile import TemporaryDirectory
import io
import os
import threading
import unittest
from unittest.mock import patch

from rss_site_bridge import ad_hosts as module
from rss_site_bridge.ad_hosts import AdHosts, read_hosts

RULES = "! comment\n||ads.example^\n||third.example^$third-party\n||one.example^$domain=~site.example\n||path.example/ad.js\n@@||fine.example^\n||host.shared.example^\n"


class AdHostsTests(unittest.TestCase):
    def setUp(self):
        folder = TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.path = Path(folder.name) / "app.adlist"
        self.hosts = AdHosts()

    def use(self, answer):
        with patch.object(module, "urlopen", side_effect=answer) as opened, patch.object(module, "MIN_HOSTS", 2):
            self.hosts.use(self.path)
            for thread in threading.enumerate():
                if thread.name == "ad-list":
                    thread.join(5)
        return opened

    def test_only_rules_for_whole_servers_count(self):
        self.assertEqual(read_hosts(RULES), {"ads.example", "third.example", "host.shared.example"})

    def test_parts_of_a_server(self):
        self.use(lambda *a, **k: io.BytesIO(RULES.encode()))
        self.assertTrue(self.hosts.lists("https://x.y.ads.example/a"))
        for url in ("https://badads.example/", "https://shared.example/", "https://example/", "about:blank", ""):
            self.assertFalse(self.hosts.lists(url), url)

    def test_a_kept_list_is_used_until_it_is_old(self):
        self.path.write_text(RULES)
        self.assertFalse(self.use(OSError("offline")).called)
        os.utime(self.path, (1, 1))
        self.hosts = AdHosts()
        self.assertTrue(self.use(OSError("offline")).called)
        self.assertTrue(self.hosts.lists("https://ads.example/"), "the old list keeps working")

    def test_an_error_page_is_not_a_list(self):
        self.use(lambda *a, **k: io.BytesIO(b"<html>Not now</html>"))
        self.assertFalse(self.path.exists())
        self.assertFalse(self.hosts.lists("https://ads.example/"))

    def test_it_can_be_turned_off(self):
        with patch.dict(os.environ, {"NIGHTFEED_AD_LIST": "0"}):
            self.assertFalse(self.use(OSError()).called)


if __name__ == "__main__":
    unittest.main()
