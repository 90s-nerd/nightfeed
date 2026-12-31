from contextlib import closing
import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest

from auth_support import authenticated_client
from bs4 import BeautifulSoup
from rss_site_bridge.app import FeedRequest, connect_db, create_app, create_profile, navigation_summary
from rss_site_bridge.grouping import group_key

TAIL = " UHD + ESub - [ 4K, 1080p & 720p - AVC / HEVC - (DD+5.1 - 192Kbps) - 10GB + Rips]"


def key(title, link="https://example.com/forums/topic/1-x/"):
    return group_key(title, link)


class GroupKeyTests(unittest.TestCase):
    def test_language_quality_and_trailing_dash_do_not_matter(self):
        expected = key("Udumbanchola Vision (2026) Telugu" + TAIL)
        self.assertEqual(expected, key("Udumbanchola Vision (2026) Tamil" + TAIL + " -"))
        self.assertEqual(expected, key("Udumbanchola Vision (2026) HD - [1080p - [HIN + MAL] - 2GB]"))

    def test_nameless_release_uses_its_link(self):
        nameless = "[ 4K, 1080p & 720p - AVC / HEVC - (DD+5.1 - 192Kbps) - 10GB + Rips]"
        for link in ("https://example.com/forums/topic/198213-udumbanchola-vision-2026-telugu-uhd-esub-4k-1080p/",
                     "https://example.com/index.php?/forums/topic/198213-udumbanchola-vision-2026-telugu-uhd/"):
            self.assertEqual(key(nameless, link), key("Udumbanchola Vision (2026) Tamil" + TAIL))
        self.assertNotEqual(key(nameless, "https://example.com/t/1"), key(nameless, "https://example.com/t/2"))

    def test_punctuation_in_names_matches_links(self):
        nameless = "[1080p & 720p - AVC - 6GB]"
        self.assertEqual(key("G.O.A.T (2026) Tamil HD - [1080p]"), key(nameless, "https://e.com/topic/12-goat-2026-tamil-hd/"))
        self.assertEqual(key("Bachelor Party D'eux (2026) Tamil HD - [1080p]"), key(nameless, "https://e.com/topic/12-bachelor-party-deux-2026-tamil-hd/"))

    def test_different_titles_stay_apart(self):
        titles = ["Mission: Cross (2024) (HD) - [1080p]", "Mission: Cross 2 (2026) (HD) - [1080p]",
                  "Signal (2026) S01 EP (01-08) HD - [1080p]", "Signal (2026) S02 EP (01-08) HD - [1080p]",
                  "Signal at 11.30 Tamil HD + ESub - [1080p]", "Alag (2006) HD - [1080p]", "Alag (2026) HD - [1080p]"]
        self.assertEqual(len({key(title) for title in titles}), len(titles))

    def test_new_episodes_join_their_season(self):
        self.assertEqual(key("Signal (2026) S02 EP (01-04) HD - [1080p]"), key("Signal 2026 S02E08 1080p"))

    def test_release_without_a_year(self):
        self.assertEqual(key("Signal at 11.30 Tamil HD + ESub - [1080p]"), key("Signal at 11.30 Telugu HD - [720p] -"))
        self.assertNotEqual(key("The English Patient 1080p"), key("The 1080p"))

    def test_year_inside_a_name(self):
        self.assertEqual(key("Blade Runner 2049 (2017) Tamil HD - [1080p]"), key("Blade Runner 2049 2017 1080p"))
        self.assertEqual(key("2012 (2009) HD - [1080p]"), key("2012 2009 1080p"))

    def test_ordinary_titles_need_the_same_wording(self):
        self.assertEqual(key("City council approves budget"), key("City Council approves budget!"))
        self.assertNotEqual(key("Annual report (2026) part 1"), key("Annual report (2026) part 2"))
        self.assertNotEqual(key("Release v1.2.3"), key("Release v1.23"))
        self.assertNotEqual(key("Download", "https://e.com/1"), key("Download", "https://e.com/2"))
        self.assertNotEqual(key("കേരള വാർത്ത ഒന്ന്"), key("കേരള വാർത്ത രണ്ട്"))


class GroupedListTests(unittest.TestCase):
    def setUp(self):
        temp = TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.db = Path(temp.name) / "groups.db"
        app = create_app({"DATABASE_PATH": self.db, "START_SCHEDULER": False, "TESTING": True})
        self.client = authenticated_client(app)
        self.feeds = [create_profile(self.db, FeedRequest(name, "https://example.com", "p", "a", "a", "", 100, 0, "http")).id
                      for name in ("Recently Added", "Top releases")]
        self.add(0, "Udumbanchola Vision (2026) Malayalam" + TAIL, "2026-12-24", seen=True)
        self.add(1, "Udumbanchola Vision (2026) Tamil" + TAIL, "2026-12-30")
        self.add(0, "[ 4K, 1080p - AVC - 10GB + Rips]", "2026-12-31", link="https://example.com/topic/9-udumbanchola-vision-2026-telugu-uhd/")
        self.add(0, "Tony (2026) (HD) - [1080p - (Tamil)]", "2026-12-29")

    def add(self, feed, title, day, seen=False, link=None):
        with closing(connect_db(self.db)) as conn:
            count = conn.execute("SELECT COUNT(*) FROM feed_items").fetchone()[0]
            conn.execute("INSERT INTO feed_items(profile_id,title,link,discovered_at,seen_at) VALUES(?,?,?,?,?)",
                         (self.feeds[feed], title, link or f"https://example.com/{count}", day + "T00:00:00+00:00", "2026-12-24T01:00:00+00:00" if seen else None))
            conn.commit()

    def page(self, query=""):
        return BeautifulSoup(self.client.get("/" + query).data, "html.parser")

    @staticmethod
    def leads(page):
        return [row["data-topic-id"] for row in page.select(".topic-row")]

    def test_one_row_per_title_with_related_items(self):
        page = self.page()
        self.assertEqual(["3", "4"], self.leads(page))
        self.assertIn("Two new", page.h1.text)
        # The newest item has no name of its own, so the group borrows one.
        self.assertEqual("Udumbanchola Vision (2026)", page.select_one(".topic-row .topic-title").text)
        self.assertIn("Tamil, Malayalam · 4K, 1080p, 720p · 2 feeds", page.select_one(".topic-row .topic-meta").text)
        self.assertEqual(["2", "1"], [row["data-topic-id"] for row in page.select(".topic-related-row")])
        self.assertEqual({"2": ""}, json.loads(page.select_one(".topic-row")["data-topic-related"]))

    def test_filters_choose_groups_but_keep_related_items(self):
        page = self.page(f"?feed={self.feeds[1]}")
        self.assertEqual(["2"], self.leads(page))
        self.assertEqual(["3", "1"], [row["data-topic-id"] for row in page.select(".topic-related-row")])
        self.assertIn("1 match", self.page("?q=udumban").h1.text)
        self.assertEqual("1", self.leads(self.page("?sort=oldest"))[0])

    def test_pages_and_menu_count_titles(self):
        for index in range(30):
            for feed in (0, 1):
                self.add(feed, f"Film {index:02} (2026) Tamil HD - [1080p]", "2026-12-20", link=f"https://example.com/f{feed}/{index}")
        first, second = self.page("?page=1"), self.page("?page=2")
        self.assertEqual((25, 7), (len(self.leads(first)), len(self.leads(second))))
        self.assertFalse(set(self.leads(first)) & set(self.leads(second)))
        summary = navigation_summary(self.db)
        self.assertEqual(32, summary["new_count"])
        self.assertEqual({"Recently Added": 32, "Top releases": 31}, {feed["feed_title"]: feed["new_count"] for feed in summary["feeds"]})

    def test_saving_two_versions_counts_one_title(self):
        token = self.page().select_one("meta[name=topic-csrf]")["content"]
        for item in (1, 2):
            response = self.client.post(f"/api/topics/{item}/save", json={"saved": True}, headers={"X-CSRF-Token": token})
            self.assertEqual({"saved": True, "saved_count": 1}, response.json)
        self.assertEqual(["2"], self.leads(self.page("?saved_only=1")))

    def test_seasons_are_told_apart(self):
        self.add(0, "Signal (2026) S01 EP (01-08) HD - [1080p - Tamil]", "2026-12-28")
        self.add(0, "Signal (2026) S02 EP (01-08) HD - [1080p - Tamil]", "2026-12-28")
        text = self.page("?q=signal").select_one("[data-timeline-results]").text
        self.assertIn("Season 1 · Tamil", text)
        self.assertIn("Season 2 · Tamil", text)


if __name__ == "__main__":
    unittest.main()
