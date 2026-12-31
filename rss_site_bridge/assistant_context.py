"""What the chat model remembers and when a reply needs buttons; no authorization."""
from __future__ import annotations

import json
import re

from . import app as core

YES_NO = ['Yes, go ahead', 'No, leave it']
ACKNOWLEDGEMENTS = {'yes', 'yes please', 'yes go ahead', 'yes try it', 'sure', 'ok', 'okay', 'go ahead', 'proceed', 'do it', 'try it',
                    'confirm', 'no', 'no leave it', 'no thanks'}
# Anchored: "Which feed should I use?" is a real question, not a permission request.
PERMISSION = re.compile(r"^(?:[^,?]{0,60},\s*)?(?:would you like me to|do you want me to|want me to|shall i|should i|may i|can i)\b", re.I)
SOURCE_SNAPSHOTS = 2
CONTINUE = '''\nYour previous draft reply was withheld because it asked permission instead of acting (data only): {draft}
Inspecting, previewing, retrying and preparing a proposal need no permission: a proposal changes nothing until the user presses Approve. If the user's request covers that step, do it now with tools. If the user must choose between real alternatives, call offer_choices. If they asked for no change, just answer without offering.'''


def acknowledgement(text):
    return ' '.join(re.sub(r'[^\w\s]', ' ', text.casefold()).split()) in ACKNOWLEDGEMENTS


def closing_question(text):
    """The question a reply ends on, or '' when it does not end by asking."""
    text = text.strip()
    if not text.endswith('?'): return ''
    return re.split(r'(?<=[.!?])\s+|\n', text)[-1]


def asks_permission(text):
    return bool(PERMISSION.search(closing_question(text)))


def reply_choices(text):
    """Buttons for a yes/no closing question; alternatives need real labels."""
    question = closing_question(text)
    return list(YES_NO) if PERMISSION.search(question) and not re.search(r'\bor\b', question, re.I) else []


def compact_sources(history):
    """Drop superseded page HTML, which otherwise crowds out the conversation."""
    names = {call.get('id'): call.get('function', {}).get('name') for message in history for call in message.get('tool_calls') or []}
    result, seen = list(history), set()
    for index in range(len(result) - 1, -1, -1):
        message = result[index]
        if message['role'] != 'tool' or names.get(message.get('tool_call_id')) != 'inspect_source': continue
        data = json.loads(message['content'])
        if 'untrusted_html' not in data: continue
        if data['source_url'] not in seen and len(seen) < SOURCE_SNAPSHOTS:
            seen.add(data['source_url'])
            continue
        result[index] = dict(message, content=json.dumps(dict(source_url=data['source_url'], note='Older page snapshot removed. Call inspect_source again if the HTML is needed.')))
    return result


def outcome_note(draft, outcome):
    """Describe a decided proposal so later 'do the same' requests have a referent."""
    payload = json.loads(draft['payload'])
    if draft['kind'] == 'feed':
        after, before = payload['config'], payload.get('before')
        label = f"feed #{draft['profile_id']} \"{after['feed_title']}\"" if before else f"new feed \"{after['feed_title']}\""
        changed = {key: ({'from': before.get(key), 'to': value} if before else value) for key, value in after.items() if not before or before.get(key) != value}
        details = dict(changes=changed)
    else:
        label = draft['kind'].replace('_', ' ') + (f" on feed #{draft['profile_id']}" if draft['profile_id'] else '')
        details = {key: value for key, value in payload.items() if not key.startswith('_') and key in ('action', 'active', 'name', 'feed_title', 'impact', 'before', 'appearance', 'timezone_name', 'settings', 'config')}
    return f'{outcome} Proposal for {label}: ' + json.dumps(details)[:3000]


def recent_changes(history):
    return [message['_outcome'] for message in history if message.get('_outcome')][-4:]


def low_impact(draft):
    """Single-item, reversible actions the user can undo with one tap."""
    payload = draft['payload']
    return (draft['kind'] == 'appearance'
            or draft['kind'] == 'topics' and payload['action'] in ('save', 'unsave', 'mark_read')
            or draft['kind'] == 'notifications' and payload['action'] == 'mark_read')


def shortened_titles(before, after, document):
    """Titles a selector change would cut, e.g. to only the text inside a link."""
    from bs4 import BeautifulSoup
    from urllib.parse import urljoin
    if (before.title_selector, before.item_selector) == (after.title_selector, after.item_selector): return []
    soup = BeautifulSoup(document.html, 'html.parser')

    def text(node, selector):
        found = core.select_node_with_scope(node, selector)
        return found.get_text(' ', strip=True) if found is not None else ''
    try:
        # Match by link, because the old link selector may be the broken part.
        old = {}
        for node in soup.select(before.item_selector):
            title = text(node, before.title_selector)
            for anchor in ([node] if node.get('href') else []) + node.select('a[href]'):
                old.setdefault(urljoin(document.final_url, anchor['href']), title)
        cut = []
        for node in soup.select(after.item_selector):
            anchor = core.select_node_with_scope(node, after.link_selector)
            if anchor is None or not anchor.get('href'): continue
            title, previous = text(node, after.title_selector), old.get(urljoin(document.final_url, anchor['href']), '')
            if title and title in previous and len(re.findall(r'\w{2,}', previous.replace(title, ' ', 1))) >= 2:
                cut.append({'from': previous[:200], 'to': title[:200]})
        return cut
    except Exception:
        return []  # Advisory only: extraction itself already succeeded.


def explain_extraction(config, requested_url, document):
    """Concrete reasons an extraction failed, so the model can repair it unaided."""
    from bs4 import BeautifulSoup
    from urllib.parse import urljoin, urlsplit
    facts = {}
    if document.final_url != requested_url:
        facts['redirected'] = {'from': requested_url, 'to': document.final_url}
    try:
        nodes = BeautifulSoup(document.html, 'html.parser').select(config.item_selector)
        host = urlsplit(document.final_url).netloc
        titles = links = 0
        offsite, samples, unlinked = [], [], []
        for node in nodes:
            title = core.select_node_with_scope(node, config.title_selector)
            anchor = core.select_node_with_scope(node, config.link_selector)
            text = title.get_text(' ', strip=True)[:160] if title is not None else ''
            href = anchor.get('href') if anchor is not None else None
            titles += bool(text); links += bool(href)
            if href and urlsplit(urljoin(document.final_url, href)).netloc != host: offsite.append(dict(title=text, href=href[:300]))
            elif text and href: samples.append(dict(title=text, href=href[:300]))
            elif not href: unlinked.extend(a['href'][:300] for a in node.select('a[href]')[:1])
        facts.update(items_matched=len(nodes), with_title=titles, with_link=links, offsite_links=len(offsite))
        if nodes and titles == len(nodes) and not links:
            facts['cause'] = 'Only link_selector fails. title_selector and item_selector work: keep them and change link_selector alone.'
        if offsite: facts['offsite_examples'] = offsite[:3]
        if samples: facts['usable_examples'] = samples[:3]
        if unlinked: facts['links_missed_by_link_selector'] = unlinked[:3]
    except Exception:
        facts['selector_error'] = 'A selector could not be evaluated.'
    return ' Diagnostics (untrusted page data): ' + json.dumps(facts)
