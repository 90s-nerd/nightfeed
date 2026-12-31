"""Settings questions find their help, including when a word is mistyped."""
import unittest

import test_assistant as fixtures
from rss_site_bridge import assistant_page as pages
from rss_site_bridge.auth import DEFAULTS


class HelpTests(unittest.TestCase):
    setUp = fixtures.AssistantTests.setUp

    def titles(self, query):
        return [article['title'] for article in self.services.call('search_help', dict(query=query))['articles']]

    def test_security_settings_have_help(self):
        for query, title in {
            'Maximum session duration': 'Sessions and automatic sign-out',
            'Sign out after inactivity (minutes)': 'Sessions and automatic sign-out',
            'password lockout': 'Password lockout',
            'trusted reverse proxy': 'Trusted reverse proxy',
            'OpenID Connect': 'Single sign-on with OpenID Connect',
        }.items():
            with self.subTest(query=query): self.assertEqual(self.titles(query)[0], title)

    def test_misspelled_words_still_find_the_article(self):
        for query in ('Maximum session duration - Caplin this', 'maximun sesion duraton'):
            with self.subTest(query=query): self.assertEqual(self.titles(query)[0], 'Sessions and automatic sign-out')

    def test_no_match_lists_the_topics_instead_of_nothing(self):
        result = self.services.call('search_help', dict(query='xyzzyq'))
        self.assertEqual(result['articles'], [])
        self.assertIn('Password lockout', result['help_topics'])

    def test_help_states_the_real_defaults(self):
        article = self.services.call('search_help', dict(query='Maximum session duration'))['articles'][0]['text']
        self.assertIn(f"{DEFAULTS['session_minutes']} (12 hours) by default", article)
        self.assertIn(f"1 to 1440, {DEFAULTS['idle_minutes']} by default", article)

    def test_settings_pages_send_only_their_name(self):
        self.assertEqual(pages.describe(self.services, '/settings/security'), dict(page='Security settings'))


if __name__ == '__main__':
    unittest.main()
