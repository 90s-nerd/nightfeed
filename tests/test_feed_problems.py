from auth_support import authenticated_client
from contextlib import closing
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch
import unittest
from bs4 import BeautifulSoup
from rss_site_bridge.app import FeedRequest, FetchedDocument, connect_db, create_app, create_profile, get_profile_by_id, refresh_profile

PAGE = '<article><a href="https://moved.example/1">First</a></article><article><a href="https://moved.example/2">Second</a></article><article><a href="https://ads.example/x">Ad</a></article>'


class FeedProblemTests(unittest.TestCase):
    def setUp(self):
        self.temp = TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.db = Path(self.temp.name) / 'problems.db'
        self.app = create_app({'DATABASE_PATH': self.db, 'START_SCHEDULER': False, 'TESTING': True})
        self.client = authenticated_client(self.app)
        self.feed = create_profile(self.db, FeedRequest('News', 'https://site.example/list', 'article', 'a', 'a', '', 25, 0, 'http')).id

    def refresh(self, html=PAGE):
        with patch('rss_site_bridge.app.fetch_html', return_value=FetchedDocument(html, 'https://site.example/list')):
            try:
                refresh_profile(self.db, self.feed)
            except RuntimeError:
                pass
        return get_profile_by_id(self.db, self.feed)

    def problem(self, error=None, view='configuration'):
        if error:
            with closing(connect_db(self.db)) as conn:
                conn.execute("UPDATE profiles SET last_status='error', last_error=?, blocked_link_host=''", (error,))
                conn.commit()
        return BeautifulSoup(self.client.get(f'/profiles/{self.feed}?view={view}').data, 'html.parser').select_one('.feed-problem')

    def allow(self, host, html=PAGE):
        with patch('rss_site_bridge.app.fetch_html', return_value=FetchedDocument(html, 'https://site.example/list')):
            return self.client.post(f'/profiles/{self.feed}/allow-links', data={'host': host})

    def test_moved_links_can_be_allowed_and_only_that_address(self):
        profile = self.refresh()
        self.assertEqual(('error', 'moved.example'), (profile.last_status, profile.blocked_link_host))
        card = self.problem()
        self.assertIn('moved.example', card.get_text())
        self.assertEqual('moved.example', card.select_one('[name=host]')['value'])
        self.allow('other.example')
        self.assertEqual('', get_profile_by_id(self.db, self.feed).allowed_link_host)
        self.assertEqual(302, self.allow('moved.example').status_code)
        profile = get_profile_by_id(self.db, self.feed)
        self.assertEqual(('ok', 'moved.example', '', 2), (profile.last_status, profile.allowed_link_host, profile.blocked_link_host, profile.item_count))
        self.assertIsNone(self.problem())

    def test_approval_survives_edits_but_not_a_new_site_or_submitted_values(self):
        self.refresh(); self.allow('moved.example')
        form = dict(feed_title='Renamed', source_url='https://site.example/other', item_selector='article', title_selector='a', link_selector='a',
                    max_items='25', refresh_interval_minutes='60', fetch_mode='http', allowed_link_host='evil.example')
        self.client.post(f'/profiles/{self.feed}/edit', data=form)
        profile = get_profile_by_id(self.db, self.feed)
        self.assertEqual(('Renamed', 'moved.example'), (profile.feed_title, profile.allowed_link_host))
        self.client.post(f'/profiles/{self.feed}/edit', data=form | {'source_url': 'https://elsewhere.example/'})
        self.assertEqual('', get_profile_by_id(self.db, self.feed).allowed_link_host)

    def test_approval_needs_a_signed_in_owner_and_an_existing_feed(self):
        self.refresh()
        self.assertNotEqual(200, self.app.test_client().post(f'/profiles/{self.feed}/allow-links', data={'host': 'moved.example'}).status_code)
        self.assertEqual('', get_profile_by_id(self.db, self.feed).allowed_link_host)
        self.assertEqual(404, self.client.post('/profiles/999/allow-links', data={'host': 'moved.example'}).status_code)

    def test_links_with_sign_in_details_are_never_offered(self):
        profile = self.refresh('<article><a href="https://site.example@moved.example/1">First</a></article>')
        self.assertEqual(('error', ''), (profile.last_status, profile.blocked_link_host))
        self.assertIsNone(self.problem().select_one('[name=host]'))

    def test_each_kind_of_failure_offers_one_next_step(self):
        for error, words, control in [
            ('Upstream HTTP error: 404 Not Found', 'page is gone', 'a[href="#edit_source_url"]'),
            ('Upstream HTTP error: 403 Forbidden', 'turned Nightfeed away', 'button[form=refresh-feed]'),
            ('Upstream HTTP error: 502 Bad Gateway', 'isn’t answering', 'button[form=refresh-feed]'),
            ('Upstream connection error: timed out', 'isn’t answering', 'button[form=refresh-feed]'),
            ('Expected HTML but received application/pdf.', 'can read', 'a[href="#edit_source_url"]'),
            ('No topic nodes matched the item selector.', 'looks different', 'a[href="#edit_item_selector"]'),
            ('Something unusual <b>', 'didn’t work', 'button[form=refresh-feed]'),
        ]:
            with self.subTest(error=error):
                card = self.problem(error)
                self.assertIn(words, card.get_text())
                self.assertIsNotNone(card.select_one(control))
                self.assertEqual(error, card.select_one('[data-problem-detail]').get_text())
                self.assertIn(words, self.client.get('/').get_data(as_text=True))


if __name__ == '__main__':
    unittest.main()
