"""Settings is one list: device choices apply at once, alerts start from a search, and folded parts open from links."""
from contextlib import closing
from pathlib import Path
import sys
import tempfile
from threading import Thread

ROOT = Path(__file__).resolve().parents[2]
sys.path[:0] = [str(ROOT), str(ROOT / 'tests/ui')]
from playwright.sync_api import expect, sync_playwright
from werkzeug.serving import make_server
from rss_site_bridge.app import FeedRequest, connect_db, create_profile
from ui_auth_support import authenticate_page, create_ui_app

with tempfile.TemporaryDirectory() as directory, sync_playwright() as pw:
    db = Path(directory) / 'settings.db'
    app = create_ui_app({'DATABASE_PATH': db, 'START_SCHEDULER': False, 'TESTING': True})
    feed = create_profile(db, FeedRequest('News', 'https://site.example/list', 'article', 'a', 'a', '', 25, 60, 'http')).id
    with closing(connect_db(db)) as conn:
        conn.execute("INSERT INTO feed_items(profile_id,title,link,summary,discovered_at) VALUES(?,'Paper Kites (2026)','https://site.example/kites','','2026-12-31T00:00:00+00:00')", (feed,))
        conn.commit()
    server = make_server('127.0.0.1', 0, app, threaded=True)
    Thread(target=server.serve_forever, daemon=True).start()
    origin = f'http://127.0.0.1:{server.server_port}'
    browser = pw.chromium.launch(headless=True)
    try:
        # Mac, the iPhone Duo folded and open, and a narrow phone.
        for width, height in ((1280, 800), (466, 678), (867, 669), (320, 640)):
            errors = []
            page = browser.new_page(viewport={'width': width, 'height': height})
            authenticate_page(page, app, origin)
            page.on('pageerror', lambda error: errors.append(str(error)))
            page.context.route('https://site.example/**', lambda route: route.fulfill(body='original page'))

            page.goto(origin + '/?q=kites')
            page.get_by_role('button', name='Alert me about new matches').click()
            expect(page.get_by_role('button', name='Stop alert')).to_be_visible()
            page.reload()
            page.get_by_role('button', name='Stop alert').click()
            page.get_by_role('button', name='Alert me about new matches').click()
            expect(page.get_by_role('button', name='Stop alert')).to_be_visible()

            page.goto(origin + '/settings')
            page.get_by_role('button', name='Stop kites').click()
            expect(page.locator('[data-alert-row]')).to_have_count(0)
            expect(page.locator('#timezone_name')).to_be_hidden()
            assert page.evaluate('document.documentElement.scrollWidth <= innerWidth')
            if width == 466:
                # Nothing to press may sit under the camera in the top right corner.
                under = page.locator('a, button, select, summary').evaluate_all("els => els.filter(el => { const box = el.getBoundingClientRect(); return el.checkVisibility() && box.width > 1 && !el.closest('[inert]') && box.right > innerWidth - 84 && box.top < 170 && box.bottom > 0; }).map(el => el.outerHTML.slice(0, 80))")
                assert not under, under
            page.goto(origin + '/settings#timezone_name')
            expect(page.locator('#timezone_name')).to_be_visible()

            row = page.locator('.topic-link').first
            page.goto(origin + '/')
            assert '/safe' in row.get_attribute('href')
            page.goto(origin + '/settings')
            page.get_by_label('Open items in').select_option('browser')
            page.goto(origin + '/')
            with page.context.expect_page() as opened:
                row.click()
            assert opened.value.url == 'https://site.example/kites'
            opened.value.close()
            assert page.url == origin + '/'
            assert not errors, errors
            page.close()
    finally:
        browser.close()
        server.shutdown()
print('Settings, alerts and opening items passed at Mac and phone sizes.')
