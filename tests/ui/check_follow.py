"""Follow a site: paste an address, check what was found, add it, or pick another way."""
from pathlib import Path
import sys
import tempfile
from threading import Thread
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[2]
sys.path[:0] = [str(ROOT), str(ROOT / 'tests/ui')]
from playwright.sync_api import expect, sync_playwright
from werkzeug.serving import make_server
from rss_site_bridge.app import FetchedDocument, list_profiles
from ui_auth_support import authenticate_page, create_ui_app

PAGE = '<title>New releases | Site</title><main>' + ''.join(f'<h2 class="t"><a href="/r/{i}">Release number {i}</a></h2>' for i in range(8)) + '</main><div id="hot">' + ''.join(f'<p class="q"><a href="/p/{i}">Popular {i}</a></p>' for i in range(5)) + '</div>'


def fetch(url, mode, **_):
    return FetchedDocument('<p>Nothing here</p>' if 'empty' in url else PAGE, url)


with tempfile.TemporaryDirectory() as directory, sync_playwright() as pw, patch('rss_site_bridge.app.fetch_html', side_effect=fetch):
    db = Path(directory) / 'follow.db'
    app = create_ui_app({'DATABASE_PATH': db, 'START_SCHEDULER': False, 'TESTING': True})
    server = make_server('127.0.0.1', 0, app, threaded=True)
    Thread(target=server.serve_forever, daemon=True).start()
    origin = f'http://127.0.0.1:{server.server_port}'
    browser = pw.chromium.launch(headless=True)
    try:
        # Mac, the iPhone Duo folded and open, and a narrow phone.
        for count, (width, height) in enumerate(((1280, 800), (466, 678), (867, 669), (320, 640)), 1):
            errors = []
            page = browser.new_page(viewport={'width': width, 'height': height})
            authenticate_page(page, app, origin)
            page.on('pageerror', lambda error: errors.append(str(error)))
            page.goto(origin + '/compose')
            address = page.get_by_label('Paste the page you usually check')
            expect(address).to_be_focused()
            address.fill(f'site{count}.example/empty')
            address.press('Enter')
            expect(page.get_by_role('alert')).to_contain_text('No list found on this page.')
            expect(address).to_have_value(f'https://site{count}.example/empty')
            address.fill(f'site{count}.example/new')
            page.get_by_role('button', name='Continue').click()
            expect(page.get_by_role('heading', level=1)).to_have_text('Found 8 items. Look right?')
            page.get_by_text('These look wrong', exact=True).click()
            page.get_by_role('button', name='Use this list instead').click()
            expect(page.get_by_role('heading', level=1)).to_have_text('Found 5 items. Look right?')
            page.get_by_role('link', name='Start over').click()
            address.fill(f'site{count}.example/new')
            page.get_by_role('button', name='Continue').click()
            page.get_by_label('Call it').fill(f'Releases {count}')
            page.get_by_label('Check', exact=True).select_option('60')
            page.wait_for_load_state()
            assert page.evaluate('document.documentElement.scrollWidth <= innerWidth')
            page.get_by_role('button', name='Add feed').click()
            expect(page.get_by_text(f'Now following Releases {count}.', exact=True)).to_be_visible()
            expect(page.locator('.topic-list').first).to_contain_text('Release number 0')
            feed = next(item for item in list_profiles(db) if item.feed_title == f'Releases {count}')
            assert (feed.refresh_interval_minutes, feed.item_count, feed.last_status) == (60, 8, 'ok')
            assert not errors, errors
            page.close()
    finally:
        browser.close()
        server.shutdown()
print('Following a site passed at Mac and phone sizes.')
