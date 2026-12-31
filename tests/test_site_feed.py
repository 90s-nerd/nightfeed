from auth_support import authenticated_client
from email.message import Message
from io import BytesIO
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import Mock, patch
import socket
import unittest
from bs4 import BeautifulSoup
from rss_site_bridge.app import create_app, fetch_html, list_profiles
from rss_site_bridge.assistant_network import fetch_document
from rss_site_bridge.site_feed import feed_to_html, known_feed

FEED = 'https://medium.com/feed/@writer'
RSS = ('<?xml version="1.0" encoding="UTF-8"?><rss xmlns:atom="http://www.w3.org/2005/Atom" version="2.0"><channel><title><![CDATA[Stories by A Writer on Medium]]></title>'
       '<link>https://medium.com/@writer?source=rss-1------2</link><image><title>Logo</title><link>https://medium.com/logo</link></image><atom:link href="https://medium.com/feed/@writer" rel="self"/>'
       + ''.join(f'<item><title><![CDATA[Story {i} &amp; more — it’s here]]></title><description><![CDATA[<p>Words <b>{i}</b></p>]]></description><link>https://medium.com/@writer/story-{i}?source=rss-1------2</link><guid isPermaLink="false">https://medium.com/p/{i}</guid></item>' for i in range(4))
       + '</channel></rss>').encode()
ATOM = b'<feed xmlns="http://www.w3.org/2005/Atom"><title>Notes</title><entry><title type="html">One &lt;b&gt;bold&lt;/b&gt;</title><link rel="self" href="/one.atom"/><link href="/one"/><summary>Short</summary></entry></feed>'


class Reply(BytesIO):
    def __init__(self, data, kind, url):
        super().__init__(data)
        self.status, self.url, self.headers = 200, url, Message()
        self.headers['Content-Type'] = kind

    def geturl(self):
        return self.url


def served(data, kind='text/xml; charset=UTF-8', url=FEED):
    return patch('rss_site_bridge.app.build_opener', return_value=Mock(open=Mock(side_effect=lambda *_, **__: Reply(data, kind, url))))


class SiteFeedTests(unittest.TestCase):
    def setUp(self):
        self.temp = TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.db = Path(self.temp.name) / 'feed.db'
        self.client = authenticated_client(create_app({'DATABASE_PATH': self.db, 'START_SCHEDULER': False, 'TESTING': True}))

    def test_medium_page_is_followed_through_its_feed(self):
        with served(RSS) as opener:
            page = BeautifulSoup(self.client.post('/compose/check', data={'url': 'medium.com/@writer'}).data, 'html.parser')
            self.assertEqual([FEED], [call.args[0].full_url for call in opener.return_value.open.call_args_list])
            self.assertIn('Found 4 items', page.h1.get_text())
            self.assertEqual('Story 0 & more — it’s here', page.select_one('.follow-items li').get_text())
            form = page.select_one('form[action="/profiles"]')
            values = {field['name']: field.get('value', '') for field in form.select('input')} | {'refresh_interval_minutes': '360'}
            self.client.post('/profiles', data=values)
        profile = list_profiles(self.db)[0]
        self.assertEqual((FEED, 'http', 'ok', 4, 'Stories by A Writer on Medium'),
                         (profile.source_url, profile.fetch_mode, profile.last_status, profile.item_count, profile.feed_title))

    def test_the_page_is_tried_when_the_feed_is_gone(self):
        def fetch(url, mode, **_):
            seen.append((url, mode))
            raise ValueError('Upstream HTTP error: 404 Not Found' if url == FEED else 'Upstream HTTP error: 403 Forbidden')
        seen = []
        with patch('rss_site_bridge.app.fetch_html', side_effect=fetch):
            page = self.client.post('/compose/check', data={'url': 'https://medium.com/@writer'}).get_data(as_text=True)
        self.assertEqual([(FEED, 'http'), ('https://medium.com/@writer', 'http'), ('https://medium.com/@writer', 'browser')], seen)
        self.assertIn('turned Nightfeed away', page)

    def test_only_pages_with_a_documented_feed_are_changed(self):
        for page, feed in {
            'https://medium.com/@writer?source=x': FEED, 'https://www.medium.com/@writer/': FEED,
            'https://medium.com/some-paper': 'https://medium.com/feed/some-paper',
            'https://medium.com/some-paper/tagged/sea': 'https://medium.com/feed/some-paper/tagged/sea',
            'https://medium.com/tag/sea': 'https://medium.com/feed/tag/sea', 'https://writer.medium.com/': 'https://writer.medium.com/feed',
            FEED: '', 'https://medium.com/': '', 'https://medium.com/search': '', 'https://medium.com/@writer/story-1': '',
            'https://notmedium.com/@writer': '', 'https://site.example/@writer': '',
        }.items():
            with self.subTest(page=page):
                self.assertEqual(feed, known_feed(page))

    def test_atom_and_unsafe_or_other_xml(self):
        page = BeautifulSoup(feed_to_html(ATOM), 'html.parser')
        self.assertEqual(('One bold', '/one', 'Short'), (page.h2.get_text(), page.a['href'], page.p.get_text()))
        hostile = feed_to_html(RSS.replace(b'Story 0', b'&lt;script>alert(1)&lt;/script>').replace(b'/story-1?', b'/"onclick="x?'))
        self.assertNotIn('<script', hostile)
        self.assertNotIn('onclick', BeautifulSoup(hostile, 'html.parser').select('a')[1].attrs)
        for data in (b'<!DOCTYPE rss [<!ENTITY a "aa">]><rss><channel/></rss>', b'<urlset/>', b'<rss><channel>', b''):
            self.assertIsNone(feed_to_html(data))
            with served(data), self.assertRaisesRegex(ValueError, 'Expected HTML but received text/xml'):
                fetch_html(FEED, 'http')

    def test_the_assistant_reads_feeds_too(self):
        response = Mock(status=200, headers=Reply(b'', 'text/xml; charset=UTF-8', FEED).headers)
        response.getheader.side_effect = lambda key, default='': response.headers.get(key, default)
        response.getheaders.return_value = []
        response.read.side_effect = [RSS, b'']
        public = [(socket.AF_INET, socket.SOCK_STREAM, 6, '', ('93.184.216.34', 80))]
        with patch('socket.getaddrinfo', return_value=public), patch('socket.socket'), patch('http.client.HTTPConnection', return_value=Mock(getresponse=Mock(return_value=response))):
            document = fetch_document('http://medium.com/feed/@writer')
        self.assertEqual(4, len(BeautifulSoup(document.html, 'html.parser').select('article h2 a')))


if __name__ == '__main__':
    unittest.main()
