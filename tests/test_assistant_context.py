"""Replays of a real chat that lost context and kept asking for a typed yes."""
import json
import unittest
from unittest.mock import patch

import test_assistant as fixtures
from rss_site_bridge import app as core, assistant as ai, assistant_context as memory, assistant_provider as provider, assistant_scope as scope
from rss_site_bridge.assistant_services import Access, Services

OLD, NEW = 'https://old.example/', 'https://new.example/'
PAGE = '<div class="box"><p><strong><a href="https://new.example/topic/1">Linux stable</a></strong></p><p><strong><a href="https://files.example/x">Linux mirror</a></strong></p></div>'


def call(name, **arguments):
    return dict(id='call-' + name, type='function', function=dict(name=name, arguments=json.dumps(arguments)))


def reply(content='', *calls):
    return dict(role='assistant', content=content, tool_calls=list(calls))


class PermissionTests(unittest.TestCase):
    def test_only_requests_for_permission_are_retried_or_get_yes_no_buttons(self):
        for text in ['Found it.\n\nWould you like me to propose these updated selectors for the feed?', 'I can do that. May I proceed?', 'If so, should I retry?']:
            self.assertTrue(memory.asks_permission(text), text)
            self.assertEqual(memory.reply_choices(text), memory.YES_NO)
        for text in ['Which feed should I use?', 'What title should I watch for?', 'Would you like me to try? Tell me.', 'Done.', 'Would you like to see more?']:
            self.assertFalse(memory.asks_permission(text), text)
            self.assertEqual(memory.reply_choices(text), [])
        # Yes/no cannot answer a choice between alternatives.
        self.assertEqual(memory.reply_choices('Would you like me to use hourly or daily?'), [])


class ContextTests(unittest.TestCase):
    setUp = fixtures.AssistantTests.setUp
    create_feed = fixtures.AssistantTests.create_feed
    activate = fixtures.AssistantTests.activate
    oauth_token = fixtures.AssistantTests.oauth_token
    mcp = fixtures.AssistantTests.mcp

    def run_chat(self, history, replies):
        events = []
        with patch.object(provider, 'complete', side_effect=replies) as complete:
            ai.run_turn(self.db, self.access, dict(name='Fixture', model='fixture'), history, {}, lambda k, v: events.append((k, v)))
        return events, complete

    def test_permission_question_becomes_an_approval_card_in_the_same_turn(self):
        feed = self.create_feed()
        history = [dict(role='user', content='Fix the Releases feed')]
        events, complete = self.run_chat(history, [
            reply('The title selector is too broad.\n\nWould you like me to propose the change?'),
            reply('', call('propose_feed_change', feed_id=feed.id, config=dict(title_selector='article a')))])
        self.assertIn('Would you like me to propose the change?', complete.call_args.args[3])
        self.assertEqual([v['kind'] for k, v in events if k == 'card'], ['draft'])
        # The discarded reply stays readable in Activity and never reaches the conversation.
        self.assertEqual(history[0]['_activity'][0]['label'], 'Draft, not used')
        self.assertNotIn('Would you like me', json.dumps([{key: value for key, value in item.items() if key != '_activity'} for item in history]))
        self.assertEqual(core.get_profile_by_id(self.db, feed.id).title_selector, 'a')  # Still needs Approve.

    def test_repeated_permission_question_is_bounded_and_answered_with_buttons(self):
        history = [dict(role='user', content='Fix it')]
        events, complete = self.run_chat(history, [reply('Shall I try again?') for _ in range(3)])
        self.assertEqual(complete.call_count, 3)
        self.assertEqual(history[-1]['_choices'], memory.YES_NO)
        self.assertEqual([v.get('choices') for k, v in events if k == 'message' and v['content']], [memory.YES_NO])
        self.assertEqual(ai.visible_history(history)[-1]['choices'], memory.YES_NO)

    def test_provider_failure_during_retry_keeps_the_first_answer(self):
        history = [dict(role='user', content='Fix it')]
        self.run_chat(history, [reply('The site moved. Shall I update it?'), ValueError('provider down')])
        self.assertEqual(history[-1]['content'], 'The site moved. Shall I update it?')

    def test_offer_choices_ends_the_turn_with_buttons(self):
        history = [dict(role='user', content='Check a feed')]
        events, complete = self.run_chat(history, [reply('Two feeds are failing.', call('offer_choices', question='Which feed?', choices=['Alpha', 'Beta']))])
        self.assertEqual(complete.call_count, 1)
        self.assertEqual(history[-1]['content'], 'Two feeds are failing.\n\nWhich feed?')
        self.assertEqual(events[-1], ('message', dict(content='Two feeds are failing.\n\nWhich feed?', choices=['Alpha', 'Beta'])))
        with self.assertRaises(ValueError): self.services.call('offer_choices', dict(question='Which?', choices=['Same', 'Same']))
        with self.assertRaises(ValueError): Services(self.db, Access('user:1')).call('offer_choices', dict(question='Which?', choices=['A', 'B']))

    def test_low_impact_action_applies_without_a_card_but_bulk_and_mcp_do_not(self):
        feed = self.create_feed()
        with core.closing(core.connect_db(self.db)) as conn:
            for n in range(2): conn.execute("INSERT INTO feed_items(profile_id,title,link,summary,discovered_at) VALUES(?,?,?,'','2026-01-01T00:00:00+00:00')", (feed.id, f'Item {n}', f'https://example.com/{n}'))
            conn.commit()
        history = [dict(role='user', content='Save the first item')]
        events, _ = self.run_chat(history, [reply('', call('propose_topic_action', action='save', item_id=1)), reply('Saved it.')])
        self.assertEqual([v['kind'] for k, v in events if k == 'card'], ['result'])
        self.assertTrue(self.services.call('get_topic', dict(item_id=1))['saved'])
        history = [dict(role='user', content='Mark everything read')]
        events, _ = self.run_chat(history, [reply('', call('propose_topic_action', action='mark_all_read'))])
        self.assertEqual([v['kind'] for k, v in events if k == 'card'], ['draft'])
        self.assertFalse(self.services.call('get_topic', dict(item_id=1))['seen'])
        key = self.oauth_token()
        self.mcp(key, 'tools/call', dict(name='propose_topic_action', arguments=dict(action='save', item_id=2)))
        self.assertFalse(self.services.call('get_topic', dict(item_id=2))['saved'])

    def test_approved_change_is_remembered_with_old_and_new_values(self):
        self.activate()
        feed = self.create_feed()
        token = self.client.post('/api/assistant/conversations').json['id']
        self.access.conversation = token
        draft = self.services.call('propose_feed_change', dict(feed_id=feed.id, config=dict(title_selector='article a')))
        question = dict(role='assistant', content='Would you like me to propose it?')
        with core.closing(core.connect_db(self.db)) as conn:
            conn.execute('UPDATE assistant_conversations SET history=? WHERE id=?', (json.dumps([question]), token)); conn.commit()
        self.assertEqual(self.client.post(f'/api/assistant/conversations/{token}/apply/{draft["draft_id"]}').status_code, 200)
        with core.closing(core.connect_db(self.db)) as conn:
            history = json.loads(conn.execute('SELECT history FROM assistant_conversations WHERE id=?', (token,)).fetchone()[0])
        self.assertIn('"title_selector": {"from": "a", "to": "article a"}', history[-1]['content'])
        self.assertEqual(ai.visible_history(history)[-1]['content'], '')
        history.append(dict(role='user', content='Do the same for the other feed'))
        context = scope.model_context(history, {})
        self.assertIn('article a', context['applied_changes'][0])
        self.assertIsNone(context['pending_followup'])  # Approval settled the older question.

    def test_pending_question_keeps_the_original_request_past_acknowledgements(self):
        history = [dict(role='user', content='Fix feed 4'), dict(role='assistant', content='Inspect it?'), dict(role='user', content='Yes'),
                   dict(role='assistant', content='Try another selector?'), dict(role='user', content='Yes')]
        self.assertEqual(scope.pending_followup(history)['request'], 'Fix feed 4')

    def test_only_recent_page_snapshots_are_sent_and_history_is_not_mutated(self):
        history = []
        for index, url in enumerate([NEW, OLD, NEW]):
            history += [dict(role='assistant', content='', tool_calls=[dict(id=str(index), function=dict(name='inspect_source'))]),
                        dict(role='tool', tool_call_id=str(index), content=json.dumps(dict(source_url=url, untrusted_html='x' * 40000)))]
        compact = memory.compact_sources(history)
        self.assertEqual(['untrusted_html' in m['content'] for m in compact if m['role'] == 'tool'], [False, True, True])
        self.assertTrue(all('untrusted_html' in m['content'] for m in history if m['role'] == 'tool'))
        self.assertEqual(memory.compact_sources(compact), compact)

    def test_feed_lookup_ignores_punctuation_and_offers_the_real_names(self):
        self.create_feed(feed_title='[Mal] Recently Added'); self.create_feed(feed_title='Other')
        found = self.services.call('list_feeds', dict(query='mal recently added'))
        self.assertEqual([f['feed_title'] for f in found['feeds']], ['[Mal] Recently Added'])
        missing = self.services.call('list_feeds', dict(query='nonexistent'))
        self.assertEqual(missing['total_count'], 0)
        self.assertEqual({f['feed_title'] for f in missing['available_feeds']}, {'[Mal] Recently Added', 'Other'})

    def test_failed_extraction_explains_redirects_and_missed_links(self):
        feed = self.create_feed(source_url=OLD)
        with patch('rss_site_bridge.assistant_services.fetch_document', return_value=core.FetchedDocument(PAGE, NEW)):
            with self.assertRaises(ValueError) as raised:
                self.services.call('preview_feed', dict(feed_id=feed.id, config=dict(item_selector='.box p', title_selector='strong', link_selector="a[href^='https://old.example']", summary_selector='')))
        text = str(raised.exception)
        self.assertIn('Matched nodes did not contain usable titles and links.', text)
        facts = json.loads(text.split('(untrusted page data): ')[1])
        self.assertEqual(facts['redirected'], {'from': OLD, 'to': NEW})
        self.assertEqual((facts['items_matched'], facts['with_title'], facts['with_link']), (2, 2, 0))
        self.assertIn('https://new.example/topic/1', facts['links_missed_by_link_selector'])
        config, _ = self.services.config(dict(item_selector='.box p', title_selector='strong', link_selector='strong a'), feed.id)
        facts = json.loads(memory.explain_extraction(config, OLD, core.FetchedDocument(PAGE, NEW)).split('data): ')[1])
        self.assertEqual(facts['offsite_examples'], [dict(title='Linux mirror', href='https://files.example/x')])

    def test_repair_keeps_a_working_title_selector_after_the_site_moves(self):
        # The exported chat replaced ":scope" with "strong", losing names outside the link.
        page = '<div class="box">' + ''.join(f'<p>{name} (2026) <strong><a href="{NEW}topic/{n}">[1080p]</a></strong></p>' for n, name in enumerate(['Hello Kadhal', 'Gossip Hour'])) + '</div>'
        old = dict(source_url=OLD, item_selector='.box p', title_selector=':scope', link_selector="a[href^='https://old.example']", summary_selector='')
        feed = self.create_feed(**old)
        with patch('rss_site_bridge.assistant_services.fetch_document', return_value=core.FetchedDocument(page, NEW)):
            with self.assertRaisesRegex(ValueError, 'Only link_selector fails'):
                self.services.call('preview_feed', dict(feed_id=feed.id, config={}))
            narrowed = dict(title_selector='strong', link_selector='strong a')
            with self.assertRaisesRegex(ValueError, r'cuts text from 2 titles.*Hello Kadhal'):
                self.services.call('propose_feed_change', dict(feed_id=feed.id, config=narrowed))
            draft = self.services.call('propose_feed_change', dict(feed_id=feed.id, config=dict(link_selector='strong a')))
            self.assertEqual(draft['payload']['preview']['items'][0]['title'], 'Hello Kadhal (2026) [1080p]')
            self.assertNotIn('_document', draft['payload'])
            draft = self.services.call('propose_feed_change', dict(feed_id=feed.id, config=narrowed, accept_shorter_titles=True))
            self.assertEqual(draft['payload']['preview']['items'][0]['title'], '[1080p]')

    def test_errors_name_the_unsupported_setting_and_missing_feed(self):
        with self.assertRaisesRegex(ValueError, 'Unknown: allow_offsite_links'):
            self.services.call('propose_feed_change', dict(config=dict(allow_offsite_links=True)))
        with self.assertRaisesRegex(ValueError, 'Pass feed_id to edit'):
            self.services.call('propose_feed_change', dict(config=dict(title_selector='strong')))


if __name__ == '__main__':
    unittest.main()
