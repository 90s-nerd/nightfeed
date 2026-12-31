(() => {
  const panel = document.querySelector('[data-assistant-panel]');
  if (!panel) return;
  const recent = panel.querySelector('[data-assistant-recent]');
  const chatList = panel.querySelector('[data-assistant-conversations]');
  const menu = panel.querySelector('[data-assistant-menu]');
  const place = panel.querySelector('[data-assistant-place]');
  const latest = panel.querySelector('[data-assistant-latest]');
  const messages = panel.querySelector('[data-assistant-messages]');
  const status = panel.querySelector('[data-assistant-status]');
  const form = panel.querySelector('[data-assistant-form]');
  const input = form.elements.message;
  const mic = panel.querySelector('[data-assistant-mic]');
  const speak = panel.querySelector('[data-assistant-speak]');
  const send = panel.querySelector('[data-assistant-send]');
  const stop = panel.querySelector('[data-assistant-stop]');
  let turnController, stopRequested = false;
  const upload = panel.querySelector('[data-assistant-upload]');
  const attachments = panel.querySelector('[data-assistant-attachments]');
  let images = [], readingImages = false;
  const launcher = document.querySelector('[data-assistant-toggle]');
  let conversation = '', busy = false, recorder, media, recordTimer, pendingNavigation = '', turnError = false, retrying = false, activeStream = false, reloadTimer;
  let recordingCancelled = false, startingRecording = false;
  const stored = key => { try { return sessionStorage.getItem('nightfeed-assistant:' + key); } catch (_) { return null; } };
  const remember = (key, value) => { try { sessionStorage.setItem('nightfeed-assistant:' + key, value); } catch (_) {} };
  const node = (tag, text, cls) => { const el = document.createElement(tag); if (text) el.textContent = text; if (cls) el.className = cls; return el; };
  // Follow new content only while the reader is already at the end.
  let following = true;
  const nearEnd = () => messages.scrollHeight - messages.scrollTop - messages.clientHeight < 60;
  const bottom = force => {
    if (force) following = true;
    if (following) messages.scrollTop = messages.scrollHeight;
    latest.hidden = following || nearEnd();
  };
  messages.addEventListener('scroll', () => { following = nearEnd(); if (following) latest.hidden = true; }, {passive:true});
  // Folding, rotating or opening the keyboard keeps the newest message in view.
  new ResizeObserver(() => { if (following) bottom(); }).observe(messages);
  latest.addEventListener('click', () => { bottom(true); messages.focus({preventScroll:true}); });
  const symbol = path => { const svg = document.createElementNS('http://www.w3.org/2000/svg', 'svg'); svg.setAttribute('viewBox', '0 0 24 24'); svg.setAttribute('aria-hidden', 'true'); const shape = document.createElementNS(svg.namespaceURI, 'path'); shape.setAttribute('d', path); svg.append(shape); return svg; };
  const button = (label, cls, action) => { const el = node('button', label, cls); el.type = 'button'; el.addEventListener('click', action); return el; };
  const say = text => { if (busy) return; input.value = text; form.requestSubmit(); };
  let activityBox;
  const activity = entry => {
    if (!activityBox) {
      activityBox = node('details', '', 'assistant-activity');
      activityBox.append(node('summary', 'Activity'), node('ol'));
      messages.append(activityBox);
    }
    const list = activityBox.querySelector('ol');
    let row = Array.from(list.children).find(item => item.dataset.stepId === entry.id);
    if (!row) { row = node('li'); row.dataset.stepId = entry.id; list.append(row); }
    row.dataset.status = entry.status;
    // Text that was already shown stays in place; only the label and state change.
    let detail = row.querySelector('p');
    row.replaceChildren(node('strong', entry.label), node('small', entry.status === 'running' ? 'In progress' : entry.status === 'error' ? 'Failed' : entry.status === 'stopped' ? 'Stopped' : 'Completed'));
    if (entry.detail || detail) {
      detail ||= node('p'); detail.setAttribute('aria-live', 'off');
      if (entry.detail && detail.textContent !== entry.detail) detail.textContent = entry.detail;
      row.append(detail);
    }
    activityBox.querySelector('summary').textContent = `Activity · ${list.children.length} ${list.children.length === 1 ? 'step' : 'steps'}`;
    bottom();
  };
  const liveText = value => {
    const row = Array.from(activityBox?.querySelectorAll('li') || []).find(item => item.dataset.stepId === value.id);
    if (!row) return;
    let detail = row.querySelector('p');
    if (!detail) { detail = node('p'); detail.setAttribute('aria-live', 'off'); row.append(detail); }
    detail.append(value.text); bottom();
  };
  // A reply arrives whole, so start reading a long one at its first line, not its last.
  const showReply = article => {
    if (!following || article.offsetHeight < messages.clientHeight) { bottom(); return; }
    following = false; messages.scrollTop += article.getBoundingClientRect().top - messages.getBoundingClientRect().top - 8;
    latest.hidden = nearEnd();
  };
  const deviceContext = () => { let token=''; try { token=localStorage.getItem('nightfeed.push.device') || ''; } catch (_) {} return {device_token:token, appearance:document.documentElement.dataset.theme || 'system'}; };
  // IDs only: the server looks up titles with this account's permissions.
  const visibleItems = () => Array.from(document.querySelectorAll('main [data-topic-id], .item-card[data-topic-id]'), item => item.closest('details:not([open])') ? NaN : Number(item.dataset.topicId)).filter(Number.isSafeInteger).slice(0, 25);
  // One round button at a time: stop while working, send when there is something to send, else dictate.
  const showSend = () => {
    const empty = !input.value.trim() && !images.length, canRecord = Boolean(navigator.mediaDevices?.getUserMedia && window.MediaRecorder);
    mic.hidden = !stop.hidden || !canRecord || (!empty && recorder?.state !== 'recording');
    send.hidden = !stop.hidden || !mic.hidden;
    send.disabled = busy || readingImages || empty;
  };
  const setBusy = value => {
    busy = value; panel.dataset.busy = String(value); input.readOnly = value;
    stop.hidden = !value || !conversation;
    showSend();
    upload.disabled = value || readingImages;
    panel.querySelectorAll('.assistant-remove-image').forEach(button => { button.disabled = value || readingImages; });
    mic.disabled = value || !navigator.mediaDevices?.getUserMedia || !window.MediaRecorder;
    panel.querySelector('[data-assistant-new]').disabled = value;
    panel.querySelector('[data-assistant-delete]').disabled = value || !conversation;
    panel.querySelectorAll('[data-assistant-conversations] button,[data-apply-draft],[data-assistant-action],.task-setup button').forEach(control => { control.disabled = value || 'always' in control.dataset; });
  };
  const api = async (path, options = {}) => {
    const response = await fetch(path, options);
    const value = await response.json();
    if (!response.ok) throw new Error(value.error || 'Request failed.');
    return value;
  };
  const link = (label, href) => {
    const a = node('a', label);
    let url;
    try { url = new URL(href, location.origin); } catch (_) { return node('span', label); }
    if (!['http:', 'https:'].includes(url.protocol)) return node('span', label);
    a.href = url.href;
    if (url.origin !== location.origin) { a.target = '_blank'; a.rel = 'noreferrer noopener'; }
    return a;
  };
  const imagePreview = (target, items) => {
    for (const item of items) {
      const img = document.createElement('img'); img.src = item.data_url; img.alt = item.name; img.className = 'assistant-image'; target.append(img);
    }
  };
  const renderAttachments = () => {
    attachments.replaceChildren(); attachments.hidden = !images.length;
    images.forEach((item, index) => {
      const tile = node('div', '', 'assistant-attachment'); imagePreview(tile, [item]);
      const remove = node('button', '×', 'assistant-remove-image'); remove.type = 'button'; remove.setAttribute('aria-label', 'Remove ' + item.name);
      remove.disabled = busy; remove.addEventListener('click', () => { images.splice(index, 1); renderAttachments(); resize(); });
      tile.append(remove); attachments.append(tile);
    });
  };
  const addImages = async files => {
    if (busy || readingImages) return;
    readingImages = true; setBusy(busy);
    try {
      if (images.length + files.length > 4) throw new Error('Attach up to four images.');
      const added = [];
      for (const file of files) {
        if (!['image/png','image/jpeg','image/webp'].includes(file.type) || file.size > 2 * 1024 * 1024) throw new Error('Use PNG, JPEG or WebP images up to 2 MB each.');
        const data_url = await new Promise((resolve, reject) => { const reader = new FileReader(); reader.onload = () => resolve(reader.result); reader.onerror = () => reject(new Error('Could not read this image.')); reader.readAsDataURL(file); });
        await new Promise((resolve, reject) => { const img = new Image(); img.onload = resolve; img.onerror = () => reject(new Error('Could not open this image.')); img.src = data_url; });
        added.push({name:file.name || 'Pasted image', data_url});
      }
      images.push(...added); renderAttachments(); status.textContent = '';
    } catch (error) { status.textContent = error.message; }
    finally { readingImages = false; upload.value = ''; setBusy(busy); resize(); input.focus(); }
  };
  panel.querySelector('[data-assistant-add-image]').addEventListener('click', () => { panel.querySelector('.assistant-shortcuts').open = false; upload.click(); });
  upload.addEventListener('change', () => addImages(Array.from(upload.files)));
  input.addEventListener('paste', event => { const files = Array.from(event.clipboardData?.files || []); if (files.length) { event.preventDefault(); addImages(files); } });
  form.addEventListener('dragover', event => { if (Array.from(event.dataTransfer.types).includes('Files')) event.preventDefault(); });
  form.addEventListener('drop', event => { if (event.dataTransfer.files.length) { event.preventDefault(); addImages(Array.from(event.dataTransfer.files)); } });
  // Build DOM nodes rather than accepting HTML from model responses.
  const inlineMarkdown = (target, text, depth = 0) => {
    if (depth > 5) { target.append(document.createTextNode(text)); return; }
    const tokens = /(\\[\\`*_{}\[\]()#+.!>\-]|`[^`\n]+`|\*\*[^*\n]+\*\*|__[^_\n]+__|\*[^*\n]+\*|\[(?:\\.|[^\]\\\n])+\]\((?:\\.|[^\s()\\]|\([^\s()]*\))+\))/g;
    const unescape = value => value.replace(/\\([\\`*_{}\[\]()#+.!>\-])/g, '$1');
    let cursor = 0;
    for (const match of text.matchAll(tokens)) {
      target.append(document.createTextNode(text.slice(cursor, match.index)));
      const token = match[0];
      if (token[0] === '\\') {
        target.append(document.createTextNode(unescape(token)));
      } else if (token[0] === '[') {
        const parts = token.match(/^\[((?:\\.|[^\]\\\n])+)\]\(((?:\\.|[^\s()\\]|\([^\s()]*\))+)\)$/);
        target.append(link(unescape(parts[1]), unescape(parts[2])));
      } else {
        const code = token[0] === '`', bold = token.startsWith('**') || token.startsWith('__');
        const element = document.createElement(code ? 'code' : bold ? 'strong' : 'em');
        const value = token.slice(bold ? 2 : 1, bold ? -2 : -1);
        if (code) element.textContent = value;
        else inlineMarkdown(element, value, depth + 1);
        target.append(element);
      }
      cursor = match.index + token.length;
    }
    target.append(document.createTextNode(text.slice(cursor)));
  };
  const renderReply = (target, text) => {
    target.replaceChildren(); target.classList.add('assistant-markdown');
    const lines = text.replace(/\r\n?/g, '\n').split('\n');
    let paragraph, list, quote, code;
    for (const line of lines) {
      if (code) {
        if (/^\s*```/.test(line)) code = null;
        else code.textContent += (code.textContent ? '\n' : '') + line;
        continue;
      }
      if (/^\s*```/.test(line)) {
        const pre = node('pre'); code = node('code'); pre.append(code); target.append(pre);
        paragraph = list = quote = null; continue;
      }
      if (!line.trim()) { paragraph = list = quote = null; continue; }
      const heading = line.match(/^#{1,6}\s+(.+)$/);
      const item = line.match(/^\s*(?:([-*+])|\d+[.)])\s+(.+)$/);
      if (heading) {
        const h = node('h4'); inlineMarkdown(h, heading[1]); target.append(h); paragraph = list = quote = null;
      } else if (item) {
        const tag = item[1] ? 'ul' : 'ol';
        if (!list || list.localName !== tag) { list = node(tag); target.append(list); }
        const li = node('li'); inlineMarkdown(li, item[2]); list.append(li); paragraph = quote = null;
      } else if (/^>\s?/.test(line)) {
        if (!quote) { quote = node('blockquote'); target.append(quote); }
        else quote.append(node('br'));
        inlineMarkdown(quote, line.replace(/^>\s?/, '')); paragraph = list = null;
      } else {
        if (!paragraph) { paragraph = node('p'); target.append(paragraph); }
        else paragraph.append(node('br'));
        inlineMarkdown(paragraph, line); list = quote = null;
      }
    }
  };
  const message = (role, text, items = []) => {
    const article = node('article', '', 'assistant-message'); article.dataset.role = role;
    article.append(node('span', role === 'user' ? 'You:' : 'Nightfeed:', 'sr-only'));
    const content = node('div');
    if (role === 'assistant') renderReply(content, text); else content.textContent = text;
    imagePreview(article, items); article.append(content); messages.append(article); bottom(role === 'user');
    return content;
  };
  const choices = (content, values, mode='single') => {
    if (!values?.length) return;
    const row=node('div','','assistant-choices');
    const selected=new Set(['Nightfeed']);
    for (const value of values) {
      const button=node('button',value,'assistant-chip');button.type='button';button.dataset.assistantAction='';
      if (mode==='multi') {
        button.setAttribute('aria-pressed',String(selected.has(value)));if(value==='Nightfeed'){button.dataset.always='';button.disabled=true;}
        button.addEventListener('click',()=>{ if (busy) return; if (selected.has(value)) selected.delete(value);else selected.add(value);button.setAttribute('aria-pressed',String(selected.has(value))); });
      } else button.addEventListener('click',()=>{ if (busy) return;input.value=value;form.requestSubmit(); });
      row.append(button);
    }
    if (mode==='multi') {
      const next=node('button','Continue','assistant-button is-main');next.type='button';
      next.addEventListener('click',()=>{ if (busy) return;input.value=selected.has('Push')?(selected.has('Email')?'Push and email':'Push'):selected.has('Email')?'Email':'Nightfeed only';form.requestSubmit(); });row.append(next);
    }
    content.closest('.assistant-message').append(row);
  };
  const previews = (target, entries) => {
    for (const item of entries || []) {
      const row = node('div', '', 'assistant-preview');
      row.append(node('p', item.title));
      if (item.link) row.append(link(item.link, item.link));
      if (item.summary) row.append(node('p', item.summary));
      target.append(row);
    }
  };
  // Reflect an applied or undone change on the page behind the panel.
  const applyEffects = data => {
    if (['system','light','dark'].includes(data.browser_action?.appearance)) document.dispatchEvent(new CustomEvent('nightfeed:appearance',{detail:data.browser_action.appearance}));
    if (data.browser_action?.unread_notifications !== undefined) {
      const action=data.browser_action; window.nightfeedUnread?.(action.unread_notifications);
      for (const id of action.notification_ids || []) {
        const row=document.querySelector(`[data-notification-id="${id}"]`); if (!row) continue;
        if (action.notification_action?.startsWith('delete') || new URL(location.href).searchParams.get('status') === 'unread') row.remove();
        else { row.classList.remove('notification-unread'); row.querySelector('.notification-dot')?.remove(); row.querySelector(`form[action="/notifications/${id}/read"]`)?.remove(); }
      }
      const list=document.querySelector('main .list-stack');
      if (action.notification_action?.startsWith('delete') && list && !list.children.length) list.replaceWith(node('div', 'No notifications here.', 'empty-state'));
    }
    if (data.browser_action?.topic_action) {
      const action=data.browser_action;
      for (const id of action.topic_ids || []) document.querySelectorAll(`[data-topic-id="${id}"]`).forEach(row => {
        if (['save','unsave'].includes(action.topic_action)) row.querySelectorAll('[data-topic-save]').forEach(button => {
          const saved=action.topic_action==='save'; button.setAttribute('aria-pressed', String(saved)); button.setAttribute('aria-label', saved ? 'Remove from saved' : 'Save for later');
          const label=button.querySelector('span'); if (label) label.textContent=saved ? 'Saved' : 'Save for later';
        });
        else { row.querySelector('.topic-new')?.remove(); row.querySelector('.topic-updated')?.remove(); }
      });
    }
  };
  const details = (label, content) => { const more = node('details', '', 'assistant-more'); more.append(node('summary', label), content); more.addEventListener('toggle', () => bottom()); return more; };
  const rows = entries => {
    const list = node('dl', '', 'assistant-rows');
    for (const entry of entries) {
      const line = node('div'), value = node('dd');
      if (entry.before !== undefined) value.append(node('del', entry.before), node('span', ' changes to ', 'sr-only'));
      value.append(node('b', entry.time ? window.nightfeedTasks.date(entry.time) : entry.after));
      line.append(node('dt', entry.label), value); list.append(line);
    }
    return list;
  };
  const decide = async (path, working, box, body) => {
    stopRequested = false; setBusy(true); status.textContent = working;
    try {
      const result = await api(`/api/assistant/conversations/${conversation}/${path}/${box.dataset.draftId}`, {method:'POST', headers:{'Content-Type':'application/json'}, body:JSON.stringify(body || {})});
      status.textContent = '';
      if (!stopRequested) resultCard(result, false);
      return true;
    } catch (error) { status.textContent = error.message; return false; }
    finally { setBusy(false); }
  };
  const nextSteps = steps => {
    const list = node('div', '', 'assistant-choices');
    for (const step of steps) { const chip = button(step.label, 'assistant-chip', () => say(step.prompt)); chip.dataset.assistantAction = ''; chip.disabled = busy; list.append(chip); }
    return list;
  };
  const proposalCard = data => {
    const view = data.view, box = node('section', '', 'assistant-card assistant-proposal'); box.dataset.draftId = data.draft_id;
    const heading = node('h3', view.title); heading.id = 'assistant-card-' + data.draft_id; box.setAttribute('aria-labelledby', heading.id); box.append(heading);
    if (view.note || view.warning) { const note = node('p', view.note ? view.note + ' ' : ''); if (view.warning) note.append(node('strong', view.warning)); box.append(note); }
    for (const title of view.items || []) box.append(node('p', title));
    if (view.rows.length) box.append(rows(view.rows));
    if (view.preview?.items.length) { const list = node('ul'); for (const item of view.preview.items) { const line = node('li'); line.append(item.link ? link(item.title, item.link) : item.title); list.append(line); } box.append(details(view.preview.label, list)); }
    if (view.technical.length) box.append(details('See the technical details', rows(view.technical)));
    const approve = button(view.approve, 'assistant-button ' + (view.danger ? 'is-danger' : 'is-main'), () => decide('apply', 'Working on it…', box, deviceContext()));
    const deny = button(view.deny, 'assistant-button', () => decide('deny', '', box));
    const actions = node('div', '', 'assistant-buttons'); actions.append(approve, deny); box.append(actions);
    if (view.alternative) { const other = button(view.alternative.label, 'assistant-link', async () => { if (await decide('deny', '', box)) say(view.alternative.prompt); }); box.append(other); }
    for (const control of box.querySelectorAll('button')) { control.dataset.applyDraft = data.draft_id; control.disabled = busy; }
    messages.append(box); bottom();
    // Never open a tall card at its buttons with the change itself out of view.
    if (following && box.offsetHeight > messages.clientHeight) { messages.scrollTop += box.getBoundingClientRect().top - messages.getBoundingClientRect().top - 8; following = false; }
  };
  const resultCard = (data, replay) => {
    const view = data.view, existing = Array.from(messages.querySelectorAll('[data-draft-id]')).find(el => el.dataset.draftId === data.draft_id);
    const box = existing || node('section'); box.className = 'assistant-card assistant-result'; box.dataset.draftId = data.draft_id; box.dataset.tone = view.tone; box.removeAttribute('aria-labelledby'); box.replaceChildren();
    if (!replay) applyEffects(data);
    const done = node('div', '', 'assistant-done');
    if (view.tone === 'success') done.append(symbol('m5 12.5 4.5 4.5L19 7.5'));
    done.append(node('span', view.headline));
    if (view.undoable) { const back = button('Undo', '', () => decide('undo', 'Undoing…', box, deviceContext())); back.setAttribute('aria-label', 'Undo: ' + view.headline); back.dataset.applyDraft = data.draft_id; back.disabled = busy; done.append(back); }
    box.append(done);
    if (view.detail) box.append(node('p', view.detail));
    if (view.link && data.url && data.url !== location.pathname + location.search) { const line = node('p'); line.append(link(view.link, data.url)); box.append(line); }
    // Next steps belong to what just happened, not to every old result.
    if (view.next.length && !replay) box.append(nextSteps(view.next));
    if (!existing) messages.append(box); bottom();
  };
  const topicHeaders = {'Content-Type':'application/json', 'X-CSRF-Token':document.querySelector('meta[name=topic-csrf]')?.content || ''};
  const itemRows = (content, items) => {
    if (!items?.length) return;
    const known = new Map(items.map(item => [String(item.id), item])), unread = new Map(), lists = new Set();
    for (const line of content.querySelectorAll('li')) {
      const anchor = line.querySelector('a[href]'), item = anchor && known.get(new URL(anchor.href).searchParams.get('item'));
      if (!item || new URL(anchor.href).origin !== location.origin) continue;
      const text = node('div'), about = node('small'), when = node('span');
      window.nightfeedTime(when, item.discovered_at, ''); about.append(item.feed_title + ' · ', when); text.append(anchor, about);
      const save = button('', 'assistant-icon', async () => {
        const saved = save.getAttribute('aria-pressed') !== 'true'; save.disabled = true;
        try {
          await api(`/api/topics/${item.id}/save`, {method:'POST', headers:topicHeaders, body:JSON.stringify({saved})}); show(saved); status.textContent = '';
          applyEffects({browser_action:{topic_action:saved ? 'save' : 'unsave', topic_ids:[item.id]}});
        } catch (error) { status.textContent = error.message; }
        finally { save.disabled = false; }
      });
      const show = saved => { save.setAttribute('aria-pressed', String(saved)); save.setAttribute('aria-label', 'Save: ' + anchor.textContent); save.title = saved ? 'Remove from saved' : 'Save for later'; };
      save.append(symbol('M7 4h10v16l-5-4-5 4Z')); show(item.saved);
      line.className = 'assistant-item'; line.replaceChildren(text, save); lists.add(line.parentElement);
      if (!item.seen) unread.set(item.id, item.revision);
    }
    for (const list of lists) if (Array.from(list.children).every(line => line.matches('.assistant-item'))) list.classList.add('assistant-items');
    if (!unread.size) return;
    const mark = button(unread.size === 1 ? 'Mark it read' : `Mark these ${unread.size} read`, 'assistant-chip', async () => {
      mark.disabled = true;
      try {
        await api('/api/topics/seen', {method:'POST', headers:topicHeaders, body:JSON.stringify({ids:[...unread.keys()], revisions:Object.fromEntries(unread)})});
        applyEffects({browser_action:{topic_action:'mark_read', topic_ids:[...unread.keys()]}}); mark.textContent = 'Marked read'; status.textContent = '';
      } catch (error) { mark.disabled = false; status.textContent = error.message; }
    });
    const row = node('div', '', 'assistant-choices assistant-item-actions'); row.append(mark); content.closest('.assistant-message').append(row);
  };
  const retryButton = (text, sentImages) => {
    messages.querySelectorAll('[data-assistant-retry]').forEach(row => row.remove());
    const row = node('div', '', 'assistant-choices'); row.dataset.assistantRetry = '';
    row.append(button('Try again', 'assistant-button is-main', () => { if (busy) return; retrying = true; images = sentImages.slice(); say(text); }));
    messages.append(row); bottom();
  };
  // What fits the open page, wherever the conversation starts.
  let starters;
  const loadStarters = async () => {
    try { starters = await api('/api/assistant/starters?' + new URLSearchParams({path:location.pathname, search:location.search})); }
    catch (_) { starters = {place:'', page:null, title:'What can I do for you?', items:[]}; }
    place.textContent = starters.place;
  };
  const showStarters = (lastPage, fresh) => {
    if (!starters) return;
    if (fresh) {
      const box = node('section', '', 'assistant-start'); box.append(node('h2', starters.title));
      for (const item of starters.items) { const row = button(item.label, '', () => say(item.prompt)); row.dataset.assistantAction = ''; box.append(row); }
      messages.append(box);
    } else if (starters.page && JSON.stringify(starters.page) !== JSON.stringify(lastPage) && starters.items.length) {
      const box = node('section', '', 'assistant-here'); box.append(node('p', starters.title), nextSteps(starters.items.slice(0, 3))); messages.append(box);
    }
  };
  const card = ({kind, data}, replay = false) => {
    if (data.view) { (kind === 'draft' ? proposalCard : resultCard)(data, replay); return; }
    if (kind === 'task_setup') {
      const content=message('assistant',`Would you like to continue setting up your watch for “${data.topic}”?`);
      content.closest('.assistant-message').dataset.setupId=data.setup_id;
      if (!replay) choices(content,['Set up this watch']);
      bottom();return;
    }
    if (kind === 'tasks') {
      const box=node('section','','assistant-card');box.append(node('h3','Tasks'));const list=node('div');box.append(list);
      const openTask=task=>location.assign('/tasks?task='+task.id),refreshTasks=async()=>{const result=await api('/api/tasks');window.nightfeedTasks.renderList(list,result.tasks,openTask,refreshTasks);};
      window.nightfeedTasks.renderList(list,data.tasks,openTask,refreshTasks);
      if (data.has_more) box.append(node('small',`Showing ${data.returned_count} of ${data.total_count} tasks. Ask “show more results” for the next page.`));
      messages.append(box);bottom();return;
    }
    if (kind === 'navigation') {
      if (!replay) pendingNavigation = data.navigate;
      const box = node('section', '', 'assistant-card'); box.append(link('Open saved topic safely', data.navigate)); messages.append(box); return;
    }
    const existing = kind === 'result' ? Array.from(messages.querySelectorAll('[data-draft-id],[data-setup-id]')).find(el => data.draft_id && el.dataset.draftId === data.draft_id || data.setup_id && el.dataset.setupId === data.setup_id) : null;
    const box = existing || node('section', '', 'assistant-card');
    if (existing) { box.replaceChildren(); box.classList.remove('assistant-proposal'); }
    if (kind === 'preview') {
      box.append(node('h3', `${data.matched_count} source matches`)); previews(box, data.items);
    } else if (kind === 'search') {
      box.append(node('h3', data.total_count === undefined ? 'Stored content' : `${data.total_count} matching items`));
      if (data.added_on) box.append(node('small', `Added ${data.added_on} · ${data.timezone}`));
      else if (data.added_from || data.added_until) box.append(node('small', `Added ${data.added_from || 'earlier'} to ${data.added_until || 'now'} · ${data.timezone}`));
      if (data.truncated) box.append(node('p', `Showing ${data.returned_count} of ${data.total_count} matching items.`));
      if (!data.items.length) box.append(node('p', 'No matching items.'));
      for (const item of data.items) {
        const row = node('p'); row.append(link(item.title, item.url), node('small', ` · ${item.feed_title}`)); box.append(row);
      }
      if (data.has_more) box.append(node('small', 'Ask “show more items” for the next page.'));
    } else if (kind === 'feeds') {
      box.append(node('h3', `${data.total_count ?? data.feeds.length} feeds`));
      for (const feed of data.feeds) {
        const row=node('p');row.append(link(feed.feed_title || feed.config.feed_title,feed.url),node('small',` · ${feed.active ? feed.last_status : 'paused'} · ${feed.stored_item_count} items`));box.append(row);
      }
      if (data.has_more) box.append(node('small','Ask “show more results” for the next page.'));
    } else if (kind === 'notifications') {
      box.append(node('h3', `${data.unread_count} unread notifications`));
      if (data.truncated) box.append(node('p', `Showing ${data.returned_count} of ${data.total_count} ${data.status} notifications.`));
      for (const item of data.items) { const row=node('p'); row.append(link(item.title, item.url), node('small', item.read ? ' · Read' : ' · Unread')); box.append(row); }
      if (data.has_more) box.append(node('small','Ask “show more results” for the next page.'));
    } else if (kind === 'result') {
      if (!replay) applyEffects(data);
      box.append(node('p', data.message));
      if (data.url) {
        const action = link('Open in Nightfeed ↗', data.url); action.className = 'assistant-action-link';
        box.append(action);
      }
    } else if (kind === 'help') {
      box.append(node('h3', 'Nightfeed help'));
      for (const article of data.articles) { box.append(link(article.title, article.url), node('p', article.text)); }
    }
    if (!existing) messages.append(box); bottom();
  };
  const markChat = () => chatList.querySelectorAll('button').forEach(entry => entry.setAttribute('aria-current', String(entry.dataset.conversationId === conversation)));
  const refreshList = async () => {
    const result = await api('/api/assistant/conversations');
    chatList.replaceChildren(...result.conversations.map(item => {
      const entry = button(item.title, '', () => { menu.open = false; switchView('chat'); load(item.id).catch(error => { status.textContent = error.message; }); });
      entry.dataset.conversationId = item.id; entry.title = item.title; entry.disabled = busy; return entry;
    }));
    recent.hidden = !result.conversations.length; markChat();
  };
  // Each chat keeps its own reasoning effort; a new one starts with the default from Settings.
  const effort = panel.querySelector('[data-assistant-effort]');
  let effortSaved = Promise.resolve(), savedEffort = '';
  const showEffort = value => {
    if (!effort) return;
    savedEffort = value ?? effort.dataset.default; effort.value = savedEffort;
  };
  const forgetEffort = () => { try { sessionStorage.removeItem('nightfeed-assistant:effort'); } catch (_) {} };
  const startChat = async () => {
    const result = await api('/api/assistant/conversations', {method:'POST', headers:{'Content-Type':'application/json'}, body:JSON.stringify(effort ? {reasoning_effort:effort.value} : {})});
    conversation = result.id; remember('conversation', conversation); savedEffort = effort?.value; forgetEffort();
  };
  effort?.addEventListener('change', () => {
    const id = conversation, value = effort.value;
    if (!id) { remember('effort', value); return; }
    effortSaved = effortSaved.then(() => api(`/api/assistant/conversations/${id}`, {method:'PATCH', headers:{'Content-Type':'application/json'}, body:JSON.stringify({reasoning_effort:value})}))
      .then(() => { if (conversation === id) savedEffort = value; })
      .catch(error => { if (conversation === id) { effort.value = savedEffort; status.textContent = `Reasoning not changed. ${error.message}`; } });
  });
  const load = async id => {
    if (id !== conversation) stopVoice();
    clearTimeout(reloadTimer);
    conversation = id; markChat(); following = true; latest.hidden = true; remember('conversation', id); messages.replaceChildren(); activityBox = null;
    showUsage(null); status.textContent = '';
    if (!id) { showEffort(stored('effort')); setBusy(false); showStarters(null, true); return; }
    const result = await api(`/api/assistant/conversations/${id}`);
    if (conversation !== id) return;
    showEffort(result.reasoning_effort);
    showUsage(result.usage && Object.keys(result.usage).length ? result.usage : null);
    let asked;
    for (const item of result.messages) {
      if (item.role === 'user') { asked = item; activityBox = null; }
      if (item.content || item.images?.length) { const content = message(item.role, item.content, item.images || []); itemRows(content, item.items); choices(content, item.choices, item.choice_mode); }
      (item.activity || []).forEach(activity); (item.cards || []).forEach(value => card(value, true));
      if (item.error && asked) retryButton(asked.content, asked.images || []);
    }
    if (!result.busy) showStarters(result.last_page, !result.messages.length);
    setBusy(result.busy);
    for (const box of messages.querySelectorAll('[data-draft-id]')) {
      if ((result.inactive_drafts || []).includes(box.dataset.draftId) && box.classList.contains('assistant-proposal')) {
        box.querySelectorAll('.assistant-buttons,.assistant-link').forEach(row => row.remove()); box.append(node('p', 'No longer active. Ask again if you still want this.'));
      }
    }
    status.textContent = result.busy ? 'Working… You can stop this response.' : '';
    if (result.busy) reloadTimer = setTimeout(() => { if (!panel.hidden && conversation === id && !activeStream) load(id).catch(error => { status.textContent = error.message; }); }, 3000);
    bottom();
  };
  const open = async value => {
    panel.hidden = !value; launcher.setAttribute('aria-expanded', String(value)); document.body.classList.toggle('assistant-open', value); remember('open', value ? '1' : '0');
    if (!value) { stopVoice(); recordingCancelled = true; if (recorder?.state === 'recording') recorder.stop(); window.speechSynthesis?.cancel(); launcher.focus(); return; }
    resize();
    try {
      await Promise.all([refreshList(), loadStarters()]);
      if (!activeStream) {
        const saved = conversation || stored('conversation') || '';
        await load(Array.from(chatList.children).some(entry => entry.dataset.conversationId === saved) ? saved : '');
      }
      input.focus();
    }
    catch (error) { await load(''); status.textContent = error.message; }
  };
  document.addEventListener('click', event => { panel.querySelectorAll('details[open]:not(.assistant-activity)').forEach(menu => { if (!menu.contains(event.target)) menu.open = false; }); });
  launcher.addEventListener('click', () => open(panel.hidden));
  const switchView = value => {
    panel.querySelector('[data-assistant-chat]').hidden = value !== 'chat';
    panel.querySelector('[data-assistant-tasks]').hidden = value !== 'tasks';
    place.textContent = value === 'tasks' ? 'Tasks' : starters?.place || '';
    if (value === 'tasks') window.nightfeedTasks.mount(panel.querySelector('[data-assistant-task-pane]'));
  };
  panel.querySelectorAll('[data-assistant-view]').forEach(control => control.addEventListener('click', () => { menu.open = false; switchView(control.dataset.assistantView); if (control.dataset.assistantView === 'chat') input.focus(); else panel.querySelector('[data-assistant-tasks] button').focus(); }));
  panel.querySelector('[data-assistant-close]').addEventListener('click', () => open(false));
  // A button on the page can ask a question in a new chat. Anything already typed stays in the box.
  document.addEventListener('click', async event => {
    const ask = event.target.closest('[data-assistant-ask]');
    if (!ask || ask.disabled) return;
    ask.disabled = true;
    try {
      if (panel.hidden) await open(true);
      if (busy || readingImages) { status.textContent = 'Wait for this reply to finish, then ask again.'; return; }
      switchView('chat'); await load('');
      const draft = input.value, kept = images;
      images = []; say(ask.dataset.assistantAsk);
      input.value = draft; images = kept; renderAttachments(); resize();
    } catch (error) { status.textContent = error.message; }
    finally { ask.disabled = false; }
  });
  panel.addEventListener('keydown', event => {
    if (event.key !== 'Escape') return;
    const shown = panel.querySelector('.assistant-menu[open],.assistant-shortcuts[open]');
    if (shown) { shown.open = false; shown.querySelector('summary').focus(); } else open(false);
  });
  panel.querySelector('[data-assistant-new]').addEventListener('click', () => { menu.open = false; switchView('chat'); forgetEffort(); load(''); input.focus(); });
  panel.querySelector('[data-assistant-delete]').addEventListener('click', async () => {
    menu.open = false;
    if (!conversation || !window.confirm('Delete this chat? Changes you already made stay.')) return;
    try { await api(`/api/assistant/conversations/${conversation}`, {method:'DELETE'}); forgetEffort(); await load(''); await refreshList(); }
    catch (error) { status.textContent = error.message; }
  });
  stop.addEventListener('click', async () => {
    stop.disabled = true; stopRequested = true; stopVoice(); clearTimeout(reloadTimer);
    status.textContent = 'Stopping…';
    try {
      await api(`/api/assistant/conversations/${conversation}/stop`, {method:'POST'});
      turnController?.abort(); activeStream = false;
      await load(conversation); status.textContent = '';
    } catch (error) { stopRequested = false; status.textContent = error.message; }
    finally { stop.disabled = false; }
  });
  form.addEventListener('submit', async event => {
    event.preventDefault(); const retry = retrying; retrying = false; if (busy || readingImages || (!input.value.trim() && !images.length)) return;
    const draftText = input.value, text = draftText.trim(), sentImages = images.slice();
    const controller = new AbortController(); turnController = controller; stopRequested = false;
    let accepted = false, rejected = false, completed = false;
    setBusy(true); activeStream = true; status.textContent = 'Thinking…';
    input.value = ''; images = []; renderAttachments(); resize();
    try {
      if (!conversation) { await startChat(); setBusy(true); }
      await effortSaved;
      const response = await fetch(`/api/assistant/conversations/${conversation}/messages`, {method:'POST', signal:controller.signal, headers:{'Content-Type':'application/json'}, body:JSON.stringify({message:text, images:sentImages, retry, path:location.pathname, search:location.search, visible_items:visibleItems(), ...deviceContext()})});
      if (!response.ok) {
        rejected = true;
        const error = await response.json().catch(() => ({}));
        throw new Error(error.error || (response.status === 413 ? 'Request is too large.' : `Request rejected (HTTP ${response.status}).`));
      }
      accepted = true;
      if (retry) { const asked = Array.from(messages.querySelectorAll('[data-role=user]')).at(-1); while (asked?.nextSibling) asked.nextSibling.remove(); asked?.remove(); }
      messages.querySelectorAll('.assistant-choices:not(.assistant-item-actions),.assistant-start,.assistant-here').forEach(row=>row.remove());
      message('user', text, sentImages); activityBox = null; pendingNavigation = ''; turnError = false;
      status.textContent = 'Thinking…';
      const reader = response.body.getReader(), decoder = new TextDecoder(); let buffer = '';
      const processEvent = block => {
        const type = block.split('\n').find(line => line.startsWith('event: '))?.slice(7);
        const raw = block.split('\n').find(line => line.startsWith('data: '))?.slice(6);
        if (!raw) return; const value = JSON.parse(raw);
        if (type === 'progress') status.textContent = value.title + (value.detail ? ': ' + value.detail : '');
        if (type === 'card') card(value);
        if (type === 'activity') activity(value);
        if (type === 'usage') showUsage(value);
        if (type === 'delta') liveText(value);
        if (type === 'message' && !value.card_only) {
          const keep = following, reply = message('assistant', value.content);
          itemRows(reply, value.items); choices(reply, value.choices, value.choice_mode);
          following = keep; showReply(reply.closest('.assistant-message'));
          if (speak.checked && window.speechSynthesis) {
            speechSynthesis.cancel(); const utterance = new SpeechSynthesisUtterance(value.content);
            speechSynthesis.speak(utterance);
          }
        }
        if (type === 'error') { turnError = true; status.textContent = ''; activityBox?.querySelectorAll('li[data-status=running]').forEach(row => { row.dataset.status = 'error'; row.querySelector('small').textContent = 'Failed'; }); message('assistant', value.error); retryButton(text, sentImages); }
        if (type === 'done') { completed = true; setBusy(false); if (pendingNavigation) { remember('open', '1'); location.assign(pendingNavigation); } }
      };
      while (true) {
        const {value, done} = await reader.read(); buffer += decoder.decode(value || new Uint8Array(), {stream:!done});
        let end; while ((end = buffer.indexOf('\n\n')) !== -1) { processEvent(buffer.slice(0, end)); buffer = buffer.slice(end + 2); }
        if (done) break;
      }
      if (!completed) throw new Error('The reply stream ended before completion.');
      status.textContent = '';
      await refreshList();
    } catch (error) {
      if (stopRequested || controller !== turnController) return;
      if (!accepted) { input.value = draftText; images = sentImages; renderAttachments(); resize(); }
      if (accepted) {
        status.textContent = 'Connection lost. Getting the reply…';
        reloadTimer = setTimeout(() => load(conversation).catch(() => { status.textContent = 'Could not reach Nightfeed. Reopen this chat to see the reply.'; }), 1500);
      } else status.textContent = rejected ? `Not sent. ${error.message}`
        : `Could not confirm delivery. Your draft is preserved. Reopen this conversation before retrying. ${error.message}`;
    }
    finally { if (controller === turnController) { activeStream = false; setBusy(false); resize(); input.focus(); } }
  });
  input.addEventListener('keydown', event => { if (event.key === 'Enter' && !event.shiftKey && !event.isComposing) { event.preventDefault(); form.requestSubmit(); } });
  const resize = () => { input.style.height = 'auto'; input.style.height = Math.min(input.scrollHeight, 180) + 'px'; showSend(); };
  input.addEventListener('input', resize);
  window.addEventListener('resize', () => { if (!panel.hidden) resize(); });
  const showUsage = value => {
    const output = panel.querySelector('[data-context-usage]');
    if (!value) {
      output.textContent = '';
      return;
    }
    if (!value.available) { output.textContent = 'This provider did not report token usage. See audit history for request sizes and timing.'; return; }
    let text = `${value.input_tokens.toLocaleString()} input · ${value.output_tokens.toLocaleString()} output tokens`;
    if (value.context_window) text += ` · ${Math.round(value.input_tokens / value.context_window * 100)}% of ${value.context_window.toLocaleString()} context window`;
    if (value.cached_tokens) text += ` · ${value.cached_tokens.toLocaleString()} cached`;
    text += value.estimated_usd === null ? ' · Cost unavailable' : ` · Estimated $${value.estimated_usd.toFixed(6)}`;
    output.textContent = text + ' (latest provider request)';
  };
  const stopVoice = () => {
    recordingCancelled = true; clearTimeout(recordTimer);
    if (recorder?.state === 'recording') recorder.stop();
    media?.getTracks().forEach(track => track.stop());
    window.speechSynthesis?.cancel();
  };
  const startRecording = async () => {
    if (busy || startingRecording || recorder?.state === 'recording') return;
    stopRequested = false;
    if (panel.dataset.voiceConfigured !== 'true') { status.textContent = 'Configure a transcription endpoint in AI settings to use voice input.'; stopVoice(); return; }
    try {
      startingRecording = true;
      recordingCancelled = false; window.speechSynthesis?.cancel(); media = await navigator.mediaDevices.getUserMedia({audio:{echoCancellation:true, noiseSuppression:true, autoGainControl:true}});
      if (panel.hidden || recordingCancelled) { media.getTracks().forEach(track => track.stop()); return; }
      const recording = new MediaRecorder(media), tracks = media.getTracks(), chunks = []; recorder = recording;
      recording.addEventListener('dataavailable', event => { if (event.data.size) chunks.push(event.data); });
      recording.addEventListener('stop', async () => {
        clearTimeout(recordTimer); tracks.forEach(track => track.stop());
        mic.setAttribute('aria-pressed', 'false'); mic.setAttribute('aria-label','Dictate message');
        if (panel.hidden || recordingCancelled) return;
        setBusy(true); status.textContent = 'Transcribing…';
        const mime = recording.mimeType, data = new FormData(); data.append('audio', new Blob(chunks, {type:mime}), mime.includes('mp4') ? 'recording.m4a' : 'recording.webm');
        try {
          if (!conversation) await startChat();
          data.append('conversation',conversation);
          const result = await api('/api/assistant/transcribe', {method:'POST', body:data}); if (stopRequested) return; input.value = result.text; resize(); setBusy(false); form.requestSubmit();
        }
        catch (error) { stopVoice(); status.textContent = error.message; setBusy(false); }
      });
      recording.start(); mic.setAttribute('aria-pressed', 'true'); mic.setAttribute('aria-label','Finish dictation'); status.textContent = 'Dictating… tap the microphone when finished.';
      recordTimer = setTimeout(() => { if (recording.state === 'recording') recording.stop(); }, 60000);
    } catch (_) { stopVoice(); status.textContent = 'Microphone unavailable. Check browser permission and use HTTPS.'; }
    finally { startingRecording = false; }
  };
  mic.addEventListener('click', async () => {
    if (recorder?.state === 'recording') { recorder.stop(); return; }
    startRecording();
  });
  window.addEventListener('pagehide', () => { stopVoice(); clearTimeout(recordTimer); });
  // Quick, irregular blinks keep the companion alive without constant motion.
  const companions = Array.from(document.querySelectorAll('[data-companion]'));
  const motion = window.matchMedia('(prefers-reduced-motion: reduce)');
  let blinkTimer, blinkReady = false, firstBlink = true;
  const eyesOpen = () => companions.forEach(companion => { companion.dataset.blink = 'false'; });
  const scheduleBlink = () => {
    clearTimeout(blinkTimer); eyesOpen();
    if (!blinkReady || document.hidden) return;
    blinkTimer = setTimeout(() => blink(!motion.matches && Math.random() < .16), firstBlink ? 1500 + Math.random() * 1000 : 3500 + Math.random() * 4000);
  };
  const blink = double => {
    if (document.hidden) { scheduleBlink(); return; }
    firstBlink = false;
    companions.forEach(companion => { companion.dataset.blink = 'true'; });
    blinkTimer = setTimeout(() => {
      eyesOpen();
      if (double) blinkTimer = setTimeout(() => blink(false), 160 + Math.random() * 100);
      else scheduleBlink();
    }, 180 + Math.random() * 50);
  };
  Promise.all(companions.flatMap(companion => Array.from(companion.querySelectorAll('img'), image => image.decode())))
    .then(() => { blinkReady = true; scheduleBlink(); })
    .catch(() => { eyesOpen(); });
  document.addEventListener('visibilitychange', scheduleBlink);
  motion.addEventListener('change', scheduleBlink);
  window.addEventListener('pagehide', () => { clearTimeout(blinkTimer); eyesOpen(); });
  window.addEventListener('pageshow', scheduleBlink);
  setBusy(false);
  if (stored('open') === '1') open(true);
})();
