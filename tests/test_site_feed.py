from auth_support import authenticated_client
from email.message import Message
from io import BytesIO
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import Mock, patch
import socket
import unittest
from bs4 import BeautifulSoup
from rss_site_bridge.app import FetchedDocument, create_app, fetch_html, list_profiles
from rss_site_bridge.assistant_network import fetch_document
from rss_site_bridge.site_feed import feed_to_html, first_feed, usual_feeds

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

    def check(self, address, pages):
        """Answer from ``pages``; anything else is refused. Browser visits are listed as such."""
        self.seen = []
        def fetch(url, mode, **_):
            self.seen.append(url if mode == 'http' else mode)
            if url not in pages or mode == 'browser' and pages[url][1]:
                raise ValueError('Upstream HTTP error: 403 Forbidden')
            return FetchedDocument(pages[url][0], url, pages[url][1])
        with patch('rss_site_bridge.app.fetch_html', side_effect=fetch):
            return BeautifulSoup(self.client.post('/compose/check', data={'url': address}).data, 'html.parser')

    def test_refused_pages_are_followed_through_their_feed(self):
        feed = (feed_to_html(RSS), True)
        for page, address in {
            'https://medium.com/@writer?source=x': 'https://medium.com/feed/@writer',
            'https://site.example/news/': 'https://site.example/news/feed',
            'https://forum.example/r/sea': 'https://forum.example/r/sea.rss',
            'https://site.example/': 'https://site.example/feed',
        }.items():
            with self.subTest(page=page):
                same_host = (feed[0].replace('https://medium.com', '/'.join(address.split('/')[:3])), True)
                found = self.check(page, {address: same_host})
                self.assertIn('Found 4 items', found.h1.get_text())
                self.assertEqual(address, found.select_one('[name=source_url]')['value'])
                self.assertNotIn('browser', self.seen)
        self.assertIn('turned Nightfeed away', self.check('https://site.example/list?topic=5', {}).get_text())
        self.assertEqual(['https://site.example/list?topic=5', 'browser'], self.seen)
        self.assertNotIn('https://site.example/feed', usual_feeds('https://site.example/news'))

    def test_a_feed_can_be_added_and_refreshed(self):
        with served(RSS):
            page = BeautifulSoup(self.client.post('/compose/check', data={'url': FEED}).data, 'html.parser')
            self.assertEqual('Story 0 & more — it’s here', page.select_one('.follow-items li').get_text())
            form = page.select_one('form[action="/profiles"]')
            values = {field['name']: field.get('value', '') for field in form.select('input')} | {'refresh_interval_minutes': '360'}
            self.client.post('/profiles', data=values)
        profile = list_profiles(self.db)[0]
        self.assertEqual((FEED, 'http', 'ok', 4, 'Stories by A Writer on Medium'),
                         (profile.source_url, profile.fetch_mode, profile.last_status, profile.item_count, profile.feed_title))

    def test_a_page_without_a_list_uses_the_feed_it_names(self):
        page = ('<link rel="alternate" type="application/rss+xml" href="https://elsewhere.example/feed"><link rel="stylesheet" type="application/rss+xml" href="/no">'
                '<link rel="Alternate" type="application/rss+xml; charset=utf-8" href="/posts.xml"><div id="app"></div>')
        found = self.check('https://medium.com/x', {'https://medium.com/x': (page, False), 'https://medium.com/posts.xml': (feed_to_html(RSS), True)})
        self.assertIn('Found 4 items', found.h1.get_text())
        self.assertEqual(['https://medium.com/x', 'browser', 'https://medium.com/posts.xml'], self.seen)

    def test_a_feed_with_the_same_items_comes_before_the_page(self):
        page = '<title>Medium</title><link rel="alternate" type="application/rss+xml" href="/feed/@writer"><main><article><h2><a href="/@writer/old?source=page---0">A pinned old story</a></h2></article>' + ''.join(f'<article><h2><a href="/@writer/story-{i}?source=page---{i + 1}">Story {i} & more — it’s here</a></h2></article>' for i in range(4)) + '</main>'
        found = self.check('https://medium.com/@writer', {'https://medium.com/@writer': (page, False), FEED: (feed_to_html(RSS), True)})
        self.assertEqual((FEED, 'Stories by A Writer on Medium'), tuple(found.select_one(f'[name={name}]')['value'] for name in ('source_url', 'feed_title')))
        self.assertIn('A pinned old story', found.select_one('.follow-other').get_text())

    def test_a_feed_with_other_items_does_not_replace_the_page(self):
        page = '<link rel="alternate" type="application/rss+xml" href="/posts.xml"><main>' + ''.join(f'<h2><a href="/news/{i}">Story number {i} from the harbour</a></h2>' for i in range(5)) + '</main>'
        feed = (feed_to_html(RSS).replace('https://medium.com', 'https://site.example'), True)
        found = self.check('https://site.example/x', {'https://site.example/x': (page, False), 'https://site.example/posts.xml': feed})
        self.assertIn('Found 5 items', found.h1.get_text())
        self.assertEqual('https://site.example/x', found.select_one('[name=source_url]')['value'])
        self.assertEqual(['https://site.example/x', 'https://site.example/posts.xml'], self.seen)

    def test_a_host_that_stops_answering_is_not_asked_again(self):
        fetch = Mock(side_effect=ValueError('Upstream connection error: timed out'))
        self.assertIsNone(first_feed(['https://a.example/feed', 'https://a.example/rss'], None, fetch, None))
        fetch.assert_called_once()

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
