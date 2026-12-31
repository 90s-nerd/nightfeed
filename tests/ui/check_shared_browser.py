"""Check that site checks and Safe Browser share one lasting browser without mixing up their sessions."""
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch
import json
import logging
import sys
import time

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))
from playwright.sync_api import Page
from rss_site_bridge import shared_browser as module
from rss_site_bridge.app import create_safe_browser_session, fetch_html_browser
from rss_site_bridge.shared_browser import shared_browser

logging.disable(logging.CRITICAL)
SITE = 'https://site.example.test'
original_route = Page.route


def button(top, label, action):
    return f'<button style="position:absolute;left:10px;top:{top}px;width:200px;height:30px" onclick="{action}">{label}</button>'


def fixture_route(page, pattern, handler, **kwargs):
    def handle(route):
        path = route.request.url.removeprefix(SITE)
        if path == '/refused':
            route.fulfill(status=403, content_type='text/html', body='<title>Are you human?</title>' + button(20, 'Yes', "document.cookie='passed=1; path=/; max-age=9999'; document.title='Thanks'"))
        elif path == '/list':
            route.fulfill(content_type='text/html', body='<p id="c"></p><script>document.querySelector("#c").textContent = "cookie: " + document.cookie</script>')
        elif path == '/tools':
            route.fulfill(content_type='text/html', body='<title>0</title><input type="file" style="position:absolute;left:10px;top:20px;width:200px;height:30px">'
                          + button(60, 'Print', 'window.print()') + button(100, 'Mail', "location.href='mailto:a@b.example'") + button(140, 'Count', 'document.title = 1 + Number(document.title)')
                          + button(180, 'PDF', "location.href='/a.pdf'"))
        elif path.endswith('.pdf'):
            route.fulfill(content_type='application/pdf', body=b'%PDF-1.4 fixture')
        elif route.request.url.startswith(SITE):
            route.fulfill(status=404, body='')
        else:
            handler(route)
    return original_route(page, pattern, handle, **kwargs)


def until(check, seconds=10):
    deadline = time.monotonic() + seconds
    while not check():
        assert time.monotonic() < deadline, 'Timed out.'
        time.sleep(.1)


with TemporaryDirectory(ignore_cleanup_errors=True) as temp, patch.object(Page, 'route', fixture_route), patch.object(module, 'IDLE_SECONDS', 1):
    profile = shared_browser.profile = Path(temp) / 'app.browser'
    try:
        assert 'cookie: ' in fetch_html_browser(SITE + '/list').html
        assert shared_browser.windowed or sys.platform != 'linux', 'The browser must run with a window on Linux.'
        assert profile.stat().st_mode & 0o077 == 0, 'Cookies must be private to the app.'

        # A refusal is shown, and the answer given there counts for the next check.
        first = create_safe_browser_session(SITE + '/refused')
        second = create_safe_browser_session(SITE + '/tools')
        assert first.execute('state')['title'] == 'Are you human?'
        first.execute('click', x=30, y=30)
        until(lambda: 'passed=1' in fetch_html_browser(SITE + '/list').html)

        # Nothing opens a window of the browser's own that would block the page.
        for y in (30, 70, 110, 150):
            second.execute('click', x=30, y=y)
        until(lambda: second.execute('state')['title'] == '1')
        second.execute('click', x=30, y=190)
        until(lambda: [item['status'] for item in second.execute('state')['downloads']] == ['ready'])
        saved = second.execute('download', download_id=second.execute('state')['downloads'][0]['id'])
        assert Path(saved['path']).read_bytes().startswith(b'%PDF'), (saved, Path(saved['path']).read_bytes()[:80])
        second.execute('click', x=30, y=190)
        until(lambda: [item['status'] for item in second.execute('state')['downloads']] == ['ready'] * 2)
        assert first.execute('state')['downloads'] == [], 'A download showed up in the other session.'
        first.stop()
        assert second.execute('state')['title'], 'Closing one session ended another.'
        second.stop()

        # It closes when idle, and starts again with its cookies after a crash left its locks behind.
        thread = shared_browser._thread
        until(lambda: not thread.is_alive())
        (profile / 'SingletonLock').symlink_to('another-container-1')
        assert 'passed=1' in fetch_html_browser(SITE + '/list').html
        assert json.loads((profile / 'Default/Preferences').read_text())['plugins']['always_open_pdf_externally']
    finally:
        shared_browser.close()
print('PASS: one windowed browser, private lasting profile, answered checks carry over, no blocking windows, separate downloads, idle close and restart.')
