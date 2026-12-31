from auth_support import authenticated_client
from pathlib import Path
from tempfile import TemporaryDirectory
from contextlib import closing
from urllib.parse import parse_qs, urlparse
import unittest
from bs4 import BeautifulSoup
from rss_site_bridge.app import FeedRequest, connect_db, create_app, create_notification, create_profile


class SettingsPageTests(unittest.TestCase):
    def setUp(self):
        self.temp = TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.db = Path(self.temp.name) / 'settings.db'
        self.app = create_app({'DATABASE_PATH': self.db, 'START_SCHEDULER': False, 'TESTING': True})
        self.client = authenticated_client(self.app)
        create_profile(self.db, FeedRequest('News', 'https://site.example', 'article', 'a', 'a', '', 25, 0, 'http'))

    def page(self, path):
        return BeautifulSoup(self.client.get(path).data, 'html.parser')

    def alert(self, words='Paper <Kites>'):
        config = dict(name=words, terms=[words], feed_ids=[], mode='every', match_mode='flexible', fields='title', channels=['nightfeed'], expires_at=None)
        response = self.client.post('/api/tasks', json=dict(config=config))
        self.assertEqual(200, response.status_code, response.text)
        return response.json['task_id']

    def test_a_search_offers_an_alert_and_then_stops_it(self):
        button = self.page('/?q=Paper+<Kites>').select_one('[data-alert-query]')
        self.assertEqual('Paper <Kites>', button['data-alert-query'])
        identity = self.alert()
        page = self.page('/?q=Paper+<Kites>')
        self.assertIsNone(page.select_one('[data-alert-query]'))
        self.assertEqual(identity, page.select_one('[data-alert-stop]')['data-alert-stop'])
        self.assertIsNotNone(self.page('/?q=other').select_one('[data-alert-query]'))
        self.assertIsNone(self.page('/').select_one('[data-alert-query], [data-alert-stop]'))

    def test_settings_list_running_alerts_only(self):
        self.assertIn('No alerts yet.', self.page('/settings').get_text())
        identity = self.alert()
        row = self.page('/settings').select_one('[data-alert-row]')
        self.assertIn('Paper <Kites>', row.get_text())
        self.client.post(f'/api/tasks/{identity}', json=dict(action='archive'))
        self.assertIsNone(self.page('/settings').select_one('[data-alert-row]'))

    def test_notifications_and_safe_browser_are_in_the_menu(self):
        menu = self.page('/').select_one('#feed-menu')
        notices = menu.select_one('a[href="/notifications"]')
        self.assertTrue(notices.select_one('[data-unread-notifications]').has_attr('hidden'))
        for title in ('One', 'Two'):
            create_notification(self.db, profile_id=1, event_type='refresh', severity='error', category='network', title=title, message='')
        page = self.page('/notifications')
        notices = page.select_one('#feed-menu a[href="/notifications"]')
        self.assertEqual('page', notices['aria-current'])
        self.assertEqual('2', notices.select_one('[data-unread-notifications]').get_text())
        self.assertFalse(notices.select_one('[data-unread-notifications]').has_attr('hidden'))
        self.assertEqual('Notifications', page.select_one('[data-dock-place]').get_text())
        for path, target in {'/?q=kites': '/?q=kites', '/notifications?status=all': '/notifications?status=all', '/tasks': '/'}.items():
            link = self.page(path).select_one('#feed-menu [data-nav-safe-browser]')['href']
            self.assertEqual([target], parse_qs(urlparse(link).query)['return_to'])

    def test_checks_are_one_line_under_the_title(self):
        with closing(connect_db(self.db)) as conn:
            conn.execute("UPDATE profiles SET refresh_interval_minutes = 360, last_refreshed_at = '2026-12-31T12:00:00+00:00', refresh_anchor_at = '2026-12-31T12:00:00+00:00'")
            conn.executemany("INSERT INTO feed_items (profile_id, title, link, discovered_at, seen_at) VALUES (1, ?, ?, '2026-12-31', ?)", [('Old', 'https://site.example/1', '2026-12-31'), ('New', 'https://site.example/2', None)])
            conn.commit()
        page = self.page('/')
        line = page.select_one('.list-header p')
        self.assertRegex(line.get_text(), r'^Checked .+, next .+$')
        self.assertEqual({'since': '2026-12-31T12:00:00+00:00', 'next': '2026-12-31T18:00:00+00:00'}, {time['data-local-time']: time['datetime'] for time in line.select('time')})
        self.assertEqual("That’s everything new.", page.select_one('.caught-up').get_text())
        # The owl belongs to the assistant alone.
        self.assertEqual([], page.select('main img'))
        with closing(connect_db(self.db)) as conn:
            conn.execute('UPDATE profiles SET refresh_interval_minutes = 0, last_refreshed_at = NULL')
            conn.commit()
        self.assertEqual('Not checked yet', self.page('/').select_one('.list-header p').get_text())

    def test_every_settings_page_can_be_reached_and_errors_open_the_form(self):
        page = self.page('/settings')
        links = {link['href'].split('?')[0] for link in page.select('a.settings-row')}
        self.assertEqual({'/tasks', '/feeds', '/settings/downloaders', '/settings/profile', '/settings/security', '/settings/ai', '/settings/api-keys'}, links)
        for link in links:
            self.assertEqual(200, self.client.get(link).status_code, link)
        self.assertFalse(page.select_one('#email').has_attr('open'))
        failed = self.client.post('/settings', data={'timezone_name': 'nowhere'})
        self.assertTrue(BeautifulSoup(failed.data, 'html.parser').select_one('#email').has_attr('open'))


if __name__ == '__main__':
    unittest.main()
