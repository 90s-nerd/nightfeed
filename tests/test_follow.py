from auth_support import authenticated_client
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch
import unittest
from bs4 import BeautifulSoup
from rss_site_bridge.app import FetchedDocument, create_app, list_profiles

PAGE = '<title>Harbour news | Site</title><main>' + ''.join(f'<h2 class="story"><a href="/news/{i}">Story number {i} from the harbour</a></h2>' for i in range(6)) + '</main><div id="hot">' + ''.join(f'<p class="hot"><a href="/hot/{i}">Popular {i}</a></p>' for i in range(4)) + '</div>'


class FollowTests(unittest.TestCase):
    def setUp(self):
        self.temp = TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.db = Path(self.temp.name) / 'follow.db'
        self.app = create_app({'DATABASE_PATH': self.db, 'START_SCHEDULER': False, 'TESTING': True})
        self.client = authenticated_client(self.app)

    def check(self, address='site.example/list', result=PAGE, **data):
        def fetch(url, mode, **_):
            self.seen = getattr(self, 'seen', []) + [(url, mode)]
            page = result[mode] if isinstance(result, dict) else result
            if isinstance(page, Exception):
                raise page
            return FetchedDocument(page, 'https://site.example/list')
        with patch('rss_site_bridge.app.fetch_html', side_effect=fetch):
            response = self.client.post('/compose/check', data={'url': address, **data})
        return response, BeautifulSoup(response.data, 'html.parser')

    def test_paste_check_and_add(self):
        self.assertIsNotNone(BeautifulSoup(self.client.get('/compose').data, 'html.parser').select_one('[name=url]'))
        response, page = self.check()
        self.assertEqual((200, [('https://site.example/list', 'http')]), (response.status_code, self.seen))
        self.assertIn('Found 6 items', page.h1.get_text())
        self.assertEqual([], list_profiles(self.db))
        form = page.select_one('form[action="/profiles"]')
        values = {field['name']: field.get('value', '') for field in form.select('input')} | {'refresh_interval_minutes': form.select_one('option[selected]')['value']}
        self.assertEqual('Harbour news', values['feed_title'])
        with patch('rss_site_bridge.app.fetch_html', return_value=FetchedDocument(PAGE, 'https://site.example/list')):
            response = self.client.post('/profiles', data=values)
        profile = list_profiles(self.db)[0]
        self.assertEqual((6, 360, 'ok'), (profile.item_count, profile.refresh_interval_minutes, profile.last_status))
        self.assertIn(f'feed={profile.id}', response.location)
        listing = self.client.get(response.location).get_data(as_text=True)
        self.assertIn('Now following Harbour news.', listing)
        self.assertIn('Story number 0', listing)
        self.assertIn('You already follow this page', self.check()[1].get_text())

    def test_another_list_can_be_chosen(self):
        other = self.check()[1].select_one('.follow-other').find_parent('form')
        page = self.check(choice=other.select_one('[name=choice]')['value'])[1]
        self.assertEqual('Popular 0', page.select_one('.follow-items li').get_text())
        self.assertIn('Found 6', self.check(choice='99')[1].h1.get_text())

    def test_pages_that_need_scripts_use_the_browser(self):
        page = self.check(result={'http': '<div id="app"></div>', 'browser': PAGE})[1]
        self.assertEqual(['http', 'browser'], [mode for _, mode in self.seen])
        self.assertEqual('browser', page.select_one('[name=fetch_mode]')['value'])

    def test_problems_are_explained_and_the_address_is_kept(self):
        for address, result, words in [
            ('not a page', PAGE, 'isn’t a web address'),
            ('ftp://site.example/x', PAGE, 'isn’t a web address'),
            ('site.example/x', RuntimeError('Upstream HTTP error: 404 Not Found'), 'no page at this address'),
            ('site.example/x', RuntimeError('Upstream connection error: refused'), 'isn’t answering'),
            ('site.example/x', '<p>Nothing</p>', 'No list found'),
        ]:
            with self.subTest(words=words):
                response, page = self.check(address, result)
                self.assertGreaterEqual(response.status_code, 400)
                self.assertIn(words, page.select_one('[role=alert]').get_text())
                self.assertTrue(page.select_one('[name=url]')['value'].endswith(address))
        self.assertIn('manual=1', page.select_one('[role=alert] a')['href'])

    def test_by_hand_still_works_and_checking_needs_a_sign_in(self):
        for path in ('/compose?manual=1', '/compose?source_url=https://site.example/list'):
            self.assertIsNotNone(BeautifulSoup(self.client.get(path).data, 'html.parser').select_one('[data-feed-editor=create]'))
        self.assertEqual(302, self.client.get('/compose/check').status_code)
        with patch('rss_site_bridge.app.fetch_html') as fetch:
            self.app.test_client().post('/compose/check', data={'url': 'https://site.example'})
        fetch.assert_not_called()


if __name__ == '__main__':
    unittest.main()
