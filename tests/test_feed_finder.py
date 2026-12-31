import time
import unittest
from unittest.mock import patch
from bs4 import BeautifulSoup
from rss_site_bridge import feed_finder
from rss_site_bridge.app import FeedRequest, FetchedDocument, extract_feed_entries
from rss_site_bridge.feed_finder import find_lists

NAV = '<nav><ul>' + ''.join(f'<li><a href="/section/{i}">Section number {i} of the whole site</a></li>' for i in range(12)) + '</ul></nav>'
FOOT = '<footer>' + ''.join(f'<a href="/about/{i}">A long footer link about us number {i}</a>' for i in range(9)) + '</footer>'


def find(body, title='Site news | Example'):
    document = FetchedDocument(f'<html><head><title>{title}</title></head><body>{NAV}{body}{FOOT}</body></html>', 'https://site.example/list')
    return find_lists(document, FeedRequest('', 'https://site.example/list', '', '', '', '', 25, 0, 'http'), extract_feed_entries)


class FeedFinderTests(unittest.TestCase):
    def titles(self, body):
        found = find(body)
        self.assertTrue(found, 'nothing found')
        return [entry.title for entry in found[0].entries], found[0].config

    def test_article_cards_with_a_picture_and_a_read_more_link(self):
        body = '<main>' + ''.join(f'<article class="card post-{i}"><a href="/news/{i}"><img alt=""></a><h2><a href="/news/{i}">Story {i} about the harbour</a></h2><p>Words.</p><a href="/news/{i}">Read more</a> <a href="/tag/sea">sea</a></article>' for i in range(8)) + '</main>'
        titles, config = self.titles(body)
        self.assertEqual([f'Story {i} about the harbour' for i in range(8)], titles)
        self.assertEqual('Site news', config.feed_title)
        self.assertNotIn('post-', config.item_selector)

    def test_plain_list_without_classes(self):
        titles, _ = self.titles('<div id="content"><ul>' + ''.join(f'<li><a href="/p/{i}.html">Release number {i}</a> <small>today</small></li>' for i in range(6)) + '</ul></div>')
        self.assertEqual([f'Release number {i}' for i in range(6)], titles)

    def test_table_rows(self):
        titles, _ = self.titles('<table>' + ''.join(f'<tr class="topic"><td><a class="title" href="/viewtopic?t={i}">Forum topic {i} title</a></td><td><a href="/user/{i}">someone</a></td></tr>' for i in range(7)) + '</table>')
        self.assertEqual([f'Forum topic {i} title' for i in range(7)], titles)

    def test_names_outside_the_link_are_kept(self):
        titles, _ = self.titles('<div class="posts">' + ''.join(f'<p><strong>Film {i} (2026)</strong> <a href="/forums/topic/{i}-film/">[1080p - 3GB]</a></p>' for i in range(6)) + '</div>')
        self.assertEqual([f'Film {i} (2026) [1080p - 3GB]' for i in range(6)], titles)

    def test_links_mixed_into_one_block_use_their_address(self):
        titles, config = self.titles('<div class="mixed"><p>' + '<br>'.join(f'<a href="/forums/topic/{i}-film/">Film {i} with a long name</a>' for i in range(6)) + '</p></div>')
        self.assertEqual(6, len(titles))
        self.assertEqual('Film 0 with a long name', titles[0])

    def test_blocks_whose_links_all_look_alike(self):
        body = '<main><div class="tabs">' + ''.join(f'<a class="tab" href="/blog/{name}">{name}</a>' for name in ('Everything', 'Releases', 'Events', 'Guides', 'Security')) + '</div><div class="[1fr] grid-3">' + ''.join(f'<article class="x9_a"><a href="/blog/post-{i}">Release {i} of the program</a><a href="/blog/Releases">Releases</a></article>' for i in range(6)) + '</div></main>'
        self.assertEqual([f'Release {i} of the program' for i in range(6)], self.titles(body)[0])

    def test_short_heading_links_beat_longer_labels(self):
        body = ''.join(f'<div class="pkg"><h3><a href="/packages/p{i}">pack{i}</a> <b>copy</b></h3><a class="n" href="/packages/p{i}/score">{i}0 likes and 160 points</a><a class="t" href="/list?q=topic{i}">#topic</a></div>' for i in range(6))
        self.assertEqual([f'pack{i}' for i in range(6)], self.titles('<div class="all">' + body + '</div>')[0])

    def test_other_lists_are_offered_too(self):
        body = '<main>' + ''.join(f'<h3 class="lead"><a href="/news/{i}">A long main story title {i}</a></h3>' for i in range(8)) + '</main><div id="popular">' + ''.join(f'<p class="pop"><a href="/hot/{i}">Popular {i}</a></p>' for i in range(5)) + '</div>'
        found = find(body)
        self.assertEqual(['A long main story title 0', 'Popular 0'], [item.entries[0].title for item in found[:2]])

    def test_a_long_list_is_found(self):
        for rows in (99, 101, 320, 1000):
            with self.subTest(rows=rows):
                found = find('<div class="all">' + ''.join(f'<div class="row"><h3><a href="/item/{i}">Item number {i}</a></h3></div>' for i in range(rows)) + '</div>')
                self.assertEqual(['Item number 0', 'Item number 1'], [entry.title for entry in found[0].entries[:2]])
                self.assertEqual(25, len(found[0].entries))

    def big_page(self, rows=3000):
        return FetchedDocument('<main>' + ''.join(f'<div class="row"><h3><a href="/item/{i}">Item number {i} of many</a></h3><a class="tag" href="/tag/{i}">tag {i}</a><a class="by" href="/user/{i}">person {i}</a><a class="c" href="/item/{i}/comments">{i} comments</a></div>' for i in range(rows)) + '</main>', 'https://site.example/list')

    def test_a_large_page_is_parsed_once_and_sampled(self):
        seen, calls = [], []

        def extract(config, *, document, soup):
            seen.append(id(soup))
            calls.append(len(soup.select(config.item_selector)))
            return extract_feed_entries(config, document=document, soup=soup)
        parsed = []

        class Parser(BeautifulSoup):
            def __init__(self, markup='', *args, **kwargs):
                parsed.append(len(markup))
                super().__init__(markup, *args, **kwargs)
        with patch('bs4.BeautifulSoup', Parser):
            found = find_lists(self.big_page(), FeedRequest('', 'https://site.example/list', '', '', '', '', 25, 0, 'http'), extract)
        self.assertEqual('Item number 0 of many', found[0].entries[0].title)
        self.assertEqual((1, 1), (len(parsed), len(set(seen))))
        self.assertLessEqual(parsed[0], feed_finder.MAX_MARKUP)
        self.assertLessEqual(len(calls), 20)

    def test_the_time_limit_returns_the_best_so_far(self):
        clock = iter([0] * 203 + [feed_finder.TIME_LIMIT + 1] * 1000)
        with patch.object(feed_finder.time, 'monotonic', side_effect=lambda: next(clock)):
            found = find_lists(self.big_page(50), FeedRequest('', 'https://site.example/list', '', '', '', '', 25, 0, 'http'), extract_feed_entries)
        self.assertEqual(['Item number 0 of many'], [item.entries[0].title for item in found])

    def test_scripts_styles_and_drawings_are_dropped(self):
        strip = feed_finder.without_scripts
        self.assertEqual('a b c', strip('a<script>x < 1; "<svg>"</script> b<SVG viewBox="0"><style>q</style><path/></svg > c'))
        self.assertEqual('<svgx>a</svgx><b>', strip('<svgx>a</svgx><b>'))
        self.assertEqual('a<svg>b<svg>c', strip('a<svg>b<svg>c'))
        self.assertEqual('a', strip('a<script>b</script '))

    def test_broken_markup_is_handled_in_one_pass(self):
        for piece in ('<svg>', '<script>', '<style>', '<svg ', '</svg', '<svg></script>', '<script></svg ', '</script '):
            with self.subTest(piece=piece):
                page = piece * (2_000_000 // len(piece))
                started = time.process_time()
                feed_finder.without_scripts(page)
                self.assertLess(time.process_time() - started, 3)

    def test_a_page_of_unclosed_tags_finishes_quickly(self):
        for piece in ('<svg>', '<script>', '<a href="/x/1">', '<div class="a"><a href="/x/1">t'):
            with self.subTest(piece=piece):
                document = FetchedDocument(piece * (200_000 // len(piece)), 'https://site.example/list')
                started = time.process_time()
                self.assertEqual([], find_lists(document, FeedRequest('', 'https://site.example/list', '', '', '', '', 25, 0, 'http'), extract_feed_entries))
                self.assertLess(time.process_time() - started, 5)

    def test_a_long_menu_does_not_hide_the_items(self):
        menu = '<div class="menu">' + ''.join(f'<a class="choice" href="/list/lang-{i}">Language {i}</a>' for i in range(700)) + '</div>'
        titles, _ = self.titles(menu + '<div class="all">' + ''.join(f'<article class="row"><h2><a href="/repo/{i}">owner / project {i}</a></h2></article>' for i in range(12)) + '</div>')
        self.assertEqual([f'owner / project {i}' for i in range(12)], titles)

    def test_nothing_to_follow(self):
        self.assertEqual([], find('<main><p>Hello</p><a href="https://other.example/a">Elsewhere</a></main>'))

    def test_page_names_never_reach_a_selector_unchecked(self):
        found = find('<main>' + ''.join(f"<div class=\"x'],* a{{\"><a href=\"/it'em]/{i}\">A strange but valid title {i}</a></div>" for i in range(5)) + '</main>')
        for item in found:
            self.assertNotRegex(item.config.item_selector + item.config.link_selector, r"[{},\"]")


if __name__ == '__main__':
    unittest.main()
