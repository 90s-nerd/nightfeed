"""Describe the open Nightfeed page, so "this", "it" and "here" have a referent.

The browser sends only a path, query string and visible item IDs. Everything the
model sees is read back from the database with the user's own permissions.
"""
from __future__ import annotations

from contextlib import closing
import re
from urllib.parse import parse_qs

from . import app as core

PAGES = {'/': 'Timeline', '/feeds': 'Feeds list', '/compose': 'Follow a site', '/compose/check': 'Follow a site', '/settings': 'Settings', '/settings/ai': 'AI and MCP settings',
         '/settings/ai/audit': 'AI audit history', '/settings/security': 'Security settings', '/settings/downloaders': 'Downloader settings',
         '/settings/profile': 'Your profile', '/settings/password': 'Change password', '/settings/api-keys': 'API keys',
         '/settings/connected-applications': 'Connected apps', '/preview': 'New feed editor', '/notifications': 'Notifications', '/tasks': 'Tasks', '/safe-browser': 'Safe Browser'}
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
        context.update(feed_id=int(feed[1]), page='Safe Browser for a stored item' if feed[2] else 'Copy feed editor' if path.endswith('/clone') else 'Feed details')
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


def place(context):
    """Where the user is, as the chat header names it."""
    if context.get('item') and context.get('page', '').startswith('Safe Browser'): return context['item']['title']
    for key, field in (('feed', 'title'), ('task', 'name')):
        if context.get(key): return context[key][field]
    return context.get('page', '')


# Pages without live data of their own: a question and things to ask there.
ASK = {
    'New feed editor': ('Want help setting up this feed?', ['Set it up from a link|Help me create a feed from a listing page', 'What should I put in the selectors?', 'How do filters work?']),
    'Copy feed editor': ('Want help with this copy?', ['What gets copied?|What gets copied when I clone a feed?', 'How do filters work?']),
    'Settings': ('What would you like to change?', ['Change the theme', 'Change the timezone', 'Set up email', 'Change notifications on this device']),
    'AI and MCP settings': ('Want help with the assistant’s setup?', ['Which provider details do I need?|Which details do I need to connect an AI provider?', 'How do I connect another app with MCP?', 'What do you send to my AI provider?']),
    'AI audit history': ('Want help reading this?', ['What is recorded here?|What does the AI audit history record?', 'What do the costs mean?|What do the usage and cost estimates mean?']),
    'Security settings': ('Want help securing Nightfeed?', ['How do I set up single sign-on?', 'How do I change my password?', 'Who can use Nightfeed?|How do sign-in and access work in Nightfeed?']),
    'Change password': ('Want help with your sign-in?', ['How do I change my password?', 'How do I set up single sign-on?']),
    'Your profile': ('Want help with your account?', ['What can I change here?|What can I change on my profile?', 'How do I change my password?']),
    'API keys': ('Want help with API keys?', ['What can an API key do?', 'How do I limit a key to one feed?|How do I limit an API key to one feed?']),
    'Connected apps': ('Want help with connected apps?', ['How do I connect another app with MCP?', 'How do I disconnect an app?|How do I disconnect a connected application?']),
    'Downloader settings': ('Want help with downloads?', ['How do I connect a downloader?', 'How do downloads work in Safe Browser?']),
    'Safe Browser': ('Want help browsing safely?', ['How does Safe Browser protect me?', 'Create a feed from a page|Help me create a feed from a listing page', 'How do downloads work in Safe Browser?']),
}


def starters(service, context):
    """A short question and up to four things to tap, from the page's live state."""
    def ask(*values): return [dict(label=label, prompt=prompt or label) for label, _, prompt in (value.partition('|') for value in values if value)][:4]
    page, feed, item, task = context.get('page', ''), context.get('feed'), context.get('item'), context.get('task')
    if item:
        return dict(title='What should I do with this item?', items=ask('Remove it from saved' if item['saved'] else 'Save it for later|Save this item for later', '' if item['seen'] else 'Mark it read|Mark this item read',
                                                                        f"Watch for more like it|Watch for more items like “{item['title'][:120]}”", 'What’s new in this feed?|Show new items in this feed'))
    if page == 'Notification details':
        notice = context.get('notification') or {}
        failing = feed and feed['last_status'] == 'error'
        return dict(title='What should I do about this?', items=ask('Find out why and fix it|Find out why this feed is failing and fix it' if failing else 'Explain this|Explain this notification', 'Check the feed now|Refresh this feed' if feed and feed['active'] else '',
                                                                  '' if notice.get('read') else 'Mark it read|Mark this notification read', 'Delete it|Delete this notification'))
    if feed and page == 'Feed details':
        unread = service._call('count_topics', dict(feed_id=feed['id'], status='unread'))['total_count']
        problem = 'Find out why it’s failing|Find out why this feed is failing and fix it' if feed['last_status'] == 'error' else ''
        show = f"Show the {'new item' if unread == 1 else str(unread) + ' new items'}|Show new items in this feed" if unread else 'Show its latest items|Show items in this feed'
        change = 'Change its schedule or filters|I want to change this feed’s schedule or filters'
        check = 'Check it now|Refresh this feed' if feed['active'] else 'Resume it|Resume this feed'
        watch = 'Watch for a topic here|Watch for a topic in this feed'
        order = {'configuration': (problem, change, 'Explain this setup|Explain how this feed is set up', check, show),
                 'rss': ('How do I use this link?|How do I add this RSS link to a feed reader?', show, check, watch)}.get(context.get('tab'), (problem, show, check, watch, change))
        return dict(title=f"What should I do with {feed['title']}?", items=ask(*[value for value in order if value]))
    if task:
        state = {'active': 'Pause it|Pause this watch', 'paused': 'Resume it|Resume this watch'}.get(task['state'], 'Start it again|Resume this watch')
        return dict(title=f"What should I do with “{task['name']}”?", items=ask('What has it found?|What has this watch found?', state, 'Change what it looks for|I want to change what this watch looks for', '' if task['state'] == 'archived' else 'Archive it|Archive this watch'))
    if page == 'Tasks':
        return dict(title='What should I watch for?', items=ask('Watch for a topic|Watch for a new topic', 'Show my watches|Show my tasks', 'How do watches work?'))
    if page == 'Notifications':
        unread, read = (service._call('count_notifications', dict(status=status))['total_count'] for status in ('unread', 'read'))
        delete = 'Delete the read ones|Delete all read notifications' if unread and read else 'Delete them all|Delete all notifications' if unread or read else ''
        return dict(title='What should I do with your notifications?', items=ask(*(['Show the unread ones|Show unread notifications', 'Mark them all read|Mark all notifications read'] if unread else ['Show recent ones|Show all notifications']), delete, 'Watch for a topic|Watch for a new topic'))
    if page in ASK:
        title, values = ASK[page]
        return dict(title=title, items=ask(*values))
    state = service._call('get_app_state', {})
    failing = service._call('list_feeds', dict(status='error', limit=1))['total_count'] if state['feed_count'] else 0
    fix = (f'Fix the {failing} failing feeds' if failing > 1 else 'Fix the failing feed') + '|Find out which feeds are failing and fix them' if failing else ''
    if not state['feed_count']:
        return dict(title='Let’s set up your first feed.', items=ask('Create a feed|Help me create a feed from a listing page', 'What is a feed?', 'How does Nightfeed work?'))
    if page == 'Feeds list':
        return dict(title='What should I do with your feeds?', items=ask(fix, 'Check them all now|Refresh all feeds', 'Create a feed|Help me create a feed from a listing page', 'Which ones have new items?|Which feeds have new items?'))
    search = (context.get('filters') or {}).get('search')
    if feed: found = f"Show what’s new in {feed['title']}|Show new items in “{feed['title']}”"
    elif state['unread_topics']: found = f"Show {'the new item' if state['unread_topics'] == 1 else 'what’s new'}|Show new items from all feeds"
    else: found = 'What arrived today?|Show items added today from all feeds'
    return dict(title='What can I do for you?', items=ask(f'Tell me when more “{search}” arrives|Notify me when “{search}” appears' if search else '', found, fix, 'Check all feeds now|Refresh all feeds and show new items', '' if search else 'Watch for a topic|Watch for a new topic', 'Create a feed|Help me create a feed from a listing page'))
