"""Card wording, undo, page suggestions and in-answer item actions."""
from contextlib import closing
import json
import re
import unittest
from unittest.mock import patch

import test_assistant as fixtures
from rss_site_bridge import app as core, assistant_cards as cards, assistant_page as pages, assistant_provider as provider, assistant_scope as scope, assistant_undo as undo
from rss_site_bridge.assistant_services import Access, Services


class CardTests(unittest.TestCase):
    setUp = fixtures.AssistantTests.setUp
    create_feed = fixtures.AssistantTests.create_feed
    activate = fixtures.AssistantTests.activate
    seed_notifications = fixtures.AssistantTests.seed_notifications

    def chat(self):
        self.activate()
        self.token = self.client.post('/api/assistant/conversations').get_json()['id']
        return Services(self.db, Access('user:1', chat=True, conversation=self.token))

    def items(self, feed, count=3):
        with closing(core.connect_db(self.db)) as conn:
            for n in range(count):
                conn.execute("INSERT INTO feed_items(profile_id,title,link,summary,discovered_at) VALUES(?,?,?,'','2026-01-01T00:00:00+00:00')", (feed.id, f'Item {n}', f'https://example.com/{feed.id}/{n}'))
            conn.commit()
            return [row[0] for row in conn.execute('SELECT id FROM feed_items WHERE profile_id=? ORDER BY id', (feed.id,))]

    def rows(self, sql, *values):
        with closing(core.connect_db(self.db)) as conn: return [tuple(row) for row in conn.execute(sql, values)]

    def post(self, action, draft):
        return self.client.post(f"/api/assistant/conversations/{self.token}/{action}/{draft['draft_id']}", json={})

    def test_feed_change_reads_plainly_and_can_be_undone_once(self):
        service, feed = self.chat(), self.create_feed()
        draft = service.call('propose_feed_change', dict(feed_id=feed.id, config=dict(refresh_interval_minutes=120, exclude_filter_rules='beta')))
        view = cards.present(self.db, service.access, dict(kind='draft', data=draft))['data']['view']
        self.assertEqual((view['title'], view['approve'], view['danger']), (f'Change {feed.feed_title}', 'Save changes', False))
        rows = {row['label']: (row['before'], row['after']) for row in view['rows']}
        self.assertEqual(rows['Skips'], ('nothing', 'titles with “beta”'))
        self.assertEqual(rows['Checks'][1], 'every 2 hours')
        self.assertEqual(set(rows), {'Skips', 'Checks'})
        applied = self.post('apply', draft).get_json()
        self.assertTrue(applied['view']['undoable'])
        self.assertIn('Check now', [step['label'] for step in applied['view']['next']])
        before = core.get_profile_by_id(self.db, feed.id)
        self.assertEqual(before.exclude_filter_rules, 'beta')
        undone = self.post('undo', draft)
        self.assertEqual(undone.status_code, 200, undone.get_json())
        self.assertFalse(undone.get_json()['view'].get('undoable'))
        after = core.get_profile_by_id(self.db, feed.id)
        self.assertEqual((after.exclude_filter_rules, after.refresh_interval_minutes), (feed.exclude_filter_rules, feed.refresh_interval_minutes))
        self.assertEqual(self.post('undo', draft).status_code, 409)
        shown = self.client.get(f'/api/assistant/conversations/{self.token}').get_json()['messages']
        self.assertIn('Undone', shown[-1]['cards'][0]['data']['view']['headline'])
        history = json.loads(self.rows('SELECT history FROM assistant_conversations WHERE id=?', self.token)[0][0])
        self.assertIn('undid this change', history[-1]['content'])

    def test_undo_never_overwrites_a_later_edit(self):
        service, feed = self.chat(), self.create_feed()
        draft = service.call('propose_feed_change', dict(feed_id=feed.id, config=dict(exclude_filter_rules='beta')))
        self.post('apply', draft)
        with closing(core.connect_db(self.db)) as conn:
            conn.execute("UPDATE profiles SET last_status='ok' WHERE id=?", (feed.id,)); conn.commit()
            conn.execute("UPDATE profiles SET exclude_filter_rules='alpha' WHERE id=?", (feed.id,)); conn.commit()
        response = self.post('undo', draft)
        self.assertEqual(response.status_code, 409)
        self.assertEqual(core.get_profile_by_id(self.db, feed.id).exclude_filter_rules, 'alpha')
        # A refresh in between moves only the status, which does not block undo.
        with closing(core.connect_db(self.db)) as conn: conn.execute("UPDATE profiles SET exclude_filter_rules='beta' WHERE id=?", (feed.id,)); conn.commit()
        self.assertEqual(self.post('undo', draft).status_code, 200)
        self.assertEqual(core.get_profile_by_id(self.db, feed.id).last_status, 'ok')

    def test_undo_pause_reading_saving_and_timezone(self):
        service, feed = self.chat(), self.create_feed()
        first, second, third = self.items(feed)
        with closing(core.connect_db(self.db)) as conn: conn.execute("UPDATE feed_items SET seen_at='2026-01-02' WHERE id=?", (first,)); conn.commit()
        for name, arguments, sql in [
                ('propose_feed_state', dict(feed_id=feed.id, active=False), 'SELECT active FROM profiles'),
                ('propose_topic_action', dict(action='mark_all_read'), 'SELECT id,seen_at FROM feed_items'),
                ('propose_topic_action', dict(action='save', item_id=second), 'SELECT id,saved_at FROM feed_items'),
                ('propose_timezone', dict(timezone_name='Europe/Paris'), 'SELECT timezone_name FROM app_settings UNION ALL SELECT schedule_timezone FROM profiles')]:
            with self.subTest(name=name):
                before = self.rows(sql)
                draft = service.call(name, arguments)
                self.assertEqual(self.post('apply', draft).status_code, 200)
                self.assertNotEqual(self.rows(sql), before)
                self.assertEqual(self.post('undo', draft).status_code, 200)
                self.assertEqual(self.rows(sql), before)
        self.seed_notifications(feed.id, 2)
        draft = service.call('propose_notification_action', dict(action='mark_all_read'))
        self.post('apply', draft)
        self.assertEqual(self.post('undo', draft).get_json()['browser_action'], dict(unread_notifications=2))

    def test_deleting_is_marked_dangerous_and_has_no_undo(self):
        service, feed = self.chat(), self.create_feed()
        self.items(feed)
        draft = service.call('propose_feed_maintenance', dict(feed_id=feed.id, action='delete'))
        view = cards.present(self.db, service.access, dict(kind='draft', data=draft))['data']['view']
        self.assertEqual((view['danger'], view['approve'], view['deny']), (True, 'Delete feed', 'Keep it'))
        self.assertIn('3 stored items', view['note'])
        self.assertEqual(view['alternative']['label'], 'Pause it instead')
        self.assertFalse(self.post('apply', draft).get_json()['view']['undoable'])
        self.assertEqual(self.post('undo', draft).status_code, 409)

    def test_deleting_all_notifications_says_how_many_and_asks_once(self):
        service, feed = self.chat(), self.create_feed()
        self.seed_notifications(feed.id, 5)
        def view(**arguments):
            draft = service.call('propose_notification_action', dict(action='delete_all', **arguments))
            return draft, cards.present(self.db, service.access, dict(kind='draft', data=draft))['data']['view']
        def suggested(): return [item['label'] for item in pages.starters(self.services, pages.describe(self.services, '/notifications', ''))['items']]
        self.assertIn('Delete them all', suggested())
        draft, shown = view()
        self.assertEqual((shown['title'], shown['approve'], shown['danger']), ('Delete all 5 notifications?', 'Delete all 5', True))
        self.assertEqual(shown['note'], 'None of them have been read yet.')
        self.assertEqual(shown['warning'], 'This can’t be undone.')
        core.mark_notification_read(self.db, 1)
        self.assertIn('Delete the read ones', suggested())
        _, shown = view(feed_id=feed.id)
        self.assertEqual((shown['title'], shown['note']), (f'Delete all 5 notifications from {feed.feed_title}?', '4 of them are unread.'))
        self.assertEqual(core.count_unread_notifications(self.db), 4)
        applied = self.post('apply', draft).get_json()
        self.assertEqual(applied['view']['headline'], '5 notifications deleted')
        self.assertFalse(applied['view']['undoable'])
        self.assertEqual(self.rows('SELECT COUNT(*) FROM notifications'), [(0,)])
        self.assertNotIn('Delete them all', suggested())

    def test_every_notification_delete_is_worded_as_a_delete(self):
        service, feed = self.chat(), self.create_feed()
        def view(**arguments):
            draft = service.call('propose_notification_action', arguments)
            shown = cards.present(self.db, service.access, dict(kind='draft', data=draft))['data']['view']
            return shown['title'], shown['approve'], shown['deny'], shown['danger'], shown['warning']
        warning = 'This can’t be undone.'
        self.seed_notifications(feed.id, 1)
        single = ('Delete 1 notification?', 'Delete', 'Keep it', True, warning)
        self.assertEqual(view(action='delete', notification_id=1), single)
        self.assertEqual(view(action='delete_all'), single)
        self.seed_notifications(feed.id, 2)
        core.mark_notification_read(self.db, 1); core.mark_notification_read(self.db, 2)
        self.assertEqual(view(action='delete_read'), ('Delete 2 notifications?', 'Delete', 'Keep them', True, warning))

    def test_undo_is_bound_to_its_conversation_and_owner(self):
        service, feed = self.chat(), self.create_feed()
        draft = service.call('propose_feed_state', dict(feed_id=feed.id, active=False))
        self.post('apply', draft)
        for access in (Access('user:2', chat=True, conversation=self.token), Access('user:1', chat=True, conversation='other')):
            with self.assertRaises(ValueError): undo.undo(Services(self.db, access), draft['draft_id'])
        self.assertFalse(core.get_profile_by_id(self.db, feed.id).active)

    def test_every_page_with_the_assistant_has_its_own_context_and_suggestions(self):
        self.chat()
        feed = self.create_feed()
        self.items(feed)
        self.seed_notifications(feed.id, 1)
        skipped = re.compile(r'^/(api|static|auth|oauth|mcp|\.well-known|manifest|service-worker|feeds/)|/(stream|screenshot|state|downloads)')
        paths = {re.sub(r'<int:\w+>', '1', rule.rule) for rule in self.app.url_map.iter_rules() if 'GET' in rule.methods and not skipped.search(rule.rule)}
        self.assertIn('/settings/api-keys', paths)
        titles = {}
        for path in sorted(paths):
            with self.subTest(path=path):
                value = self.client.get('/api/assistant/starters', query_string=dict(path=path)).get_json()
                self.assertTrue(value['page'] and value['place'], value)
                self.assertGreaterEqual(len(value['items']), 2)
                self.assertLessEqual(len(value['items']), 4)
                titles[path] = value['title'], tuple(item['label'] for item in value['items'])
        self.assertNotEqual(titles['/'], titles['/feeds'])
        self.assertEqual(self.client.get('/api/assistant/starters', query_string=dict(path='/nowhere')).get_json()['title'], 'What can I do for you?')

    def test_suggestions_follow_the_state_of_the_page(self):
        feed = self.create_feed()
        self.items(feed)
        def labels(path, search=''): return [item['label'] for item in pages.starters(self.services, pages.describe(self.services, path, search))['items']]
        self.assertIn('Show the 3 new items', labels(f'/profiles/{feed.id}'))
        self.assertEqual(labels(f'/profiles/{feed.id}', '?view=configuration')[0], 'Change its schedule or filters')
        self.assertIn('Save it for later', labels(f'/profiles/{feed.id}', '?item=1'))
        self.assertIn('Tell me when more “linux” arrives', labels('/', '?q=linux'))
        with closing(core.connect_db(self.db)) as conn: conn.execute("UPDATE profiles SET last_status='error'"); conn.commit()
        self.assertIn('Fix the failing feed', labels('/feeds'))
        with closing(core.connect_db(self.db)) as conn: conn.execute('UPDATE profiles SET active=0'); conn.commit()
        self.assertEqual(labels(f'/profiles/{feed.id}')[0], 'Find out why it’s failing')
        self.assertIn('Resume it', labels(f'/profiles/{feed.id}'))
        for prompt in ('Show new items in this feed', 'Show items in this feed', 'Show new items from all feeds', 'Show unread notifications', 'Show items added today from all feeds', 'Show saved items'):
            self.assertIsNotNone(scope.listing_query(dict(content=prompt)), prompt)

    def test_linked_items_carry_live_state_within_permissions(self):
        first, second = self.create_feed(feed_title='Alpha'), self.create_feed(feed_title='Beta')
        one, two = self.items(first, 1)[0], self.items(second, 1)[0]
        text = f'- [A](/profiles/{first.id}?item={one})\n- [B](/profiles/{second.id}?item={two})\n- [C](https://example.com/profiles/1?item={one}9)'
        self.assertEqual([item['id'] for item in cards.linked_items(self.db, Access('user:1'), text)], [one, two])
        self.assertEqual([item['id'] for item in cards.linked_items(self.db, Access('key:1', feed_ids=(second.id,)), text)], [two])

    def test_retry_replaces_the_failed_turn(self):
        self.chat()
        path = f'/api/assistant/conversations/{self.token}'
        with patch.object(provider, 'complete', side_effect=RuntimeError('down')):
            self.client.post(path + '/messages', json=dict(message='Tidy this up')).get_data()
        shown = self.client.get(path).get_json()['messages']
        self.assertTrue(shown[-1]['error'])
        with patch.object(provider, 'complete', return_value=dict(role='assistant', content='Done.', tool_calls=[])):
            self.client.post(path + '/messages', json=dict(message='Tidy this up', retry=True)).get_data()
        shown = self.client.get(path).get_json()['messages']
        self.assertEqual([(m['role'], m['content']) for m in shown], [('user', 'Tidy this up'), ('assistant', 'Done.')])


if __name__ == '__main__':
    unittest.main()
