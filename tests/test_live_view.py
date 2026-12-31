import unittest
from unittest.mock import patch

from rss_site_bridge import live_view
from rss_site_bridge.live_view import HEADER, LiveView


class LiveViewTest(unittest.TestCase):
    def setUp(self):
        self.live = LiveView()
        for name, value in (('FRAME_SECONDS', 0), ('HEARTBEAT_SECONDS', .05)):
            patcher = patch.object(live_view, name, value)
            patcher.start()
            self.addCleanup(patcher.stop)

    def read(self, view):
        chunk = next(view)
        number, size = HEADER.unpack(chunk[:HEADER.size])
        self.assertEqual(size, len(chunk) - HEADER.size)
        return number, chunk[HEADER.size:]

    def test_only_the_newest_picture_is_sent(self):
        self.live.show(b'from before')
        view = self.live.watch()
        self.assertEqual(self.read(view), (0, b''))
        self.live.show(b'skipped')
        self.live.show(b'newest')
        self.assertEqual(self.read(view), (3, b'newest'))
        self.assertEqual(self.read(view), (0, b''))  # Nothing changed: a heartbeat.

    def test_waits_for_the_page_to_catch_up(self):
        view = self.live.watch()
        next(view)
        for _ in range(3):
            self.live.show(b'picture')
            self.assertTrue(self.read(view)[0])
        self.live.show(b'last')
        self.assertEqual(self.read(view), (0, b''))
        self.live.shown(1)
        self.assertEqual(self.read(view), (4, b'last'))

    def test_a_lost_answer_does_not_stop_the_view(self):
        view = self.live.watch()
        next(view)
        for _ in range(3):
            self.live.show(b'picture')
            next(view)
        self.live.show(b'last')
        with patch.object(live_view, 'LOST_SECONDS', 0):
            self.assertEqual(self.read(view), (4, b'last'))

    def test_slow_answers_lower_how_many_are_on_the_way(self):
        view = self.live.watch()
        next(view)
        self.live.show(b'picture')
        next(view)
        with patch.object(live_view, 'SLOW_SECONDS', -1):
            self.live.shown(1)
        self.assertEqual(self.live._allowed, 1)
        self.live.show(b'picture')
        next(view)
        self.live.shown(2)
        self.assertEqual(self.live._allowed, 2)

    def test_a_new_view_replaces_the_old_one(self):
        first = self.live.watch()
        next(first)
        second = self.live.watch()
        next(second)
        viewer = self.live.viewer
        self.assertEqual(list(first), [])
        self.assertIs(self.live.viewer, viewer)
        second.close()
        self.assertIsNone(self.live.viewer)

    def test_closing_ends_the_view(self):
        view = self.live.watch()
        next(view)
        self.live.close()
        self.assertEqual(list(view), [])
        self.assertEqual(list(self.live.watch()), [])


if __name__ == '__main__':
    unittest.main()
