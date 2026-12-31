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

// Hand a feed's problem to the assistant as a normal message.
document.addEventListener('click', event => {
  const ask = event.target.closest('[data-assistant-ask]');
  const panel = document.querySelector('[data-assistant-panel]');
  const form = panel?.querySelector('[data-assistant-form]');
  if (!ask || !form) return;
  if (panel.hidden) document.querySelector('[data-assistant-toggle]').click();
  const input = form.querySelector('textarea');
  input.value = ask.dataset.assistantAsk;
  form.requestSubmit();
});
