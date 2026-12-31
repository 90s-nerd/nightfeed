"""Check that pages can't open windows or leave their site in Safe Browser, while links, sign-ins and magnets still work."""
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Thread
from unittest.mock import patch
import logging
import re
import sys

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))
from playwright.sync_api import BrowserContext, Page, expect, sync_playwright
from werkzeug.serving import make_server
from rss_site_bridge.ad_hosts import ad_hosts
from rss_site_bridge.app import _safe_browser_sessions, fetch_html_browser
from rss_site_bridge.shared_browser import shared_browser
from ui_auth_support import create_ui_app, authenticate_page

logging.disable(logging.CRITICAL)
HOME = 'https://site.example.test/'
AD = 'https://ads.example.org'
MAGNET = 'magnet:?xt=urn:btih:' + 'a' * 40 + '&dn=Fixture'
loaded = []
original_route, original_context_route = Page.route, BrowserContext.route


def at(top, html):
    return f'<div style="position:absolute;left:10px;top:{top}px;height:30px">{html}</div>'


def button(top, action):
    return at(top, f'<button style="width:200px;height:30px" onclick="{action}">Button</button>')


PAGE = '<title>Topic</title><body style="margin:0">' + ''.join((
    button(20, f"window.open('{AD}/window')"),
    button(60, f"window.open('https://ads2.example.net/window', '_blank', 'noopener'); location = '{AD}/under'"),
    button(100, f"setTimeout(() => location = '{AD}/late', 300)"),
    at(140, '<a href="https://good.example.net/plain">A plain link</a>'),
    at(180, '<a href="https://good.example.net/window" target="_blank">A link for a new window</a>'),
    at(220, f'<a href="https://good.example.net/swapped" onmousedown="this.href=\'{AD}/swapped\'">A swapped link</a>'),
    at(260, '<form method="post" action="https://signin.example.net/"><button style="width:200px;height:30px">Sign in</button></form>'),
    at(300, f'<a href="{MAGNET}" onclick="window.open(\'{AD}/magnet\')">Magnet</a>'),
    at(340, f'<iframe style="border:0;height:30px" srcdoc="<body style=margin:0><button style=\'width:200px;height:30px\' onclick=&quot;top.location=\'{AD}/frame\'&quot;>Frame</button>"></iframe>'),
    f'<a href="{AD}/cover" target="_blank" style="position:absolute;left:10px;top:380px;width:200px;height:30px;opacity:0">Hidden</a>',
    # A see-through ad layer over everything, put back whenever a script likes.
    '''<script>setInterval(() => { if (window.covered) return; window.covered = 1;
       const layer = document.createElement('div'); layer.style = 'position:fixed;inset:0;z-index:2147483647';
       layer.innerHTML = '<iframe style="width:100%;height:100%;border:0" srcdoc="<body onclick=&quot;parent.document.title=1&quot;>Show content"></iframe>';
       document.documentElement.append(layer); }, 50)</script>''',
    # A box in a corner, outside the body. The chat button is made the same way, but belongs to the page.
    '''<script>addEventListener('load', () => { for (const [name, parent] of [['box', document.documentElement], ['chat', document.body]]) {
       const corner = document.createElement('div'); corner.id = name; corner.style = 'position:fixed;right:0;bottom:0;width:90px;height:90px;z-index:2147483647';
       corner.innerHTML = '<iframe style="width:100%;height:100%;border:0" srcdoc="Hello"></iframe>'; parent.append(corner); } })</script>''',
    '<script src="https://listed.example.org/ad.js"></script>',
    at(420, '<a href="/next">Next page</a>'),
))


def fixture_route(original):
    def route(owner, pattern, handler, **kwargs):
        def handle(route):
            answer = route.fulfill

            def go_on(**_):
                url = route.request.url
                loaded.append(url)
                answer(content_type='text/html', body=PAGE if url == HOME else f"<script>window.open('{AD}/check'); location = '{AD}/check'</script><p>List</p>"
                       if url == HOME + 'list' else f'<title>{url}</title>')
            route.continue_ = go_on
            handler(route)
        return original(owner, pattern, handle, **kwargs)
    return route


with TemporaryDirectory() as temp, patch.object(Page, 'route', fixture_route(original_route)), \
        patch.object(BrowserContext, 'route', fixture_route(original_context_route)):
    app = create_ui_app({'DATABASE_PATH': Path(temp) / 'guard.db', 'START_SCHEDULER': False, 'TESTING': True})
    server = make_server('127.0.0.1', 0, app, threaded=True)
    Thread(target=server.serve_forever, daemon=True).start()
    origin = f'http://127.0.0.1:{server.server_port}'
    try:
        html = fetch_html_browser(HOME + 'list').html
        assert '<p>List</p>' in html, 'An automatic check must keep the page that tried to leave: ' + html
        with sync_playwright() as pw:
            browser = pw.chromium.launch(headless=True)
            context = browser.new_context(viewport={'width': 390, 'height': 900}, has_touch=True)
            page = context.new_page()
            errors = []
            page.on('pageerror', lambda error: errors.append(str(error)))
            authenticate_page(page, app, origin)
            page.goto(origin + '/safe-browser')
            address, title = page.get_by_role('textbox', name='Website URL'), page.locator('[data-browser-title]')
            stopped, screen = page.locator('[data-browser-stopped]'), page.locator('[data-browser-screen]')

            def home():
                address.fill(HOME)
                address.press('Enter')
                expect(title).to_have_text('Topic', timeout=10000)
                expect(stopped).to_be_hidden()
                page.wait_for_timeout(400)

            def tap(top):
                box = screen.bounding_box()
                scale = box['width'] / 390
                screen.click(position={'x': 40 * scale, 'y': (top + 12) * scale})

            ad_hosts._hosts = frozenset({'listed.example.org'})
            home()
            corners = []
            evaluate = Page.evaluate

            def look(owner, *args, **kwargs):
                corners[:] = evaluate(owner, "[...document.querySelectorAll('#box, #chat')].map(el => el.id)") if owner.url == HOME else corners
                return evaluate(owner, *args, **kwargs)
            with patch.object(Page, 'evaluate', look):
                next(iter(_safe_browser_sessions.values())).execute('state')
            assert corners == ['chat'], corners
            assert not [url for url in loaded if 'listed' in url], loaded
            for top, offers in ((20, ['ads.example.org']), (60, ['ads.example.org', 'ads2.example.net']), (100, ['ads.example.org']),
                                (220, ['ads.example.org']), (340, ['ads.example.org']), (380, ['ads.example.org'])):
                tap(top)
                buttons = stopped.get_by_role('button')
                expect(buttons).to_have_count(len(offers), timeout=8000)
                assert sorted(buttons.all_text_contents()) == offers, (top, buttons.all_text_contents())
                expect(title).to_have_text('Topic')
                expect(address).to_have_value(HOME)
                # A new tab covers the page for a moment, after which it must not be drawn at the size of the window.
                page.wait_for_timeout(500)
                size = screen.evaluate('image => [image.naturalWidth, image.naturalHeight]')
                assert size == [390, 844], (top, size)
            assert not [url for url in loaded if 'ads' in url], loaded
            closed = next(iter(_safe_browser_sessions.values())).execute('state')['popup_attempts']
            assert closed == 2, f'Both windows must be closed, not {closed}.'  # The other taps moved the page itself.
            # A window left half open would hold up whoever attaches to the browser next.
            answers = []
            check = Thread(target=lambda: answers.append(fetch_html_browser(HOME + 'list').html), daemon=True)
            check.start()
            check.join(12)
            assert answers and '<p>List</p>' in answers[0], 'An automatic check must work while Safe Browser is open.'
            page.screenshot(path=str(ROOT / '.test-preview/safe-browser-stopped.png'))
            assert not page.evaluate('document.documentElement.scrollWidth > innerWidth + 1')

            tap(300)
            session = next(iter(_safe_browser_sessions.values()))
            for _ in range(40):
                if session.execute('state')['downloads']:
                    break
                page.wait_for_timeout(100)
            assert [item['name'] for item in session.execute('state')['downloads']] == ['Fixture']
            expect(title).to_have_text('Topic')

            for top, target in ((420, HOME + 'next'), (260, 'https://signin.example.net/'), (140, 'https://good.example.net/plain'),
                                (180, 'https://good.example.net/window')):
                home()
                tap(top)
                expect(title).to_have_text(target, timeout=8000)

            address.fill(HOME + 'list')
            address.press('Enter')
            expect(stopped.get_by_role('button')).to_have_text(['ads.example.org'], timeout=8000)
            expect(address).to_have_value(HOME + 'list')

            # What was stopped opens when the person asks for it, and Back returns.
            home()
            tap(20)
            stopped.get_by_role('button', name=re.compile('ads.example.org')).click()
            expect(title).to_have_text(AD + '/window', timeout=8000)
            expect(stopped).to_be_hidden()
            page.get_by_role('button', name='Back', exact=True).click()
            expect(title).to_have_text('Topic', timeout=8000)
            assert not errors, errors
            context.close()
            browser.close()
    finally:
        for session in list(_safe_browser_sessions.values()):
            session.stop()
        shared_browser.close()
        server.shutdown()
print('PASS: new windows, forced redirects, swapped and hidden links are stopped and offered; links, sign-in forms, magnets, Back and automatic checks work.')
