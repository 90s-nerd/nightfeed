"""Describe the open Nightfeed page, so "this", "it" and "here" have a referent.

The browser sends only a path, query string and visible item IDs. Everything the
model sees is read back from the database with the user's own permissions.
"""
from __future__ import annotations

from contextlib import closing
import re
from urllib.parse import parse_qs

from . import app as core

PAGES = {'/': 'Timeline', '/feeds': 'Feeds list', '/compose': 'New feed editor', '/settings': 'Settings', '/settings/ai': 'AI and MCP settings',
         '/settings/ai/audit': 'AI audit history', '/settings/security': 'Security settings', '/settings/downloaders': 'Downloader settings',
         '/notifications': 'Notifications', '/tasks': 'Topic watch tasks', '/safe-browser': 'Safe Browser'}
VISIBLE = 25


def feed_summary(service, identity):
    from .assistant_services import profile_data
    data = profile_data(service.feed(identity))
    return dict(id=data['id'], title=data['feed_title'], source_url=data['config']['source_url'], active=data['active'], last_status=data['last_status'],
                last_error=data['last_error'], last_refreshed_at=data['last_refreshed_at'], next_refresh_at=data['next_refresh_at'], stored_item_count=data['stored_item_count'])


def visible_items(service, identities):
    wanted = [value for value in identities if type(value) is int and 0 < value < 2**63][:VISIBLE] if isinstance(identities, list) else []
    if not wanted: return []
    clause, values = service.scope_clause('i')
    with closing(core.connect_db(service.db)) as conn:
        rows = {row['id']: row for row in conn.execute('SELECT i.id,i.profile_id,i.title FROM feed_items i WHERE ' + clause + ' AND i.id IN (' + ','.join('?' for _ in wanted) + ')', [*values, *wanted])}
    return [dict(id=value, feed_id=rows[value]['profile_id'], title=rows[value]['title'][:160]) for value in wanted if value in rows]


def describe(service, path, search='', items=None):
    if not isinstance(path, str) or len(path) >= 300: return {}
    try: many = parse_qs(search[:2000].lstrip('?'), max_num_fields=60) if isinstance(search, str) else {}
    except ValueError: many = {}
    query = {key: values[0] for key, values in many.items()}
    context = {}
    feed = re.fullmatch(r'/profiles/([1-9]\d{0,17})(?:/items/([1-9]\d{0,17})/safe.*|/.*)?', path)
    notice = re.fullmatch(r'/notifications/([1-9]\d{0,17})', path)

    def attempt(key, read):
        # A deleted or forbidden record is simply not described.
        try: context[key] = read()
        except ValueError: pass

    if feed:
        attempt('feed', lambda: feed_summary(service, int(feed[1])))
        if 'feed' not in context: return {}
        context.update(feed_id=int(feed[1]), page='Safe Browser for a stored item' if feed[2] else 'Feed details')
        if not feed[2]: context['tab'] = query['view'] if query.get('view') in ('configuration', 'rss') else 'items'
        item = feed[2] or query.get('item', '')
        if re.fullmatch(r'[1-9]\d{0,17}', item):
            attempt('item', lambda: {key: value for key, value in service._call('get_topic', dict(item_id=int(item))).items() if key in ('id', 'feed_id', 'title', 'saved', 'seen')})
    elif notice:
        context['page'] = 'Notification details'
        attempt('notification', lambda: {key: str(value)[:600] if key == 'message' else value for key, value in service._call('get_notification', dict(notification_id=int(notice[1]))).items() if key in ('id', 'feed_id', 'title', 'message', 'category', 'read')})
        context['notification_id'] = int(notice[1])
        related = context.get('notification', {}).get('feed_id')
        if related: attempt('feed', lambda: feed_summary(service, related))
    elif path in PAGES:
        context['page'] = PAGES[path]
        if path == '/':
            filters = dict(search=query.get('q', '')[:200], unread_only=query.get('new_only') == '1', saved_only=query.get('saved_only') == '1')
            chosen = [int(value) for value in many.get('feed', []) if re.fullmatch(r'[1-9]\d{0,17}', value)][:20]
            if len(chosen) == 1: attempt('feed', lambda: feed_summary(service, chosen[0]))
            elif chosen: filters['feed_ids'] = chosen
            context['filters'] = {key: value for key, value in filters.items() if value}
        elif path == '/tasks' and query.get('task'):
            from . import tasks
            attempt('task', lambda: {key: value for key, value in tasks.get_task(service.db, service.access, query['task'][:100]).items() if key in ('id', 'name', 'state', 'revision')})
    else:
        return {}
    shown = visible_items(service, items)
    if shown: context['visible_items'] = shown
    return context


def label(context):
    """A short record of where the user was, kept with their message."""
    subject = context.get('feed') or context.get('notification') or {}
    return dict(page=context.get('page', ''), **({'feed_id': subject['id'], 'title': subject['title']} if context.get('feed') else {})) if context.get('page') else None
