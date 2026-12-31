"""Plain-language wording for action cards and their results.

Computed when a card is shown, never stored, so older conversations get the same
wording. Values come from Nightfeed's own drafts, not from the model.
"""
from __future__ import annotations

from contextlib import closing
import json
import re
from urllib.parse import urlsplit

from . import app as core

TECHNICAL = {'item_selector': 'Item selector', 'title_selector': 'Title selector', 'link_selector': 'Link selector',
             'summary_selector': 'Summary selector', 'fetch_mode': 'Loads the page with', 'max_items': 'Most items per check'}
SETTINGS = {'timezone_name': 'Timezone', 'public_base_url': 'Public address', 'smtp_enabled': 'Email', 'smtp_host': 'Mail server', 'smtp_port': 'Mail port',
            'smtp_username': 'Mail user', 'smtp_use_tls': 'Mail encryption', 'smtp_to_email': 'Send to', 'smtp_from_email': 'Send from'}
PUSH = {'new': 'New items', 'updated': 'Updated items', 'failures': 'Failed checks', 'quiet': 'Quiet hours', 'quiet_start': 'Quiet from', 'quiet_end': 'Quiet until',
        'timezone': 'Timezone', 'interval': 'Group alerts every', 'daily_limit': 'Most alerts a day', 'feeds': 'Feeds'}


def plural(count, noun):
    return f'{count} {noun}' if count == 1 else f'{count} {noun}s'


def schedule(config):
    if config.get('cron_expression'): return f"on schedule {config['cron_expression']}"
    minutes = config.get('refresh_interval_minutes') or 0
    if not minutes: return 'only when you ask'
    for size, noun in ((1440, 'day'), (60, 'hour'), (1, 'minute')):
        if minutes % size == 0:
            return f'every {noun}' if minutes == size else f'every {minutes // size} {noun}s'


def titles(rules):
    return 'titles with ' + ' or '.join(f'“{rule}”' for rule in rules.splitlines() if rule.strip())


def switch(value):
    return ('on' if value else 'off') if isinstance(value, bool) else str(value) if value not in ('', None) else 'none'


def row(label, after, before=None):
    return dict(label=label, after=after, **({'before': before} if before is not None else {}))


def feed_rows(config, before):
    rows, technical = [], []

    def add(label, read, keys):
        if before and all(before.get(key) == config.get(key) for key in keys): return
        rows.append(row(label, read(config), read(before) if before else None))
    if before: add('Name', lambda c: c['feed_title'], ['feed_title'])
    add('Page', lambda c: c['source_url'] if before else urlsplit(c['source_url']).netloc, ['source_url'])
    add('Checks', schedule, ['refresh_interval_minutes', 'cron_expression'])
    if before or config.get('filter_rules'): add('Keeps', lambda c: titles(c['filter_rules']) if c.get('filter_rules') else 'everything', ['filter_rules'])
    if before or config.get('exclude_filter_rules'): add('Skips', lambda c: titles(c['exclude_filter_rules']) if c.get('exclude_filter_rules') else 'nothing', ['exclude_filter_rules'])
    if before or config.get('notify_on_success'): add('Email after a check', lambda c: switch(bool(c.get('notify_on_success'))), ['notify_on_success'])
    if before: add('Email when it fails', lambda c: switch(bool(c.get('notify_on_failure'))) if before.get('notify_on_failure') != config.get('notify_on_failure') else plural(len(c.get('notify_failure_categories') or ()), 'kind') + ' of failure', ['notify_on_failure', 'notify_failure_categories'])
    for key, label in TECHNICAL.items():
        if not before or before.get(key) != config.get(key):
            technical.append(row(label, switch(config.get(key)), switch(before.get(key)) if before else None))
    if before and any(entry['label'].endswith('selector') for entry in technical):
        rows.append(row('Reads the page', 'a new way'))
    return rows, technical


def watch_rows(db, config):
    names = [profile.feed_title for profile in core.list_profiles(db) if profile.id in config.get('feed_ids', [])]
    rows = [row('Looks for', ' or '.join(f'“{term}”' for term in config['terms']))]
    if config.get('required_terms'): rows.append(row('Must include', ', '.join(config['required_terms'])))
    if config.get('exclude_terms'): rows.append(row('Skips', ', '.join(config['exclude_terms'])))
    rows += [row('In', ', '.join(names) if names else 'all feeds'), row('Tells you', 'once, then stops' if config['mode'] == 'once' else 'every time'),
             row('Through', ' and '.join({'nightfeed': 'Nightfeed', 'push': 'push', 'email': 'email'}[name] for name in config['channels']))]
    rows.append(dict(label='Until', time=float(config['expires_at'])) if config.get('expires_at') else row('Until', 'you stop it'))
    return rows


def proposal(db, data):
    """What a pending card says and what its buttons are called."""
    kind, payload = data['kind'], data['payload']
    view = dict(title='', note='', rows=[], technical=[], approve='Save changes', deny='Not now', danger=False)
    name = payload.get('feed_title') or 'this feed'
    if kind == 'feed':
        config, before, preview = payload['config'], payload.get('before'), payload.get('preview') or {}
        rows, technical = feed_rows(config, before)
        found, shown = preview.get('matched_count', 0), preview.get('items', [])
        view.update(title=f"Change {before['feed_title']}" if before else f"Create {config['feed_title']}", rows=rows, technical=technical,
                    approve='Save changes' if before else 'Create feed',
                    preview=dict(label=f'See {plural(len(shown), "item")} it finds' if found <= len(shown) else f'See {len(shown)} of the {found} items it finds', items=[dict(title=item['title'], link=item['link']) for item in shown]))
    elif kind == 'feed_maintenance':
        content = payload.get('content') or {}
        items, notices = content.get('items', 0), content.get('notifications', 0)
        if payload['action'] == 'clone':
            view.update(title=f'Copy {name}', note='Copies the setup only, not its items. The copy starts checking right away.', rows=[row('New name', payload['config']['feed_title'])], approve='Make a copy')
        elif payload['action'] == 'delete':
            parts = ([plural(items, 'stored item')] if items else []) + ([plural(notices, 'notification')] if notices else [])
            view.update(title=f'Delete {name}?', note=(f"Its {' and '.join(parts)} go too. " if parts else '') + 'Watches that only use this feed will pause.', warning='This can’t be undone.', approve='Delete feed', deny='Keep it', danger=True)
            feed = core.get_profile_by_id(db, data['profile_id']) if data.get('profile_id') else None
            if feed and feed.active: view['alternative'] = dict(label='Pause it instead', prompt=f'Pause “{name}” instead')
        else:
            view.update(title=f'Clear the history of {name}?', note=f"Removes {plural(items, 'stored item')} and keeps the feed. Later checks can find the same items again.", warning='This can’t be undone.', approve='Clear history', deny='Keep it', danger=True)
    elif kind == 'active':
        view.update(title=f"{'Resume' if payload['active'] else 'Pause'} {name}?", approve='Resume feed' if payload['active'] else 'Pause feed',
                    note='It starts checking on its schedule again.' if payload['active'] else 'It stops checking for new items. Everything it found stays.')
    elif kind == 'refresh':
        view.update(title=f'Check {name} now?', approve='Check now')
    elif kind in ('topics', 'notifications'):
        noun = 'item' if kind == 'topics' else 'notification'
        action, count = payload['action'], payload['count']
        what = plural(count, noun)
        view['items'] = [item['title'] for item in payload.get('items', [])] if count <= 3 else []
        if action.startswith('delete'):
            view.update(title=f'Delete {what}?', warning='This can’t be undone.', approve='Delete', deny='Keep them' if count > 1 else 'Keep it', danger=True)
            if action == 'delete_all' and count > 1:
                unread, source = payload['unread'], f" from {payload['feed_title']}" if payload['feed_title'] else ''
                view.update(title=f'Delete all {what}{source}?', note='None of them have been read yet.' if unread == count else f'{unread} of them {"is" if unread == 1 else "are"} unread.' if unread else '', approve=f'Delete all {count}')
        elif action.startswith('mark'): view.update(title=f'Mark {what} read?', note='Anything that arrives later stays unread.', approve='Mark read')
        else: view.update(title=f"{'Save' if action == 'save' else 'Remove'} {what}{'' if action == 'save' else ' from saved'}?", approve='Save' if action == 'save' else 'Remove')
    elif kind == 'task':
        view.update(title=payload['config']['name'], rows=watch_rows(db, payload['config']), approve='Save changes' if payload.get('task_id') else 'Start watching')
        if payload.get('preview'):
            existing = payload['preview']
            view['note'] = 'You’ll hear about new arrivals only.'
            if existing['items']: view['preview'] = dict(label=f"See {plural(existing['total_count'], 'match')[:-1] + 'es' if existing['total_count'] != 1 else '1 match'} you already have", items=[dict(title=item['title']) for item in existing['items']])
    elif kind == 'task_state':
        word = {'pause': 'Pause', 'resume': 'Resume', 'archive': 'Archive'}[payload['action']]
        view.update(title=f"{word} “{payload['name']}”?", approve=f'{word} watch')
    elif kind == 'timezone':
        view.update(title='Change the timezone', note='Moves the schedules of all your feeds.', rows=[row('Timezone', payload['timezone_name'], payload['before'])])
    elif kind == 'settings':
        before, after = payload['before'], payload['settings']
        view.update(title='Change settings', rows=[row(SETTINGS.get(key, key.replace('_', ' ')), switch(value), switch(before.get(key))) for key, value in after.items() if before.get(key) != value])
        if before.get('timezone_name') != after.get('timezone_name'): view['note'] = 'Moves the schedules of all your feeds.'
    elif kind == 'appearance':
        view.update(title='Change the theme', note='Only on this device.', rows=[row('Theme', payload['appearance'], payload['before'])])
    elif kind == 'push':
        before, after = payload['before'], payload['preferences']
        read = lambda key, value: ('all feeds' if not value else plural(len(value), 'feed')) if key == 'feeds' else plural(value, 'minute') if key == 'interval' else switch(value)
        view.update(title='Change notifications', note='Only on this device.', rows=[row(PUSH.get(key, key.replace('_', ' ')), read(key, value), read(key, before.get(key))) for key, value in after.items() if before.get(key) != value])
    else:
        view.update(title='Review this change', note=str(payload.get('impact', '')))
    return view


def outcome(db, draft, data):
    """Headline, detail and next steps for a decided card."""
    kind, payload = draft['kind'], json.loads(draft['payload'])
    if data.get('denied'): return dict(headline='Left as it was. Tell me what you’d like instead.', detail='', next=[], tone='quiet')
    if draft['undo'] == 'undone': return dict(headline='Undone. Everything is back to how it was.', detail='', next=[], tone='quiet')
    view = dict(headline=data['message'], detail='', next=[], tone='success', undoable=bool(draft['undo']))
    name = payload.get('feed_title') or 'Feed'
    identity = data.get('feed_id') or draft['profile_id']
    feed = core.get_profile_by_id(db, identity) if identity else None
    check = dict(label='Check now', prompt=f'Refresh “{feed.feed_title}”') if feed and feed.active else None
    if data.get('success') is False:
        view.update(headline='The check failed', detail='What it already found is safe.', tone='problem', next=[dict(label='Find out why', prompt=f'Find out why “{name}” failed and fix it')])
    elif kind == 'feed':
        config, before = payload['config'], payload.get('before')
        changed, _ = feed_rows(config, before)
        view['headline'] = f"{config['feed_title']} is {'updated' if before else 'ready'}"
        view['detail'] = ' '.join(f"{entry['label']} {entry['after']}." for entry in changed if entry['label'] in ('Checks', 'Keeps', 'Skips'))
        view['next'] = ([check] if check else []) + [dict(label='Watch for a topic', prompt=f"Watch for a topic in “{config['feed_title']}”")]
        view['link'] = 'Open feed'
    elif kind == 'active':
        view.update(headline=f"{name} is {'running again' if payload['active'] else 'paused'}", link='Open feed', next=[check] if payload['active'] and check else [])
    elif kind == 'refresh':
        new = (data.get('changes') or {}).get('new_items', 0)
        view.update(headline=f"Checked {name}", detail=f"{plural(new, 'new item')} found." if new else 'Nothing new this time.', link='Open feed')
    elif kind == 'feed_maintenance':
        view.update(headline={'delete': f'{name} is deleted', 'purge': f'History of {name} is cleared', 'clone': f'{name} is copied'}[payload['action']], link='' if payload['action'] == 'delete' else 'Open feed', next=[check] if payload['action'] != 'delete' and check else [])
    elif kind in ('topics', 'notifications'):
        what, action = plural(data.get('changed_count', payload['count']), 'item' if kind == 'topics' else 'notification'), payload['action']
        view['headline'] = f'{what[0].upper() + what[1:]} ' + ('deleted' if action.startswith('delete') else 'marked read' if action.startswith('mark') else 'saved' if action == 'save' else 'removed from saved')
        if payload['count'] == 1 and payload.get('items'): view['detail'] = payload['items'][0]['title']
        if action == 'save': view['next'] = [dict(label='Show saved items', prompt='Show saved items')]
    elif kind == 'task':
        view.update(headline='Watch updated' if payload.get('task_id') else 'I’m watching for it', detail='' if payload.get('task_id') else 'You’ll hear from me when a match arrives.', link='Open watch')
    elif kind == 'task_state':
        view.update(headline=f"“{payload['name']}” is " + {'pause': 'paused', 'resume': 'running again', 'archive': 'archived'}[payload['action']], link='Open watch')
    elif kind in ('timezone', 'settings'):
        view.update(headline='Timezone updated' if kind == 'timezone' else 'Settings saved', link='Open settings')
    elif kind == 'appearance':
        view['headline'] = f"Theme set to {payload['appearance']}"
    elif kind == 'push':
        view.update(headline='Notifications updated', link='Open settings')
    return view


def present(db, access, card):
    """Return the card with its wording; other cards pass through unchanged."""
    if card['kind'] not in ('draft', 'result') or not card['data'].get('draft_id'): return card
    data = card['data']
    with closing(core.connect_db(db)) as conn:
        draft = conn.execute('SELECT * FROM assistant_drafts WHERE id=? AND principal=?', (data['draft_id'], access.principal)).fetchone()
    if card['kind'] == 'draft':
        return dict(card, data=dict(data, view=proposal(db, dict(data, profile_id=draft['profile_id'] if draft else None))))
    return dict(card, data=dict(data, view=outcome(db, draft, data))) if draft else card


def linked_items(db, access, text):
    """Live state of stored items a reply links to, so they can be acted on in place."""
    wanted = list(dict.fromkeys(int(value) for value in re.findall(r'\]\(/profiles/[1-9]\d{0,17}\?item=([1-9]\d{0,17})\)', text or '')))[:50]
    if not wanted: return []
    with closing(core.connect_db(db)) as conn:
        rows = conn.execute('SELECT i.id,i.profile_id,i.discovered_at,i.updated_at,i.saved_at,i.seen_at,p.feed_title FROM feed_items i JOIN profiles p ON p.id=i.profile_id WHERE i.id IN (' + ','.join('?' for _ in wanted) + ')', wanted).fetchall()
    return [dict(id=entry['id'], feed_title=entry['feed_title'], discovered_at=entry['discovered_at'], revision=entry['updated_at'] or '', saved=bool(entry['saved_at']), seen=bool(entry['seen_at']))
            for entry in rows if not access.feed_ids or entry['profile_id'] in access.feed_ids]
