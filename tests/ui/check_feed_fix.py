"""A broken feed offers one repair: allow a moved site's links, or hand the problem to the assistant."""
from contextlib import closing
from pathlib import Path
import sys
import tempfile
import time
from threading import Thread
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[2]
sys.path[:0] = [str(ROOT), str(ROOT / 'tests/ui')]
from playwright.sync_api import expect, sync_playwright
from werkzeug.serving import make_server
from rss_site_bridge.app import FeedRequest, FetchedDocument, connect_db, create_profile, get_profile_by_id
from ui_auth_support import authenticate_page, create_ui_app

HTML = '<article><a href="https://moved.example/1">Moved story</a></article>'
ASK = 'This feed stopped working because the page changed. Find out what changed and repair it.'


def fail(db, feed, error, host=''):
    with closing(connect_db(db)) as conn:
        conn.execute("UPDATE profiles SET last_status='error', last_error=?, blocked_link_host=? WHERE id=?", (error, host, feed))
        conn.commit()


with tempfile.TemporaryDirectory() as directory, sync_playwright() as pw:
    db = Path(directory) / 'fix.db'
    app = create_ui_app({'DATABASE_PATH': db, 'START_SCHEDULER': False, 'TESTING': True})
    app.template_context_processors[None].append(lambda: dict(assistant_enabled=True, assistant_voice_enabled=False))
    feed = create_profile(db, FeedRequest('News', 'https://site.example/list', 'article', 'a', 'a', '', 25, 60, 'http')).id
    server = make_server('127.0.0.1', 0, app, threaded=True)
    Thread(target=server.serve_forever, daemon=True).start()
    origin = f'http://127.0.0.1:{server.server_port}'
    browser = pw.chromium.launch(headless=True)
    try:
        # Mac, and the iPhone Duo folded and open.
        for width, height in ((1280, 800), (466, 678), (867, 669)):
            errors, sent = [], []
            page = browser.new_page(viewport={'width': width, 'height': height})
            authenticate_page(page, app, origin)
            page.on('pageerror', lambda error: errors.append(str(error)))
            with closing(connect_db(db)) as conn:
                conn.execute("UPDATE profiles SET allowed_link_host=''")
                conn.execute('DELETE FROM feed_items')
                conn.commit()
            fail(db, feed, 'Off-site topic links are blocked by default.', 'moved.example')
            page.goto(origin)
            page.get_by_role('link', name='Fix News').click()
            expect(page.locator('.feed-problem')).to_contain_text('moved.example')
            expect(page.get_by_role('button', name='Check now', exact=True)).to_be_hidden()
            with patch('rss_site_bridge.app.fetch_html', return_value=FetchedDocument(HTML, 'https://site.example/list')):
                page.get_by_role('button', name='Allow and check now').click()
                page.get_by_text('Working again.', exact=True).wait_for()
            expect(page.locator('.feed-problem')).to_have_count(0)
            assert get_profile_by_id(db, feed).allowed_link_host == 'moved.example'

            # The hand-off waits for a slow chat list, starts a new chat, and keeps a half-typed message.
            fail(db, feed, 'No topic nodes matched the item selector.')
            page.goto(f'{origin}/profiles/{feed}')

            def answer(route):
                sent.append(route.request.post_data_json)
                route.fulfill(status=200, content_type='text/event-stream', body='event: message\ndata: {"content": "I will look."}\n\nevent: done\ndata: {}\n\n')

            def slow(route):
                time.sleep(.3)
                route.continue_()
            page.route('**/api/assistant/conversations/*/messages', answer)
            page.route('**/api/assistant/starters**', slow)
            page.route('**/api/assistant/conversations', lambda route: route.fulfill(json={'id': 'new-chat'}) if route.request.method == 'POST' else route.continue_())
            composer = page.locator('[data-assistant-form] textarea')
            composer.evaluate("(input) => { input.value = 'half typed'; }")
            page.get_by_role('button', name='Ask Nightfeed to fix it').click()
            page.locator('[data-assistant-panel]').get_by_text('I will look.', exact=True).wait_for()
            assert [message['message'] for message in sent] == [ASK], sent
            assert sent[0]['path'] == f'/profiles/{feed}', sent
            expect(composer).to_have_value('half typed')

            # An open assistant takes the focus on load, so close it first.
            page.locator('[data-assistant-close]').click()
            # Without an assistant message, the settings link opens the closed part and focuses the field.
            page.goto(f'{origin}/profiles/{feed}?view=configuration#edit_item_selector')
            expect(page.locator('#edit_item_selector')).to_be_focused()
            assert page.evaluate('document.documentElement.scrollWidth <= innerWidth')
            assert not errors, errors
            page.close()
    finally:
        browser.close()
        server.shutdown()
print('Feed fixes passed at Mac and iPhone Duo sizes.')
