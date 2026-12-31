"""Check that Safe Browser's live view keeps up with a moving page, skips pictures when slow, and falls back."""
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Thread
from unittest.mock import patch
import base64
import logging
import re
import sys
import time

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))
from playwright.sync_api import Page, sync_playwright, expect
from werkzeug.serving import make_server
from rss_site_bridge import app as core
from rss_site_bridge.app import _safe_browser_sessions
from rss_site_bridge.shared_browser import shared_browser
from ui_auth_support import create_ui_app, authenticate_page

logging.disable(logging.CRITICAL)
original_route = Page.route
ROWS = ''.join(f'<div style="height:60px;background:hsl({n * 17 % 360},70%,60%)">Row {n}</div>' for n in range(400))
COUNT_PICTURES = '''() => {
  window.pictures = 0;
  new MutationObserver(() => { window.pictures++; }).observe(document.querySelector('[data-browser-screen]'), {attributeFilter: ['src']});
}'''


def fixture_route(page, pattern, handler, **kwargs):
    def handle(route):
        if route.request.url == 'https://live-view.example.test/':
            route.fulfill(content_type='text/html', body=f'<title>Long page</title><body style="margin:0">{ROWS}')
        elif route.request.url == 'https://live-view.example.org/moving':
            route.fulfill(content_type='text/html', body='''<title>Moving page</title><div id="box" style="width:200px;height:200px;background:teal"></div>
                <script>let n = 0; const step = () => { box.style.marginLeft = (n++ % 300) + 'px'; requestAnimationFrame(step); }; step();</script>''')
        else:
            handler(route)
    return original_route(page, pattern, handle, **kwargs)


with TemporaryDirectory() as temp, patch.object(Page, 'route', fixture_route):
    app = create_ui_app({'DATABASE_PATH': Path(temp) / 'browser.db', 'START_SCHEDULER': False, 'TESTING': True})
    server = make_server('127.0.0.1', 0, app, threaded=True)
    Thread(target=server.serve_forever, daemon=True).start()
    origin = f'http://127.0.0.1:{server.server_port}'
    try:
        with sync_playwright() as pw:
            browser = pw.chromium.launch(headless=True)
            context = browser.new_context(viewport={'width': 1440, 'height': 900}, has_touch=True)
            page = context.new_page()
            errors, requests = [], []
            page.on('pageerror', lambda error: errors.append(str(error)))
            page.on('request', lambda request: requests.append(request.url.rsplit('/', 1)[-1]))
            authenticate_page(page, app, origin)

            def open_page(address):
                page.get_by_role('textbox', name='Website URL').fill(address)
                page.get_by_role('button', name='Go', exact=True).click()

            page.goto(origin + '/safe-browser')
            screen = page.locator('[data-browser-screen]')
            session = next(iter(_safe_browser_sessions.values()))
            open_page('live-view.example.test/')
            expect(page.locator('[data-browser-title]')).to_have_text('Long page')
            expect(screen).to_have_attribute('src', re.compile('^blob:'))

            # Scrolling shows many steps, not a jump.
            page.evaluate(COUNT_PICTURES)
            screen.hover()
            requests.clear()
            started = time.monotonic()
            while time.monotonic() - started < 2:
                page.mouse.wheel(0, 40)
                page.wait_for_timeout(16)
            scroll_rate = page.evaluate('window.pictures') / 2
            assert scroll_rate >= 10, scroll_rate
            assert 'screenshot' not in requests, requests

            # The last picture is where the page came to rest.
            page.wait_for_timeout(600)
            assert session.execute('state')['scroll_y'] > 1000
            settled = 'data:image/jpeg;base64,' + base64.b64encode(session.execute('screenshot')).decode()
            assert page.evaluate('''async settled => {
              const pixels = async source => {
                const image = new Image(); image.src = source; await image.decode();
                const canvas = document.createElement('canvas'); canvas.width = image.width; canvas.height = image.height;
                canvas.getContext('2d').drawImage(image, 0, 0); return canvas.toDataURL();
              };
              return await pixels(document.querySelector('[data-browser-screen]').src) === await pixels(settled);
            }''', settled), 'The live view stopped before the last change'

            # A finger drag scrolls by the distance it covered.
            before = session.execute('state')['scroll_y']
            box = screen.bounding_box()
            touch = context.new_cdp_session(page)
            for step in range(11):
                touch.send('Input.dispatchTouchEvent', {'type': 'touchMove' if step else 'touchStart',
                                                        'touchPoints': [{'x': box['x'] + 300, 'y': box['y'] + 400 - step * 20}]})
            touch.send('Input.dispatchTouchEvent', {'type': 'touchEnd', 'touchPoints': []})
            page.wait_for_timeout(500)
            moved = session.execute('state')['scroll_y'] - before
            assert abs(moved - 200 * 1280 / box['width']) < 20, moved

            # The view carries on across sites.
            open_page('live-view.example.org/moving')
            expect(page.locator('[data-browser-title]')).to_have_text('Moving page')
            page.evaluate('window.pictures = 0')
            page.wait_for_timeout(2000)
            moving_rate = page.evaluate('window.pictures') / 2
            assert moving_rate >= 10, moving_rate

            # A page that shows pictures slowly gets fewer of them rather than old ones.
            page.evaluate('''() => {
              const send = window.fetch;
              window.fetch = async (...args) => {
                if (String(args[1]?.body).includes('"shown"')) await new Promise(resolve => setTimeout(resolve, 700));
                return send(...args);
              };
              window.pictures = 0;
            }''')
            page.wait_for_timeout(4000)
            assert page.evaluate('window.pictures') / 4 < moving_rate / 2
            assert session.live._allowed <= 2, session.live._allowed

            # Leaving stops the browser's work; without a live view the page asks for screenshots.
            page.reload()
            for _ in range(80):
                if session.live.viewer is None:
                    break
                page.wait_for_timeout(100)
            assert session.live.viewer is None, 'The view kept running after the page was left'
            core.SAFE_BROWSER_MAX_LIVE_VIEWS = 0
            page.goto(origin + '/safe-browser')
            requests.clear()
            open_page('live-view.example.test/')
            expect(page.locator('[data-browser-title]')).to_have_text('Long page')
            page.wait_for_timeout(1000)
            assert 'screenshot' in requests, requests
            assert not errors, errors
            browser.close()
    finally:
        for session in list(_safe_browser_sessions.values()):
            session.stop()
        shared_browser.close()
        server.shutdown()
print(f'PASS: {scroll_rate:.0f} pictures a second while scrolling and {moving_rate:.0f} on a moving page, the last change is shown, '
      'slow pages get fewer pictures, leaving stops the view, and screenshots are used without it.')
