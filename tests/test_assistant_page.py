"""The chat knows which page is open without trusting page text from the browser."""
from contextlib import closing
import json
import unittest
from unittest.mock import patch

import test_assistant as fixtures
from rss_site_bridge import app as core, assistant_page as pages, assistant_provider as provider, assistant_scope as scope
from rss_site_bridge.assistant_services import Access, Services


class PageTests(unittest.TestCase):
    setUp = fixtures.AssistantTests.setUp
    create_feed = fixtures.AssistantTests.create_feed
    activate = fixtures.AssistantTests.activate
    seed_notifications = fixtures.AssistantTests.seed_notifications

    def seed(self):
        first, second = self.create_feed(feed_title='Alpha'), self.create_feed(feed_title='Beta')
        with closing(core.connect_db(self.db)) as conn:
            conn.execute("UPDATE profiles SET last_status='error',last_error='Link selector failed' WHERE id=?", (first.id,))
            for n, feed in enumerate((first, first, second)):
                conn.execute("INSERT INTO feed_items(profile_id,title,link,summary,discovered_at) VALUES(?,?,?,'','2026-01-01T00:00:00+00:00')", (feed.id, f'Item {n}', f'https://example.com/{n}'))
            conn.commit()
        return first, second

    def test_feed_page_tab_item_and_visible_order(self):
        feed, _ = self.seed()
        page = pages.describe(self.services, f'/profiles/{feed.id}', '?view=configuration', [2, 1, 999, 'x', True])
        self.assertEqual((page['feed_id'], page['feed']['title'], page['feed']['last_error'], page['tab']), (feed.id, 'Alpha', 'Link selector failed', 'configuration'))
        self.assertEqual([item['title'] for item in page['visible_items']], ['Item 1', 'Item 0'])
        self.assertEqual(pages.describe(self.services, f'/profiles/{feed.id}', '?item=2')['item']['title'], 'Item 1')
        self.assertEqual(pages.describe(self.services, f'/profiles/{feed.id}/items/1/safe')['item']['title'], 'Item 0')
        self.assertFalse(self.services.call('get_topic', dict(item_id=1))['seen'])

    def test_timeline_filters_notifications_and_other_pages(self):
        feed, other = self.seed()
        page = pages.describe(self.services, '/', f'?q=linux&new_only=1&feed={feed.id}')
        self.assertEqual(page['filters'], dict(search='linux', unread_only=True))
        self.assertEqual(page['feed']['title'], 'Alpha')
        self.assertNotIn('feed_id', page)  # Local counts keep their whole-timeline meaning.
        self.assertEqual(pages.describe(self.services, '/', f'?feed={feed.id}&feed={other.id}')['filters'], dict(feed_ids=[feed.id, other.id]))
        self.seed_notifications(feed.id, 1)
        notice = pages.describe(self.services, '/notifications/1')
        self.assertEqual((notice['notification_id'], notice['feed']['title']), (1, 'Alpha'))
        self.assertEqual(pages.describe(self.services, '/settings')['page'], 'Settings')

    def test_missing_forbidden_and_malformed_pages_are_not_described(self):
        feed, other = self.seed()
        for path, search in [('/profiles/999', ''), ('/unknown', ''), (None, ''), ('/' + 'x' * 400, ''), ('/profiles/0', '')]:
            self.assertEqual(pages.describe(self.services, path, search), {}, path)
        self.assertEqual(pages.describe(self.services, '/', '&'.join(['a=1'] * 200))['page'], 'Timeline')
        self.assertEqual(pages.describe(self.services, '/', 7, 'x')['page'], 'Timeline')
        limited = Services(self.db, Access('key:1', feed_ids=(other.id,)))
        self.assertEqual(pages.describe(limited, f'/profiles/{feed.id}'), {})
        self.assertEqual([i['title'] for i in pages.describe(limited, '/', '', [1, 3])['visible_items']], ['Item 2'])

    def test_chat_receives_the_page_and_notices_navigation(self):
        self.activate()
        first, second = self.seed()
        token = self.client.post('/api/assistant/conversations').json['id']
        with patch.object(provider, 'complete', return_value=dict(role='assistant', content='Checked.', tool_calls=[])) as complete:
            for feed in (first, second):
                response = self.client.post(f'/api/assistant/conversations/{token}/messages', json=dict(message='Check why it is failing', path=f'/profiles/{feed.id}', search='', visible_items=[]), buffered=True)
                self.assertEqual(response.status_code, 200)
            instructions = complete.call_args.args[3]
        self.assertIn('"title": "Beta"', instructions)
        self.assertIn('"previous_page": {"page": "Feed details", "feed_id": %d, "title": "Alpha"}' % first.id, instructions)
        self.assertIn('never ask which one', scope.INSTRUCTIONS)
        with closing(core.connect_db(self.db)) as conn:
            details = [json.loads(row[0]) for row in conn.execute("SELECT details FROM assistant_audit WHERE kind='user_message' ORDER BY id")]
        self.assertEqual([entry['page']['title'] for entry in details], ['Alpha', 'Beta'])


if __name__ == '__main__':
    unittest.main()
