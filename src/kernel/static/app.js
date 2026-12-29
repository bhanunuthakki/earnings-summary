/* The reader's runtime: the searchable select and the read request (kit), then the page shell.
   kernel.reader serves it with the risk page's own script after it. */

/* ==== Kit ==== */
(function () {
  'use strict';
  if (window.KSelect && window.KSelect.version === '1') return;

  const states = new WeakMap();
  let openState = null;
  let optionSequence = 0;

  function isEditable(target) {
    return target instanceof Element && Boolean(target.closest(
      'input, textarea, [contenteditable="true"], [contenteditable=""]'
    ));
  }

  function optionLabel(option) {
    return String(option.label || option.textContent || '').trim();
  }

  function searchableText(option) {
    return (optionLabel(option) + ' ' + String(option.dataset.searchAliases || ''))
      .trim().toLocaleLowerCase();
  }

  function selectedLabel(state) {
    const option = state.select.selectedOptions && state.select.selectedOptions[0];
    return option ? optionLabel(option) : String(state.select.dataset.placeholder || 'Choose');
  }

  function announce(state, message) {
    state.live.textContent = '';
    window.requestAnimationFrame(function () { state.live.textContent = message; });
  }

  function visibleOptions(state) {
    return state.options.filter(function (entry) { return !entry.node.hidden; });
  }

  function setActive(state, index) {
    const visible = visibleOptions(state);
    if (!visible.length) {
      state.activeIndex = -1;
      state.trigger.removeAttribute('aria-activedescendant');
      return;
    }
    const bounded = ((index % visible.length) + visible.length) % visible.length;
    state.options.forEach(function (entry) { entry.node.dataset.active = 'false'; });
    visible[bounded].node.dataset.active = 'true';
    visible[bounded].node.scrollIntoView({ block: 'nearest' });
    state.activeIndex = bounded;
    state.trigger.setAttribute('aria-activedescendant', visible[bounded].node.id);
  }

  function render(state) {
    const query = state.query.trim().toLocaleLowerCase();
    let matches = 0;
    state.options.forEach(function (entry) {
      const matchesQuery = !query || searchableText(entry.option).includes(query);
      entry.node.hidden = !matchesQuery;
      entry.node.dataset.active = 'false';
      entry.node.setAttribute(
        'aria-selected',
        entry.option.selected ? 'true' : 'false'
      );
      if (matchesQuery) matches += 1;
    });
    state.empty.hidden = matches !== 0;
    state.triggerLabel.textContent = state.query || selectedLabel(state);
    state.trigger.setAttribute(
      'aria-label',
      state.query ? state.name + ' search: ' + state.query : state.name + ': ' + selectedLabel(state)
    );
    state.activeIndex = -1;
    state.trigger.removeAttribute('aria-activedescendant');
    if (state.open) announce(state, matches ? matches + ' options' : 'No matching options');
  }

  function rebuild(state) {
    state.options = [];
    state.menu.replaceChildren();
    Array.from(state.select.options).forEach(function (option) {
      const node = document.createElement('li');
      const label = document.createElement('span');
      node.id = 'k-select-option-' + (++optionSequence);
      node.className = 'k-select-option';
      node.setAttribute('role', 'option');
      node.setAttribute('aria-disabled', option.disabled ? 'true' : 'false');
      label.textContent = optionLabel(option);
      node.append(label);
      const rawCount = String(option.dataset.count || '').trim();
      if (rawCount) {
        const count = document.createElement('span');
        count.className = 'k-select-option-count';
        count.textContent = rawCount;
        node.append(count);
      }
      node.addEventListener('pointerdown', function (event) { event.preventDefault(); });
      node.addEventListener('click', function () {
        if (option.disabled) return;
        commit(state, option);
      });
      state.menu.append(node);
      state.options.push({ option: option, node: node });
    });
    state.menu.append(state.empty);
    render(state);
  }

  function close(state, options) {
    if (!state || !state.open) return;
    const restoreFocus = Boolean(options && options.restoreFocus);
    state.open = false;
    state.query = '';
    state.menu.hidden = true;
    state.trigger.setAttribute('aria-expanded', 'false');
    state.trigger.removeAttribute('aria-activedescendant');
    render(state);
    if (openState === state) openState = null;
    if (restoreFocus) state.trigger.focus();
  }

  function open(state, query) {
    if (state.select.disabled) return;
    if (openState && openState !== state) close(openState);
    state.open = true;
    state.query = query || '';
    state.menu.hidden = false;
    state.trigger.setAttribute('aria-expanded', 'true');
    openState = state;
    render(state);
  }

  function commit(state, option) {
    if (!option || option.disabled) return;
    state.select.value = option.value;
    state.select.dispatchEvent(new Event('input', { bubbles: true }));
    state.select.dispatchEvent(new Event('change', { bubbles: true }));
    close(state, { restoreFocus: true });
  }

  function handleKey(state, event) {
    const printable = event.key.length === 1 && /^[a-z0-9.\- ]$/i.test(event.key);
    if (event.key === 'Escape' && state.open) {
      event.preventDefault();
      close(state, { restoreFocus: true });
      return;
    }
    if ((event.key === 'ArrowDown' || event.key === 'ArrowUp') && state.open) {
      event.preventDefault();
      setActive(state, state.activeIndex + (event.key === 'ArrowDown' ? 1 : -1));
      return;
    }
    if ((event.key === 'Enter' || (event.key === ' ' && !state.query)) && state.open) {
      const options = visibleOptions(state);
      const active = state.activeIndex >= 0 ? options[state.activeIndex] : options[0];
      if (active) {
        event.preventDefault();
        commit(state, active.option);
      }
      return;
    }
    if (event.key === 'Backspace' && state.open) {
      event.preventDefault();
      state.query = state.query.slice(0, -1);
      render(state);
      return;
    }
    if (printable) {
      event.preventDefault();
      if (!state.open) open(state, event.key);
      else {
        state.query += event.key;
        render(state);
      }
    }
  }

  function controlName(select) {
    const label = select.labels && select.labels[0]
      ? String(select.labels[0].textContent || '').trim() : '';
    return String(select.getAttribute('aria-label') || select.title || label || select.name || 'Choose');
  }

  function enhance(select) {
    if (!(select instanceof HTMLSelectElement) || select.multiple || states.has(select)) return;
    const shell = document.createElement('span');
    const trigger = document.createElement('button');
    const triggerLabel = document.createElement('span');
    const menu = document.createElement('ul');
    const empty = document.createElement('li');
    const live = document.createElement('span');
    const name = controlName(select);
    const copiedClasses = Array.from(select.classList).join(' ');

    shell.className = ('k-select-shell ' + copiedClasses).trim();
    shell.dataset.kSelectShell = 'true';
    trigger.type = 'button';
    trigger.className = 'k-select-trigger';
    trigger.setAttribute('role', 'combobox');
    trigger.setAttribute('aria-haspopup', 'listbox');
    trigger.setAttribute('aria-expanded', 'false');
    trigger.disabled = select.disabled;
    triggerLabel.className = 'k-select-trigger-label';
    trigger.append(triggerLabel);
    menu.className = 'k-select-menu';
    menu.setAttribute('role', 'listbox');
    menu.hidden = true;
    empty.className = 'k-select-empty';
    empty.textContent = 'No matching options';
    empty.hidden = true;
    live.className = 'k-select-live';
    live.setAttribute('role', 'status');
    live.setAttribute('aria-live', 'polite');
    menu.id = 'k-select-list-' + (++optionSequence);
    trigger.setAttribute('aria-controls', menu.id);

    select.parentNode.insertBefore(shell, select);
    shell.append(select, trigger, menu, live);
    select.classList.add('k-select-native');
    select.tabIndex = -1;
    select.setAttribute('aria-hidden', 'true');

    const state = {
      select: select, shell: shell, trigger: trigger, triggerLabel: triggerLabel,
      menu: menu, empty: empty, live: live, name: name, options: [], query: '',
      activeIndex: -1, open: false, optionObserver: null
    };
    states.set(select, state);
    trigger.addEventListener('click', function () {
      if (state.open) close(state, { restoreFocus: true });
      else open(state);
    });
    trigger.addEventListener('keydown', function (event) { handleKey(state, event); });
    Array.from(select.labels || []).forEach(function (label) {
      label.addEventListener('click', function (event) {
        if (state.shell.contains(event.target)) return;
        event.preventDefault();
        state.trigger.focus();
        open(state);
      });
    });
    select.addEventListener('input', function () { render(state); });
    select.addEventListener('change', function () { render(state); });
    state.optionObserver = new MutationObserver(function () { rebuild(state); });
    state.optionObserver.observe(select, {
      childList: true, subtree: true, attributes: true,
      attributeFilter: ['disabled', 'label', 'selected', 'data-count', 'data-search-aliases']
    });
    rebuild(state);
  }

  function enhanceAll(root) {
    if (root instanceof HTMLSelectElement) enhance(root);
    if (!(root instanceof Element || root instanceof Document)) return;
    root.querySelectorAll('select:not([multiple])').forEach(enhance);
  }

  function sync(select) {
    const state = states.get(select);
    if (!state) {
      enhance(select);
      return;
    }
    state.trigger.disabled = select.disabled;
    rebuild(state);
  }

  document.addEventListener('click', function (event) {
    if (openState && !openState.shell.contains(event.target)) close(openState);
  });

  document.addEventListener('keydown', function (event) {
    if (event.defaultPrevented || event.metaKey || event.ctrlKey || event.altKey) return;
    if (openState) {
      if (!isEditable(event.target)) handleKey(openState, event);
      return;
    }
    const printable = event.key.length === 1 && /^[a-z0-9.\-]$/i.test(event.key);
    if (!printable || isEditable(event.target)) return;
    const selected = document.activeElement instanceof HTMLElement
      ? document.activeElement.closest('.k-select-shell') : null;
    const select = selected ? selected.querySelector('select:not([multiple])')
      : document.querySelector('select[data-k-select-default="true"]');
    const state = select ? states.get(select) : null;
    if (!state) return;
    event.preventDefault();
    open(state, event.key);
    state.trigger.focus();
  });

  const documentObserver = new MutationObserver(function (records) {
    records.forEach(function (record) {
      record.addedNodes.forEach(function (node) { enhanceAll(node); });
    });
  });

  function start() {
    enhanceAll(document);
    documentObserver.observe(document.documentElement, { childList: true, subtree: true });
  }

  window.KSelect = { version: '1', enhanceAll: enhanceAll, sync: sync };
  if (document.readyState === 'loading') document.addEventListener('DOMContentLoaded', start);
  else start();
}());

/* Bounded UI reads */
(function () {
  'use strict';
  if (window.uiFetch) return;
  window.uiFetch = async function (input, options) {
    const settings = Object.assign({}, options || {});
    const timeoutMs = settings.timeoutMs == null ? 15000 : settings.timeoutMs;
    const allowStatuses = settings.allowStatuses || [];
    delete settings.timeoutMs;
    delete settings.allowStatuses;
    const url = new URL(typeof input === 'string' || input instanceof URL ? input : input.url, window.location.href);
    const method = String(settings.method || (input && input.method) || 'GET').toUpperCase();
    const accepts = new Headers(settings.headers || (input && input.headers) || {}).get('Accept') || '';
    // Writes and event streams keep their existing idempotency and lifecycle owners.
    if (method !== 'GET' || url.origin !== window.location.origin || accepts.includes('text/event-stream')) {
      return fetch(input, settings);
    }
    const controller = new AbortController();
    const parent = settings.signal || (input && input.signal);
    const cancel = function () { controller.abort(parent.reason); };
    if (parent && parent.aborted) throw parent.reason || new DOMException('Read cancelled', 'AbortError');
    if (parent) parent.addEventListener('abort', cancel, { once: true });
    const started = performance.now();
    let outcome = 'failed';
    let status = 0;
    const timer = window.setTimeout(function () {
      controller.abort(new DOMException('Read timed out', 'TimeoutError'));
    }, timeoutMs);
    try {
      let response = await fetch(input, Object.assign(settings, { signal: controller.signal }));
      // The panel cache answers "busy" while another request builds this view.
      // That is a loading state, so wait for the build inside this read's deadline.
      for (let busyReads = 0; response.status === 503 && response.headers.get('X-Panel-Cache') === 'busy' && busyReads < 4; busyReads += 1) {
        const waitMs = Math.min(Number(response.headers.get('Retry-After')) || 1, 5) * 1000;
        if (response.body) await response.body.cancel();
        await new Promise(function (resolve, reject) {
          const wait = window.setTimeout(resolve, waitMs);
          controller.signal.addEventListener('abort', function () {
            window.clearTimeout(wait);
            reject(controller.signal.reason);
          }, { once: true });
        });
        response = await fetch(input, settings);
      }
      status = response.status;
      if (!response.ok && status !== 304 && !allowStatuses.includes(status)) {
        const error = new Error('View unavailable (HTTP ' + status + ')');
        error.status = status;
        error.retryAfter = response.headers.get('Retry-After');
        throw error;
      }
      if ((response.headers.get('Content-Type') || '').includes('text/event-stream')) {
        if (response.body) await response.body.cancel();
        throw new Error('Streaming reads require Accept: text/event-stream');
      }
      // Keep the deadline until the body completes, including stalled streaming bodies.
      const body = await response.arrayBuffer();
      const headers = new Headers(response.headers);
      headers.delete('Content-Encoding');
      headers.delete('Content-Length');
      outcome = 'complete';
      const buffered = new Response([204, 205, 304].includes(status) ? null : body, {
        status: status, statusText: response.statusText, headers: headers
      });
      Object.defineProperties(buffered, {
        url: { value: response.url }, redirected: { value: response.redirected }, type: { value: response.type }
      });
      return buffered;
    } catch (error) {
      if (controller.signal.aborted) {
        outcome = controller.signal.reason && controller.signal.reason.name === 'TimeoutError' ? 'timeout' : 'cancelled';
        throw controller.signal.reason;
      }
      throw error;
    } finally {
      window.clearTimeout(timer);
      if (parent) parent.removeEventListener('abort', cancel);
      // Local diagnostics contain neither URLs nor source/financial payloads.
      document.dispatchEvent(new CustomEvent('ui-read-measure', { detail: {
        duration_ms: Math.round(performance.now() - started), status: status, outcome: outcome
      } }));
    }
  };
}());

/* ==== Shell ==== */
(() => {
  'use strict';
  const $ = (q, from = document) => from.querySelector(q);
  const $$ = (q, from = document) => [...from.querySelectorAll(q)];
  const root = document.documentElement, body = document.body;
  const el = (tag, cls, ...kids) => {
    const node = document.createElement(tag);
    if (cls) node.className = cls;
    node.append(...kids);
    return node;
  };

  /* Theme: the choice is kept on this device. */
  const theme = $('.theme');
  const nameTheme = () => {
    const next = root.dataset.theme === 'dark' ? 'Light' : 'Dark';
    theme.textContent = next;
    theme.setAttribute('aria-label', `Use the ${next.toLowerCase()} theme`);
  };
  if (theme) {
    nameTheme();
    theme.addEventListener('click', () => {
      root.dataset.theme = root.dataset.theme === 'dark' ? 'light' : 'dark';
      try { localStorage.setItem('counterread-theme', root.dataset.theme); } catch {}
      nameTheme();
    });
  }

  /* Rail: icons alone, or icons with their names. The choice is kept on this device. */
  const rail = $('.rail-tog');
  if (rail) {
    const name = () => {
      const small = root.classList.contains('rail-min');
      rail.setAttribute('aria-expanded', String(!small));
      rail.setAttribute('aria-label', small ? 'Show the menu names' : 'Collapse the menu');
      rail.title = rail.getAttribute('aria-label');
    };
    name();
    rail.addEventListener('click', () => {
      const small = document.documentElement.classList.toggle('rail-min');
      try { localStorage.setItem('counterread-rail', small ? 'min' : 'full'); } catch {}
      name();
    });
  }

  /* Company jump */
  const jump = $('select.jump');
  if (jump) jump.addEventListener('change', () => {
    if (jump.value) location.href = '/c/' + encodeURIComponent(jump.value);
  });

  /* Copy buttons */
  async function copy(text) {
    try { await navigator.clipboard.writeText(text); return true; } catch {}
    const area = el('textarea');
    area.value = text;
    body.append(area);
    area.select();
    let done = false;
    try { done = document.execCommand('copy'); } catch {}
    area.remove();
    return done;
  }
  async function copied(button) {
    const label = button.dataset.label || (button.dataset.label = button.textContent);
    button.textContent = await copy(button.dataset.copy) ? 'Copied' : 'Copy failed';
    setTimeout(() => { button.textContent = label; }, 1600);
  }

  /* The one side panel: a source, a rule verdict, an automation or an issue. */
  const panel = $('#side-panel'), shell = $('.report-shell');
  const onSource = location.pathname.startsWith('/s/');
  let shown = '', opener = null;
  function kept(id) {
    const held = id && document.getElementById(id);
    return held instanceof HTMLTemplateElement ? held : null;
  }
  const ruleOf = (href) => href.includes('#t-') ? kept('panel-rule-' + href.split('#t-')[1]) : null;
  const opens = (href) => (href.startsWith('/s/') && !onSource) || Boolean(ruleOf(href));
  const cites = shell
    ? [...new Set($$('.report-main a.k-fn').map((a) => a.getAttribute('href')))].filter(opens) : [];

  /* Opening the panel narrows the column: keep the line being read where it was. */
  function hold(node, change) {
    const before = node && node.isConnected ? node.getBoundingClientRect().top : null;
    change();
    if (before !== null) {
      scrollTo({ top: scrollY + node.getBoundingClientRect().top - before, behavior: 'instant' });
    }
  }
  /* A bottom sheet, or a new line break, can cover the line that was pressed. */
  function reveal(node) {
    const at = node.getBoundingClientRect();
    const floor = panel.offsetWidth >= innerWidth ? panel.getBoundingClientRect().top : innerHeight;
    if (at.width && (at.top < 110 || at.bottom > floor - 20)) {
      scrollTo({ top: scrollY + at.top - floor * 0.4, behavior: 'instant' });
    }
  }
  function close() {
    if (!panel || panel.hidden) return;
    const from = opener;
    hold(from, () => {
      panel.hidden = true;
      body.classList.remove('panel-open');
      if (shell) shell.classList.remove('panel-open');
    });
    $$('.on').forEach((n) => { n.classList.remove('on'); n.removeAttribute('aria-current'); });
    if (from && from.isConnected) from.focus({ preventScroll: true });
    shown = '';
    opener = null;
  }
  function draw(kicker, title, ...parts) {
    const shut = el('button', 'panel-close', '\u00d7');
    shut.type = 'button';
    shut.setAttribute('aria-label', 'Close');
    const head = el('div', 'panel-head', el('div', '', el('div', 'sub', kicker), el('h2', '', title)), shut);
    const at = cites.indexOf(shown);
    if (at >= 0) {
      const step = (label, to) => {
        const b = el('button', 'k-btn k-btn-quiet k-btn-sm', label);
        b.type = 'button';
        b.disabled = !cites[to];
        b.addEventListener('click', () => {
          const next = $$('.report-main a.k-fn').find((a) => a.getAttribute('href') === cites[to]);
          open(cites[to], next);
          next.scrollIntoView({ block: 'center' });
        });
        return b;
      };
      parts.unshift(el('div', 'panel-nav', step('← Previous', at - 1),
        el('span', 'sub', `${at + 1} of ${cites.length}`), step('Next →', at + 1)));
    }
    panel.replaceChildren(head, ...parts);
    panel.scrollTop = 0;
  }

  function open(key, from) {
    hold(from, () => {
      panel.hidden = false;
      body.classList.add('panel-open');
      if (shell) shell.classList.add('panel-open');
    });
    if (from && !panel.contains(from)) {
      opener = from;
      reveal(from);
    }
    shown = key;
    $$('.on').forEach((n) => { n.classList.remove('on'); n.removeAttribute('aria-current'); });
    $$('a.k-fn, [data-panel]').forEach((n) => {
      if ((n.dataset.panel || n.getAttribute('href')) !== key) return;
      n.classList.add('on');
      n.setAttribute('aria-current', 'true');
    });
    const held = kept(key) || ruleOf(key);
    if (held) draw(held.dataset.kicker || '', held.dataset.title || '', held.content.cloneNode(true));
    else source(key);
    panel.focus({ preventScroll: true });
  }
  async function source(href) {
    const full = el('a', 'k-btn k-btn-quiet k-btn-sm', 'Open the full source page');
    full.href = href;
    full.dataset.full = '1';
    draw('Source', 'Loading…', el('p', '', full));
    try {
      const answer = await window.uiFetch(href, { headers: { Accept: 'text/html' } });
      const doc = new DOMParser().parseFromString(await answer.text(), 'text/html');
      const found = $('.k-doc', doc);
      if (shown !== href) return;                     /* another source was opened meanwhile */
      const title = $('h1', found), kicker = $('.k-label-mark', found);
      const words = [kicker ? kicker.textContent : 'Source', title ? title.textContent : ''];
      $$('.k-doc-mast, script, style, [data-audit-only]', found).forEach((n) => n.remove());
      draw(words[0], words[1], ...found.childNodes, el('p', '', full));
    } catch {
      if (shown === href) draw('Source', 'This source could not be loaded here', el('p', '', full));
    }
  }

  document.addEventListener('click', (e) => {
    if (e.defaultPrevented || e.button || e.metaKey || e.ctrlKey || e.shiftKey || e.altKey) return;
    if (!(e.target instanceof Element)) return;
    const button = e.target.closest('[data-copy]');
    if (button) { copied(button); return; }
    const cancel = e.target.closest('[data-arm-cancel]');
    if (cancel) { cancel.closest('.arm').hidden = true; return; }
    if (e.target.closest('.panel-close, .rail-expand')) { close(); return; }
    const link = e.target.closest('a[href]');
    if (link) {
      const href = link.getAttribute('href');
      if (!panel || link.dataset.full || !opens(href)) return;
      e.preventDefault();
      if (shown === href) close(); else open(href, link);
      return;
    }
    const row = e.target.closest('[data-panel], [data-href]');
    if (!row || (String(getSelection()) && !e.target.closest('button'))) return;
    const control = e.target.closest('button:not(.row), input, select, textarea, form, label, summary');
    if (control && control !== row) return;
    if (row.dataset.href) {
      /* its own link keeps its new tab, or its place in the side panel */
      const own = $$('a[href]', row).find((a) => a.getAttribute('href') === row.dataset.href);
      if (own) own.click(); else location.href = row.dataset.href;
    } else if (shown === row.dataset.panel) close();
    else open(row.dataset.panel, $('button.row', row) || row);
  });
  document.addEventListener('keydown', (e) => {
    if (e.key === 'Escape' && !e.defaultPrevented) close();
  });

  /* A form with a warning asks again: the first press shows it, the second press posts. */
  document.addEventListener('submit', (e) => {
    const warning = $('.arm[hidden]', e.target);
    if (!warning) return;
    e.preventDefault();
    warning.hidden = false;
  });

  /* Sortable tables: ascending, descending, then the order they came in. The column a table
     comes sorted by has no third state. Numbers sort as numbers, below zero too. */
  $$('table[data-sort]').forEach((table) => {
    const rows = [...table.tBodies[0].rows], heads = [...table.tHead.rows[0].cells];
    const home = heads.map((th) => th.getAttribute('aria-sort'));
    const key = (row, i) => {
      const v = row.cells[i].dataset.v ?? row.cells[i].textContent.trim();
      return v === '—' ? '' : v;
    };
    const compare = (a, c, sign) => {
      if (!a || !c) return !a - !c;                 /* an absent value stays last, both ways */
      const x = Number(a), y = Number(c);
      return sign * (Number.isFinite(x) && Number.isFinite(y)
        ? x - y : a.localeCompare(c, 'en', { numeric: true }));
    };
    heads.forEach((th, i) => {
      const b = $('button.th', th);
      if (!b) return;
      b.addEventListener('click', () => {
        const now = th.getAttribute('aria-sort');
        const next = { none: 'ascending', ascending: 'descending',
          descending: home[i] === 'none' ? 'none' : 'ascending' }[now];
        heads.forEach((h, n) => {
          if (home[n]) h.setAttribute('aria-sort', next === 'none' ? home[n] : 'none');
        });
        th.setAttribute('aria-sort', next);
        const sign = next === 'descending' ? -1 : 1;
        table.tBodies[0].append(...(next === 'none' ? rows
          : [...rows].sort((x, y) => compare(key(x, i), key(y, i), sign))));
      });
    });
  });

  /* Table filters: a pill picks a tag, a search box takes words. A row shows when it has both. */
  const picked = {}, typed = {};
  function sift(name) {
    const tag = picked[name] || 'all';
    const words = (typed[name] || '').toLowerCase().split(/\s+/).filter(Boolean);
    $$('table[data-filter-table]').filter((t) => t.dataset.filterTable === name).forEach((table) => {
      let left = 0;
      [...table.tBodies[0].rows].forEach((row) => {
        const text = (row.dataset.words || row.textContent).toLowerCase();
        const on = (tag === 'all' || (row.dataset.tags || '').split(' ').includes(tag))
          && words.every((w) => text.includes(w));
        row.hidden = !on;
        left += on;
      });
      const none = table.parentElement.nextElementSibling;
      if (none && none.matches('[data-filter-empty]')) none.hidden = left > 0;
    });
    $$('[data-filter-group]').filter((g) => g.dataset.filterGroup === name).forEach((group) => {
      $$('[data-filter]', group).forEach((b) => b.setAttribute('aria-pressed', String(b.dataset.filter === tag)));
    });
    $$('[data-filter-trigger]').filter((t) => t.dataset.filterFor === name).forEach((tile) => {
      tile.setAttribute('aria-pressed', String(tile.dataset.filterTrigger === tag));
    });
  }
  $$('[data-filter-group]').forEach((group) => $$('[data-filter]', group).forEach((b) => {
    b.addEventListener('click', () => { picked[group.dataset.filterGroup] = b.dataset.filter; sift(group.dataset.filterGroup); });
  }));
  $$('[data-table-search]').forEach((box) => box.addEventListener('input', () => {
    typed[box.dataset.tableSearch] = box.value;
    sift(box.dataset.tableSearch);
  }));
  $$('[data-filter-trigger]').forEach((tile) => {
    const press = () => {
      const name = tile.dataset.filterFor, tag = tile.dataset.filterTrigger;
      picked[name] = picked[name] === tag ? 'all' : tag;
      sift(name);
    };
    tile.addEventListener('click', press);
    tile.addEventListener('keydown', (e) => {
      if (e.key === 'Enter' || e.key === ' ') { e.preventDefault(); press(); }
    });
  });

  /* Tabs: a click, the arrow keys or the page's hash picks one. */
  $$('[role="tablist"]').forEach((list) => {
    const tabs = $$('[role="tab"]', list);
    const show = (tab) => tabs.forEach((t) => {
      t.setAttribute('aria-selected', String(t === tab));
      t.tabIndex = t === tab ? 0 : -1;
      $$('[data-tab-panel]').forEach((p) => { if (p.dataset.tabPanel === t.dataset.tab) p.hidden = t !== tab; });
    });
    tabs.forEach((t, i) => {
      t.addEventListener('click', () => show(t));
      t.addEventListener('keydown', (e) => {
        const step = { ArrowRight: 1, ArrowLeft: -1 }[e.key];
        if (!step) return;
        e.preventDefault();
        const next = tabs[(i + step + tabs.length) % tabs.length];
        show(next);
        next.focus();
      });
    });
    const named = () => { const t = tabs.find((x) => '#' + x.dataset.tab === location.hash); if (t) show(t); };
    named();
    addEventListener('hashchange', named);
  });

  /* A link to a folded or hidden place opens it first. A section's own drawer opens only when the
     section is marked data-unfold: the section bar must leave the other drawers closed. */
  const target = () => {
    let id = location.hash.slice(1);
    try { id = decodeURIComponent(id); } catch {}   /* a stray % is no escape */
    return id && document.getElementById(id);
  };
  const arrive = () => {
    const spot = target();
    if (!spot) return;
    const own = spot.matches('[data-unfold]') ? $(':scope > details', spot) : null;
    const folds = [spot.closest('details'), own].filter((d) => d && !d.open);
    folds.forEach((d) => { d.open = true; });
    if (folds.length || spot.matches('[data-tab-panel]')) spot.scrollIntoView({ behavior: 'instant' });
  };
  arrive();
  addEventListener('hashchange', arrive);

  /* Section bar: the last section whose top has passed under the bar is the current one. */
  const bar = $('.secbar'), marks = $$('.secbar a[href^="#"]');
  if (bar && marks.length) {
    let due = 0;
    const mark = () => {
      due = 0;
      const line = bar.getBoundingClientRect().bottom + 40;
      const ended = scrollY > 0 && innerHeight + scrollY >= root.scrollHeight - 2;
      const passed = marks.filter((a) => {
        const spot = document.getElementById(a.hash.slice(1));
        return spot && spot.getBoundingClientRect().top <= line;
      });
      const now = ended ? marks[marks.length - 1] : passed.pop() || marks[0];
      marks.forEach((a) => {
        if (a !== now) a.removeAttribute('aria-current');
        else if (!a.hasAttribute('aria-current')) {
          a.setAttribute('aria-current', 'location');
          if (bar.scrollWidth > bar.clientWidth) bar.scrollTo({ left: a.offsetLeft - 14 });
        }
      });
    };
    addEventListener('scroll', () => { due = due || requestAnimationFrame(mark); }, { passive: true });
    mark();
  }

  /* Reading spine: a section is active while it crosses a line 28% down the window. */
  const spots = $$('[data-spy]');
  if (shell && spots.length) {
    const links = $$('.spine-item, .spine-sub a, .rail-tick'), crossing = new Set();
    const last = spots.filter((s) => s.matches('.rep-sec')).pop() || spots[spots.length - 1];
    let held = 0, atEnd = false;
    const mark = (ids) => links.forEach((a) => {
      const on = ids.includes(a.getAttribute('href').slice(1));
      const strip = a.closest('.spine-nav');
      if (on && !a.classList.contains('active') && strip && innerWidth <= 760) {
        strip.scrollTo({ left: a.offsetLeft - 14 });
      }
      a.classList.toggle('active', on);
      if (on) a.setAttribute('aria-current', 'location'); else a.removeAttribute('aria-current');
    });
    const spy = () => {
      if (held) return;
      const ids = atEnd ? [last.dataset.spy]
        : spots.filter((s) => crossing.has(s)).map((s) => s.dataset.spy);
      mark(ids.length ? ids : [spots[0].dataset.spy]);
    };
    const line = new IntersectionObserver((seen) => {
      seen.forEach((x) => { if (x.isIntersecting) crossing.add(x.target); else crossing.delete(x.target); });
      spy();
    }, { rootMargin: '-28% 0px -71.9% 0px' });
    spots.forEach((s) => line.observe(s));
    new IntersectionObserver(([x]) => { atEnd = x.isIntersecting && scrollY > 0; spy(); })
      .observe($('.end-mark'));
    links.forEach((a) => a.addEventListener('click', () => {
      /* keep the chosen link active while the page moves to it */
      const spot = document.getElementById(a.getAttribute('href').slice(1)).closest('[data-spy]');
      const parent = spot.parentElement.closest('[data-spy]');
      mark([spot, parent].filter(Boolean).map((s) => s.dataset.spy));
      clearTimeout(held);
      held = setTimeout(() => { held = 0; }, 1200);
    }));
  }

  /* Browser DCF workspace: compact/full columns and clickable row side-panel popout. */
  $$('[data-dcf-ws]').forEach((ws) => {
    const side = $('[data-dcf-side]', ws);
    const title = $('[data-dcf-side-title]', ws);
    const bodyBox = $('[data-dcf-side-body]', ws);
    const tog = $('[data-dcf-toggle-cols]', ws);
    const expand = $('[data-dcf-expand]', ws);
    const shut = $('[data-dcf-close]', ws);
    if (tog) {
      tog.addEventListener('click', () => {
        const showAll = tog.dataset.all !== '1';
        tog.dataset.all = showAll ? '1' : '0';
        tog.textContent = showAll ? 'Compact view' : 'Show all 5Y hist + 10Y forecast';
        $$('[data-dcf-extra]', ws).forEach((cell) => { cell.hidden = !showAll; });
      });
    }
    if (expand && side) {
      expand.addEventListener('click', () => {
        const wide = side.classList.toggle('expanded');
        expand.textContent = wide ? 'Standard width' : 'Split 50/50';
      });
    }
    if (shut && side) {
      shut.addEventListener('click', () => {
        side.hidden = true;
        side.classList.remove('expanded');
        $$('tr.dcf-row.on', ws).forEach((r) => r.classList.remove('on'));
      });
    }
    $$('tr[data-dcf-row]', ws).forEach((row) => {
      row.addEventListener('click', () => {
        if (!side || !title || !bodyBox) return;
        const key = row.dataset.dcfRow;
        const tpl = document.getElementById('dcf-tpl-' + key);
        if (!(tpl instanceof HTMLTemplateElement)) return;
        $$('tr.dcf-row.on', ws).forEach((r) => r.classList.remove('on'));
        row.classList.add('on');
        title.textContent = tpl.dataset.title || key;
        bodyBox.replaceChildren(tpl.content.cloneNode(true));
        side.hidden = false;
      });
    });
  });
})();
