// Phone controls: the feed menu opens as a sheet, and search opens above the list.
document.addEventListener('DOMContentLoaded', () => {
  const root = document.documentElement;
  const menu = document.querySelector('[data-feed-menu]');
  const toggle = document.querySelector('[data-feed-menu-toggle]');
  const backdrop = document.querySelector('[data-feed-menu-close]');
  const searchLink = document.querySelector('[data-search-open]');
  if (!menu || !toggle || !backdrop || !searchLink) return;
  const phone = matchMedia('(max-width: 767px)');
  const behind = () => [document.querySelector('.main'), document.querySelector('.dock'), document.querySelector('.assistant-launcher')].filter(Boolean);
  const setMenu = (open, returnFocus = true) => {
    if (open === root.classList.contains('feed-menu-open')) return;
    root.classList.toggle('feed-menu-open', open);
    toggle.setAttribute('aria-expanded', String(open));
    backdrop.hidden = !open;
    behind().forEach(element => { element.inert = open; });
    if (open) (menu.querySelector('[aria-current]') || menu.querySelector('a')).focus();
    else if (returnFocus) toggle.focus();
  };
  toggle.addEventListener('click', () => setMenu(true));
  backdrop.addEventListener('click', () => setMenu(false));
  document.addEventListener('keydown', event => {
    if (event.key === 'Escape' && root.classList.contains('feed-menu-open')) { event.preventDefault(); setMenu(false); }
  });
  phone.addEventListener('change', () => setMenu(false, false));
  // A page restored from browser history must not reopen the sheet.
  window.addEventListener('pageshow', () => setMenu(false, false));

  // Filters change the address without reloading, so Safe Browser returns to the list as it is now.
  menu.querySelector('[data-nav-safe-browser]').addEventListener('click', event => {
    if (location.pathname === '/') event.currentTarget.href = `/safe-browser?return_to=${encodeURIComponent(location.pathname + location.search)}`;
  });

  const form = document.querySelector('.nav-search');
  const input = form?.querySelector('[name=q]');
  if (!form || !input) return;
  const cancel = document.createElement('button');
  cancel.type = 'button'; cancel.className = 'search-cancel'; cancel.textContent = 'Cancel';
  form.append(cancel);
  const setSearch = open => root.classList.toggle('search-open', open);
  cancel.addEventListener('click', () => {
    setSearch(false);
    const clear = form.querySelector('.search-clear');
    if (clear && !clear.hidden) clear.click(); else input.value = '';
    searchLink.focus();
  });
  const openSearch = () => { setSearch(true); scrollTo(0, 0); input.focus(); };
  searchLink.addEventListener('click', event => {
    if (event.button || event.metaKey || event.ctrlKey || event.shiftKey || event.altKey) return;
    event.preventDefault(); openSearch();
  });
  window.addEventListener('popstate', () => setTimeout(() => setSearch(!!input.value), 0));
  if (input.value || location.hash === '#search') { setSearch(true); if (!input.value) input.focus(); }
});

// Where items open is remembered on this device. The safe view stays the default.
(() => {
  const key = 'nightfeed.open-in.v1';
  let openIn = 'safe';
  try { if (localStorage.getItem(key) === 'browser') openIn = 'browser'; } catch (_) { /* Keep the default. */ }
  document.addEventListener('DOMContentLoaded', () => document.querySelectorAll('[data-open-in]').forEach(select => {
    select.value = openIn;
    select.addEventListener('change', () => {
      openIn = select.value === 'browser' ? 'browser' : 'safe';
      try { localStorage.setItem(key, openIn); } catch (_) { /* Remains usable in memory. */ }
    });
  }));
  // Runs before the page's own link handlers, so they see the address that will open.
  const redirect = event => {
    const link = openIn === 'browser' && event.target.closest?.('[data-topic-id] .topic-link');
    const original = link && link.closest('[data-topic-id]').querySelector('.topic-original');
    if (original) { link.href = original.href; link.target = '_blank'; link.rel = 'noreferrer'; }
  };
  ['click', 'auxclick', 'contextmenu'].forEach(type => window.addEventListener(type, redirect, true));
})();

// Alerts can be started from a search and stopped from the same place, or from Settings.
document.addEventListener('click', async event => {
  const button = event.target.closest('[data-alert-query], [data-alert-stop]');
  if (!button || button.disabled) return;
  const post = async (path, body) => {
    const response = await fetch(path, {method: 'POST', headers: {'Content-Type': 'application/json'}, body: JSON.stringify(body)});
    const result = await response.json();
    if (!response.ok) throw new Error(result.error || 'That didn’t work. Try again.');
    return result;
  };
  const query = button.dataset.alertQuery, row = button.closest('[data-alert-row]');
  button.disabled = true;
  try {
    if (query !== undefined) {
      let device = '';
      try { device = localStorage.getItem('nightfeed.push.device') || ''; } catch (_) { /* Push is optional. */ }
      const options = await post('/api/tasks/options', {device_token: device});
      const channels = options.push_available ? ['nightfeed', 'push'] : ['nightfeed'];
      const saved = await post('/api/tasks', {device_token: device, config: {name: query.slice(0, 120), terms: [query], feed_ids: [], mode: 'every', match_mode: 'flexible', fields: 'title', channels, expires_at: null}});
      delete button.dataset.alertQuery; button.dataset.alertStop = saved.task_id; button.dataset.alertName = query;
      button.textContent = 'Stop alert';
      window.showRefreshToast(options.push_available ? `Alert on for “${query}”.` : `Alert on for “${query}”. It shows up in Notifications.`);
    } else {
      await post(`/api/tasks/${button.dataset.alertStop}`, {action: 'archive'});
      if (row) row.remove();
      else { delete button.dataset.alertStop; button.dataset.alertQuery = document.querySelector('.nav-search [name=q]').value.trim(); button.textContent = 'Alert me about new matches'; }
      window.showRefreshToast('Alert stopped.');
    }
  } catch (error) { window.showRefreshToast(error.message, 'error'); }
  finally { button.disabled = false; }
});

// Links from help and the assistant can point inside a folded part of a page.
(() => {
  const reveal = () => {
    const target = location.hash.length > 1 && document.getElementById(decodeURIComponent(location.hash.slice(1)));
    if (!target) return;
    for (let fold = target.closest('.settings-fold'); fold; fold = fold.parentElement.closest('.settings-fold')) fold.open = true;
    if (target.closest('.settings-fold')) target.scrollIntoView({block: 'center'});
  };
  document.addEventListener('DOMContentLoaded', reveal);
  window.addEventListener('hashchange', reveal);
})();
