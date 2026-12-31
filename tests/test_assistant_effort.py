"""Reasoning effort: a default in settings, a choice per chat, and the provider request."""
from contextlib import closing
import unittest
from unittest.mock import patch

import test_assistant as fixtures
from rss_site_bridge import app as core, assistant as ai, assistant_provider as provider

BASE = dict(api_type='responses', base_url='https://api.openai.com/v1', model='m', api_key='k', max_tokens=2000, timeout=45, streaming=False)
TOOL = [dict(name='t', description='d', inputSchema=dict(type='object', properties={}))]


class EffortTests(unittest.TestCase):
    setUp = fixtures.AssistantTests.setUp
    activate = fixtures.AssistantTests.activate

    def set_default(self, effort):
        existing = ai.connection(self.db, secrets_visible=True)
        config = {k: v for k, v in existing.items() if k not in ('id', 'tested', 'has_api_key', 'has_speech_key')}
        ai.save_connection(self.db, dict(config, reasoning_effort=effort), existing, tested=True)

    def sent(self, reply, **changes):
        with patch.object(provider, 'request_provider', return_value=reply) as call:
            provider.complete(dict(BASE, **changes), [dict(role='user', content='Hi')], TOOL, 'system')
        return call.call_args.kwargs['json']

    def used(self, token):
        with patch.object(provider, 'complete', return_value=dict(role='assistant', content='Done.', tool_calls=[])) as call:
            self.client.post(f'/api/assistant/conversations/{token}/messages', json=dict(message='Explain how feed filters work')).get_data()
        return call.call_args.args[0].get('reasoning_effort')

    def test_each_api_type_gets_its_own_field_and_default_sends_nothing(self):
        done, chat = dict(output=[]), dict(choices=[dict(message=dict(content='ok'))])
        self.assertEqual(self.sent(done, reasoning_effort='low')['reasoning'], dict(effort='low'))
        self.assertNotIn('reasoning', self.sent(done, reasoning_effort=''))
        openai = self.sent(chat, api_type='compatible', reasoning_effort='none')
        self.assertEqual((openai['reasoning_effort'], openai['max_completion_tokens'], 'max_tokens' in openai), ('none', 2000, False))
        local = self.sent(chat, api_type='compatible', base_url='http://ollama:11434/v1', reasoning_effort='high')
        self.assertEqual((local['reasoning_effort'], local['max_tokens']), ('high', 2000))
        plain = self.sent(chat, api_type='compatible')
        self.assertEqual((plain['max_tokens'], 'reasoning_effort' in plain), (2000, False))
        self.assertNotIn('reasoning', str(self.sent(dict(content=[]), api_type='anthropic', reasoning_effort='high')))

    def test_reply_cut_off_while_thinking_is_explained(self):
        with self.assertRaisesRegex(ValueError, 'lower reasoning effort'):
            self.sent(dict(status='incomplete', output=[dict(type='reasoning')]), reasoning_effort='high')

    def test_rejected_effort_is_named_but_not_for_voice(self):
        config = dict(BASE, reasoning_effort='xhigh')
        with patch.object(provider.requests.Session, 'post') as post:
            post.return_value.__enter__.return_value.status_code = 400
            with self.assertRaisesRegex(ValueError, 'may not support Extra high reasoning'): provider.request_provider(config, '/responses', json={})
            with self.assertRaisesRegex(ValueError, 'Check endpoint, model and credentials'): provider.request_provider(config, '/audio/transcriptions')

    def test_new_chats_start_with_the_default_and_keep_their_own_choice(self):
        self.activate(); self.set_default('low')
        create = lambda **body: self.client.post('/api/assistant/conversations', json=body).json['id']
        first, chosen = create(), create(reasoning_effort='high')
        self.assertEqual((self.used(first), self.used(chosen)), ('low', 'high'))
        path = f'/api/assistant/conversations/{first}'
        self.assertEqual(self.client.patch(path, json=dict(reasoning_effort='medium')).status_code, 200)
        self.set_default('none')
        self.assertEqual((self.used(first), self.client.get(path).json['reasoning_effort'], self.used(create())), ('medium', 'medium', 'none'))
        for bad in ({}, dict(reasoning_effort='turbo'), dict(reasoning_effort=['low']), []):
            self.assertEqual(self.client.patch(path, json=bad).status_code, 400)
        self.assertEqual(self.client.post('/api/assistant/conversations', json=dict(reasoning_effort='turbo')).status_code, 400)
        self.assertEqual(self.client.patch('/api/assistant/conversations/missing', json=dict(reasoning_effort='low')).status_code, 404)

    def test_chats_from_before_the_choice_follow_the_default(self):
        self.activate(); self.set_default('low')
        token = self.client.post('/api/assistant/conversations').json['id']
        with closing(core.connect_db(self.db)) as conn:
            conn.execute('UPDATE assistant_conversations SET reasoning_effort=NULL'); conn.commit()
        self.assertEqual(self.used(token), 'low')

    def test_setting_is_saved_and_checked(self):
        form = dict(name='Luna', api_type='responses', base_url='https://api.openai.com/v1', model='m', timeout=180, max_tokens=32000, action='test', reasoning_effort='low')
        with patch.object(provider, 'test_connection', return_value={}) as test:
            self.assertEqual(self.client.post('/settings/ai', data=form).status_code, 302)
        self.assertEqual((test.call_args.args[0]['reasoning_effort'], ai.connection(self.db)['reasoning_effort']), ('low', 'low'))
        self.assertIn('<option value="low" selected>', self.client.get('/settings/ai').get_data(as_text=True))
        self.assertEqual(self.client.post('/settings/ai', data=dict(form, action='save', reasoning_effort='turbo')).status_code, 400)


if __name__ == '__main__':
    unittest.main()
