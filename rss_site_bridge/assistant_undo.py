"""Reverse an approved change by restoring the exact values it replaced.

Only columns the change touched are kept. Undo is refused when any of them has
changed again since, so it can never overwrite a later edit.
"""
from __future__ import annotations

from contextlib import closing
import json
import time

from . import app as core
from .assistant_audit import record

# Status columns move on their own during refreshes; they never block an undo.
BOOKKEEPING = {'updated_at', 'updated', 'revision', 'last_status', 'last_error', 'refresh_anchor_at'}
BULK = {'feed_items', 'notifications'}


def targets(kind, payload, profile_id):
    if kind == 'feed' and profile_id or kind == 'active': return 'profiles', [profile_id]
    if kind == 'topics': return 'feed_items', payload['_topic_ids']
    if kind == 'notifications' and payload['action'].startswith('mark'): return 'notifications', payload['_notification_ids']
    if kind in ('task', 'task_state') and payload.get('task_id'): return 'topic_tasks', [payload['task_id']]
    if kind in ('settings', 'timezone'): return 'app_settings', [1]
    if kind == 'push': return 'push_devices', [payload['_device_id']]
    return None, []


def snapshot(conn, table, identities):
    if not table: return {}
    marks = ','.join('?' for _ in identities)
    return {row['id']: dict(row) for row in conn.execute(f'SELECT * FROM {table} WHERE id IN ({marks})', identities)}


def changes(table, before, after):
    """[{id, before, after}] with changed columns only, so no secret is copied."""
    rows = []
    for identity, old in before.items():
        new = after.get(identity)
        changed = [key for key in old if new and old[key] != new[key]]
        if set(changed) - BOOKKEEPING:
            rows.append(dict(id=identity, before={key: old[key] for key in changed}, after={key: new[key] for key in changed}))
    return dict(table=table, rows=rows) if rows else None


def restore(conn, saved):
    table, restored = saved['table'], []
    for row in saved['rows']:
        current = conn.execute(f'SELECT * FROM {table} WHERE id=?', (row['id'],)).fetchone()
        same = {key: current is not None and current[key] == value for key, value in row['after'].items()}
        if not all(ok for key, ok in same.items() if key not in BOOKKEEPING):
            if table in BULK: continue
            raise ValueError('This was changed again since, so it can no longer be undone here.')
        values = {key: value for key, value in row['before'].items() if same[key] and key not in ('updated_at', 'updated', 'revision')}
        if table == 'topic_tasks':
            from . import tasks
            if values.get('state') == 'active': tasks.validate_resume(conn, current)
            values.update(updated=time.time(), revision=current['revision'] + 1)
        elif table == 'profiles':
            values['updated_at'] = core.utcnow_text()
        conn.execute(f'UPDATE {table} SET ' + ','.join(key + '=?' for key in values) + ' WHERE id=?', [*values.values(), row['id']])
        if table == 'app_settings' and 'timezone_name' in values:
            conn.execute('UPDATE profiles SET schedule_timezone=?,updated_at=?', (values['timezone_name'], core.utcnow_text()))
        restored.append(row['id'])
    if not restored: raise ValueError('These were changed again since, so there is nothing left to undo.')
    return restored


def undo(service, token):
    access = service.access
    with closing(core.connect_db(service.db)) as conn:
        conn.execute('BEGIN IMMEDIATE')
        row = conn.execute('SELECT * FROM assistant_drafts WHERE id=? AND principal=? AND conversation=?', (token, access.principal, access.conversation)).fetchone()
        if not row or not row['result']: raise ValueError('Change not found.')
        access.permit(row['permission'], row['profile_id'])
        if row['undo'] == 'undone': raise ValueError('This was already undone.')
        if not row['undo']: raise ValueError('This change cannot be undone.')
        saved, payload = json.loads(row['undo']), json.loads(row['payload'])
        action = {}
        if row['kind'] == 'appearance':
            if access.appearance != payload['appearance']: raise ValueError('The theme was changed again since, so there is nothing left to undo.')
            action = dict(appearance=payload['before'])
        else:
            identities = restore(conn, saved)
            if row['kind'] == 'topics' and payload['action'] in ('save', 'unsave'):
                action = dict(topic_action='unsave' if payload['action'] == 'save' else 'save', topic_ids=identities)
            elif row['kind'] == 'notifications' and not access.feed_ids:
                action = dict(unread_notifications=conn.execute('SELECT COUNT(*) FROM notifications WHERE read_at IS NULL').fetchone()[0])
        conn.execute("UPDATE assistant_drafts SET undo='undone' WHERE id=?", (token,))
        conn.execute('INSERT INTO assistant_actions(principal,kind,draft_id,created) VALUES(?,?,?,?)', (access.principal, 'undo_' + row['kind'], token, time.time()))
        conn.commit()
    record(service.db, access.principal, 'undo', conversation=access.conversation, draft_id=token)
    return dict(message='Undone. Everything is back to how it was.', draft_id=token, undone=True, browser_action=action)
