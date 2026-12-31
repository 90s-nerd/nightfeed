"""List details: the check times, the arrow on What changed, and no focus ring after a tap."""
from contextlib import closing
from datetime import datetime, timedelta, timezone
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Thread
import json
import sys

ROOT = Path(__file__).resolve().parents[2]
sys.path[:0] = [str(ROOT), str(Path(__file__).resolve().parent)]

from playwright.sync_api import expect, sync_playwright
from werkzeug.serving import make_server

from rss_site_bridge.app import FeedRequest, connect_db, create_profile
from ui_auth_support import authenticate_page, create_ui_app

ARROW = "el => getComputedStyle(el, '::after').transform"
RING = "() => getComputedStyle(document.activeElement).outlineStyle"

with TemporaryDirectory() as temp:
    db = Path(temp) / 'list.db'
    app = create_ui_app({'DATABASE_PATH': db, 'START_SCHEDULER': False, 'TESTING': True})
    now = datetime.now(timezone.utc)
    changes = json.dumps([{'field': 'Title', 'before': 'Old name', 'after': 'New name'}])
    for name in ('First', 'Second'):
        feed = create_profile(db, FeedRequest(name, 'https://site.example', 'article', 'a', 'a', '', 25, 360, 'http'))
        with closing(connect_db(db)) as conn:
            conn.execute('UPDATE profiles SET last_refreshed_at = ? WHERE id = ?', ((now - timedelta(hours=3, minutes=5)).isoformat(), feed.id))
            conn.execute('INSERT INTO feed_items (profile_id, title, link, discovered_at, seen_at, updated_at, changes_json) VALUES (?, ?, ?, ?, ?, ?, ?)',
                         (feed.id, 'Paper Kites (2026) Tamil TRUE WEB-DL - [1080p]', f'https://site.example/{feed.id}', now.isoformat(), (now - timedelta(minutes=2)).isoformat(), now.isoformat(), changes))
            conn.commit()
    server = make_server('127.0.0.1', 0, app, threaded=True)
    Thread(target=server.serve_forever, daemon=True).start()
    origin = f'http://127.0.0.1:{server.server_port}'
    try:
        with sync_playwright() as pw:
            browser = pw.chromium.launch(headless=True)
            context = browser.new_context(viewport={'width': 466, 'height': 678}, has_touch=True)
            page = context.new_page()
            errors = []
            page.on('pageerror', lambda error: errors.append(str(error)))
            authenticate_page(page, app, origin)
            page.goto(origin)
            expect(page.locator('.list-header p')).to_contain_text('Checked 3 hours ago, next ')

            # An open list of related items must not turn the arrow of a closed "What changed" inside it.
            related = page.locator('.topic-related > summary')
            closed = related.evaluate(ARROW)
            related.tap()
            opened = related.evaluate(ARROW)
            assert opened != closed
            for changed in (page.locator('.topic-related-row .topic-changes > summary'), page.locator('.topic-row .topic-changes > summary')):
                assert changed.evaluate(ARROW) == closed
                changed.tap()
                assert changed.evaluate(ARROW) == opened
                changed.tap()
                assert changed.evaluate(ARROW) == closed

            # Focus still moves into the sheet and back, without a ring after a tap.
            toggle = page.locator('[data-feed-menu-toggle]')
            toggle.tap()
            assert page.evaluate("document.activeElement.closest('#feed-menu') !== null")
            assert page.evaluate(RING) == 'none'
            page.locator('.feed-menu-backdrop').tap(position={'x': 20, 'y': 20})
            expect(toggle).to_be_focused()
            assert page.evaluate(RING) == 'none'
            page.locator('[data-search-open]').tap()
            assert page.evaluate(RING) == 'none'
            page.locator('.search-settings > summary').tap()
            expect(page.locator('.search-settings-close')).to_be_focused()
            assert page.evaluate(RING) == 'none'
            # The keyboard brings the ring back at once, and a tap removes it again.
            page.keyboard.press('Tab')
            assert page.evaluate(RING) == 'solid'
            page.keyboard.press('Escape')
            expect(page.locator('.search-settings > summary')).to_be_focused()
            assert page.evaluate(RING) == 'solid'
            page.locator('.search-settings > summary').tap()
            assert page.evaluate(RING) == 'none'

            # The side Safari keeps free for the camera needs no second gap under the title.
            page.goto(origin)
            gap = "() => document.querySelector('.list-divider').getBoundingClientRect().top - document.querySelector('.list-header p').getBoundingClientRect().bottom"
            assert page.evaluate(gap) > 60
            cdp = context.new_cdp_session(page)
            cdp.send('Emulation.setSafeAreaInsetsOverride', {'insets': {'top': 0, 'right': 84, 'bottom': 34, 'left': 0}})
            assert 8 <= page.evaluate(gap) <= 32, page.evaluate(gap)
            page.screenshot(path='/tmp/nightfeed-list-details.png')
            page.locator('[data-search-open]').tap()
            boxes = [page.locator(selector).bounding_box() for selector in ('.search-settings > summary', '.search-cancel')]
            assert boxes[0]['x'] + boxes[0]['width'] <= boxes[1]['x'] and boxes[1]['x'] + boxes[1]['width'] <= 466 - 84, boxes
            assert not errors, errors
            browser.close()
    finally:
        server.shutdown()
print('PASS: check times on one line, matching arrows, and focus rings for keyboards only.')
