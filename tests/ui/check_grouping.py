"""One row per title: related items, seen state and saving, on a wide screen and a phone."""
from contextlib import closing
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Thread
import sys
ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))
from playwright.sync_api import sync_playwright, expect
from werkzeug.serving import make_server
from rss_site_bridge.app import create_profile, FeedRequest, connect_db
from ui_auth_support import create_ui_app, authenticate_page

TAIL = ' UHD + ESub - [ 4K, 1080p & 720p - AVC / HEVC - (DD+5.1 - 192Kbps) - 10GB + Rips]'
SEEN = '2026-12-30T13:00:00+00:00'
FEEDS = ('Recently Added', 'Top releases this week', '[Mal] Recently Added', '[Mal] Top releases this week')
ITEMS = [  # Oldest first: feed, title, discovery time, seen
    (3, 'Udumbanchola Vision (2026) Malayalam' + TAIL, '2026-12-24T00:00:31', True),
    (2, 'Udumbanchola Vision (2026) Malayalam' + TAIL, '2026-12-24T06:00:08', True),
    (0, 'Alag (2006) HD - [1080p & 720p - AVC - [Tamil + Hindi] - 1.9GB + Rips]', '2026-12-26T06:00:08', True),
    (1, 'Hello Kadhal (2026) Tamil' + TAIL, '2026-12-26T09:00:08', True),
    (1, 'Udumbanchola Vision (2026) Tamil' + TAIL + ' -', '2026-12-30T12:00:22', True),
    (0, '[ 4K, 1080p & 720p - AVC / HEVC - (DD+5.1 - 192Kbps) - 10GB + Rips]', '2026-12-31T06:49:21', False),
    (0, 'Emily in Paris (2026) S06 EP (01-10) HD + ESub - [1080p & 720p - AVC - [Tamil + Hindi + Eng] - 5.3GB + Rips]', '2026-12-31T06:49:22', False),
    (0, 'Udumbanchola Vision (2026) Telugu' + TAIL, '2026-12-31T07:47:55', False),
]

with TemporaryDirectory() as temp:
    db = Path(temp) / 'grouping.db'
    app = create_ui_app({'DATABASE_PATH': db, 'START_SCHEDULER': False, 'TESTING': True})
    feeds = [create_profile(db, FeedRequest(name, 'https://example.com', 'p', 'a', 'a', '', 25, 0, 'http')).id for name in FEEDS]
    with closing(connect_db(db)) as conn:
        for index, (feed, title, found, seen) in enumerate(ITEMS):
            link = 'https://example.com/topic/6-udumbanchola-vision-2026-telugu-uhd/' if title.startswith('[') else f'https://example.com/{index}'
            conn.execute('INSERT INTO feed_items(profile_id,title,link,discovered_at,seen_at) VALUES(?,?,?,?,?)',
                         (feeds[feed], title, link, found + '+00:00', SEEN if seen else None))
        conn.commit()

    def unseen():
        with closing(connect_db(db)) as conn:
            return {row[0] for row in conn.execute('SELECT id FROM feed_items WHERE seen_at IS NULL')}

    server = make_server('127.0.0.1', 0, app, threaded=True)
    Thread(target=server.serve_forever, daemon=True).start()
    origin = f'http://127.0.0.1:{server.server_port}'
    output = ROOT / '.test-preview/refreshed-ui'
    errors = []
    try:
        with sync_playwright() as pw:
            browser = pw.chromium.launch(headless=True)
            for name, width, height in (('mac', 1280, 860), ('phone', 466, 678)):
                context = browser.new_context(viewport={'width': width, 'height': height}, device_scale_factor=2, color_scheme='dark')
                page = context.new_page(); authenticate_page(page, app, origin)
                page.on('pageerror', lambda error: errors.append(str(error)))
                page.goto(origin)
                expect(page.locator('.topic-row')).to_have_count(4)
                group = page.locator('.topic-group').first
                expect(group.locator('.topic-row .topic-title')).to_have_text('Udumbanchola Vision (2026)')
                expect(group.locator('.topic-row .topic-new')).to_have_text('NEW')
                expect(group.locator('.topic-related-row').first).to_be_hidden()
                page.screenshot(path=str(output / f'grouping-{name}-closed.png'))
                if name == 'mac':
                    # Seeing the title marks its folded new item seen, too.
                    page.bring_to_front(); page.wait_for_timeout(3500)
                    assert not unseen(), unseen()
                group.locator('summary', has_text='4 related').click()
                expect(group.locator('.topic-related-row')).to_have_count(4)
                expect(group.locator('.topic-related-row .topic-new')).to_have_count(1)
                page.mouse.move(0, 0)
                page.screenshot(path=str(output / f'grouping-{name}-open.png'))
                # Saving a related item leaves the main row alone.
                related = group.locator('.topic-related-row [data-topic-save]').nth(1)
                related.click()
                expect(related).to_have_attribute('aria-pressed', 'true')
                expect(group.locator('.topic-row [data-topic-save]')).to_have_attribute('aria-pressed', 'false')
                expect(page.locator('[data-nav-saved]')).to_have_text('1')
                related.click()
                expect(related).to_have_attribute('aria-pressed', 'false')
                assert not page.evaluate('document.documentElement.scrollWidth > innerWidth + 1')
                group.locator('.topic-related-row .topic-link').first.focus()
                assert '/items/' in page.evaluate('document.activeElement.href') or '/safe' in page.evaluate('document.activeElement.href')
                context.close()
                with closing(connect_db(db)) as conn:
                    conn.execute('UPDATE feed_items SET seen_at = NULL WHERE id >= 6'); conn.commit()
            assert not errors, errors
            browser.close()
    finally:
        server.shutdown()
print('PASS: grouped rows, related items, NEW tags, shared seen state, separate bookmarks and no overflow.')
