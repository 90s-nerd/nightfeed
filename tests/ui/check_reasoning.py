"""Reasoning effort in settings and chat, with an isolated database and fake AI provider."""
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Thread
from unittest.mock import patch
import logging
import os
import sys

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / 'tests'))
os.environ['NIGHTFEED_SECURE_COOKIES'] = '0'

from auth_support import authenticated_client
from rss_site_bridge import app as core
from werkzeug.serving import make_server
from playwright.sync_api import sync_playwright, expect

logging.disable(logging.CRITICAL)
used = []


def fake_complete(config, history, tools, system, on_delta=None):
    used.append(config.get('reasoning_effort'))
    return dict(role='assistant', content=f'Reply {len(used)}.', tool_calls=[])


with TemporaryDirectory(dir=ROOT / '.test-preview') as temp:
    app = core.create_app(dict(TESTING=True, DATABASE_PATH=Path(temp) / 'ui.db', START_SCHEDULER=False))
    client = authenticated_client(app)
    server = make_server('127.0.0.1', 0, app, threaded=True)
    Thread(target=server.serve_forever, daemon=True).start()
    address = f'http://127.0.0.1:{server.server_port}'
    try:
        with patch('rss_site_bridge.assistant_provider.test_connection', return_value={}), patch('rss_site_bridge.assistant_provider.complete', side_effect=fake_complete), sync_playwright() as playwright:
            browser = playwright.chromium.launch()
            context = browser.new_context(viewport={'width': 1440, 'height': 1000}, device_scale_factor=2)
            context.add_cookies([dict(name='nightfeed_auth', value=client.get_cookie('nightfeed_auth').value, url=address)])
            page = context.new_page()
            errors = []
            page.on('pageerror', lambda error: errors.append(str(error)))
            effort = page.locator('[data-assistant-effort]')
            more = page.get_by_label('More options', exact=True)

            def send(text):
                count = len(used)
                page.get_by_label('Message', exact=True).fill(text)
                page.get_by_role('button', name='Send message', exact=True).click()
                expect(page.get_by_text(f'Reply {count + 1}.', exact=True)).to_be_visible()
                expect(page.get_by_role('button', name='Stop response', exact=True)).to_be_hidden()

            def choose(value):
                more.click(); effort.select_option(value); more.click()

            def new_chat():
                page.get_by_label('Chats and tasks', exact=True).click()
                page.get_by_role('button', name='New chat', exact=True).click()

            page.goto(address + '/settings/ai')
            page.get_by_label('Connection name', exact=True).fill('Fixture')
            page.get_by_label('API type', exact=True).select_option('responses')
            page.get_by_label('API base URL', exact=True).fill('https://api.openai.com/v1')
            page.get_by_label('Model', exact=True).fill('fixture')
            page.get_by_label('Default reasoning effort', exact=True).select_option('low')
            page.get_by_role('button', name='Test and activate', exact=True).click()
            expect(page.get_by_role('status')).to_have_text('Settings saved.')
            expect(page.get_by_label('Default reasoning effort', exact=True)).to_have_value('low')
            page.screenshot(path=str(ROOT / '.test-preview/reasoning-settings.png'))

            page.goto(address + '/')
            page.get_by_role('button', name='Open Nightfeed assistant').click()
            expect(effort).to_have_value('low')
            send('Explain how feed filters work')
            choose('high')
            send('Explain how feed schedules work')
            page.reload()
            expect(effort).to_have_value('high')  # The choice stays with the chat.
            new_chat()
            expect(effort).to_have_value('low')
            choose('none')  # Chosen before the chat exists, and kept across pages.
            page.goto(address + '/settings')
            expect(page.locator('[data-assistant-panel]')).to_be_visible()
            expect(effort).to_have_value('none')
            send('Explain how feed exports work')
            new_chat()
            expect(effort).to_have_value('low')
            assert used == ['low', 'high', 'none'], used

            page.get_by_label('Chats and tasks', exact=True).click()
            page.locator('[data-assistant-conversations] button').last.click()
            expect(effort).to_have_value('high')
            page.route('**/api/assistant/conversations/*', lambda route: route.abort() if route.request.method == 'PATCH' else route.continue_())
            choose('max')
            expect(page.locator('[data-assistant-status]')).to_contain_text('Reasoning not changed.')
            expect(effort).to_have_value('high')

            for width, height in ((390, 844), (320, 568)):
                page.set_viewport_size({'width': width, 'height': height})
                more.click()
                box = page.locator('.assistant-shortcuts .assistant-popover').bounding_box()
                assert box['x'] >= 0 and box['y'] >= 0 and box['x'] + box['width'] <= width, box
                control = effort.bounding_box()
                assert control['height'] >= 44 and control['x'] + control['width'] <= box['x'] + box['width'], control
                page.screenshot(path=str(ROOT / f'.test-preview/reasoning-chat-{width}.png'))
                more.click()
            page.goto(address + '/settings/ai')
            assert page.evaluate('document.documentElement.scrollWidth <= innerWidth')
            assert not errors, errors
            browser.close()
    finally:
        server.shutdown()
print('PASS: default and per-chat reasoning effort, new chats, reloads, failed saves and phone layouts.')
