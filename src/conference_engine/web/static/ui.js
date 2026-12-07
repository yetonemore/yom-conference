// Progressive enhancement for the session screen (cr09). Everything here is
// a refinement of a page that already works without it:
//   --bar-h   the sticky action bar's real height (buttons wrap at 320 px),
//             so scroll-padding and the spacer clear it exactly. The CSS
//             fallback is token math that covers a wrapped line.
//   read-full the clamp toggle is hidden when the take fits its clamp, so a
//             short answer carries no dead control. Without JS the toggle is
//             always shown and still expands via CSS :has().
// Re-runs after every htmx swap (#session-body is replaced wholesale) and on
// resize / font-size changes, which a ResizeObserver catches.

(function () {
  'use strict';

  var observer = null;

  function measureBar() {
    var bar = document.querySelector('.action-bar');
    if (bar) {
      document.documentElement.style.setProperty('--bar-h', bar.offsetHeight + 'px');
    }
  }

  function measureTakes() {
    var reads = document.querySelectorAll('.take-read');
    for (var i = 0; i < reads.length; i++) {
      var content = reads[i].querySelector('.take-content');
      var toggle = reads[i].querySelector('.take-read-toggle');
      var input = reads[i].querySelector('.take-expand');
      if (!content || !toggle || !input) continue;
      // An expanded take measures its full height, so overflow is only
      // meaningful while clamped; an expanded take always keeps its toggle.
      var overflows = content.scrollHeight > content.clientHeight + 1;
      toggle.hidden = !overflows && !input.checked;
    }
  }

  function refresh() {
    measureBar();
    measureTakes();
    applyLayout();
  }

  // Only (re)observe when the node set changes — observing inside the resize
  // callback would re-deliver initial notifications forever.
  function observe() {
    if (typeof ResizeObserver === 'undefined') return;
    if (observer) observer.disconnect();
    observer = new ResizeObserver(refresh);
    var bar = document.querySelector('.action-bar');
    if (bar) observer.observe(bar);
    var contents = document.querySelectorAll('.take-content');
    for (var i = 0; i < contents.length; i++) observer.observe(contents[i]);
  }

  // Expand/collapse changes the content box; re-measure so a collapsed short
  // take hides its toggle again. The Raw toggle swaps rendered markdown for
  // the escaped source, which changes height the same way.
  document.addEventListener('change', function (e) {
    if (e.target && e.target.classList &&
        (e.target.classList.contains('take-expand') ||
         e.target.classList.contains('take-raw-toggle'))) {
      measureTakes();
    }
  });

  // --- Slice B: copy buttons ------------------------------------------------
  // Document-delegated so the handler survives every htmx swap. The payload
  // rides in data-copy-text (HTML-escaped server-side; the DOM attribute is
  // the decoded original). Clipboard API first, execCommand fallback for
  // non-secure origins (LAN http) where navigator.clipboard is absent.
  function copyText(text) {
    if (navigator.clipboard && navigator.clipboard.writeText) {
      return navigator.clipboard.writeText(text).catch(function () {
        return legacyCopy(text);
      });
    }
    return legacyCopy(text);
  }

  function legacyCopy(text) {
    var ta = document.createElement('textarea');
    ta.value = text;
    ta.setAttribute('readonly', '');
    ta.style.position = 'fixed';
    ta.style.left = '-9999px';
    document.body.appendChild(ta);
    ta.select();
    var ok = false;
    try { ok = document.execCommand('copy'); } catch (err) { ok = false; }
    document.body.removeChild(ta);
    return ok ? Promise.resolve() : Promise.reject(new Error('copy failed'));
  }

  document.addEventListener('click', function (e) {
    var btn = e.target && e.target.closest ? e.target.closest('[data-copy-text]') : null;
    if (!btn) return;
    e.preventDefault();
    var text = btn.getAttribute('data-copy-text') || '';
    copyText(text).then(function () {
      if (btn.dataset.copyBusy) return;
      btn.dataset.copyBusy = '1';
      var original = btn.textContent;
      btn.classList.add('is-copied');
      btn.textContent = '✓ Copied';
      setTimeout(function () {
        btn.classList.remove('is-copied');
        btn.textContent = original;
        delete btn.dataset.copyBusy;
      }, 1500);
    }, function () {
      btn.classList.add('copy-failed');
      setTimeout(function () { btn.classList.remove('copy-failed'); }, 1500);
    });
  });

  // --- Slice B: Grid/Stack layout toggle ------------------------------------
  // Persisted per browser; CSS defaults to Grid on wide screens and a single
  // column everywhere else, so JS-off still gets a sane layout.
  var LAYOUT_KEY = 'cc-take-layout';

  function savedLayout() {
    try { return localStorage.getItem(LAYOUT_KEY) || 'grid'; }
    catch (err) { return 'grid'; }
  }

  function applyLayout() {
    var choice = savedLayout();
    var grids = document.querySelectorAll('.takes-grid');
    for (var i = 0; i < grids.length; i++) grids[i].setAttribute('data-layout', choice);
    var btns = document.querySelectorAll('[data-layout-choice]');
    for (var j = 0; j < btns.length; j++) {
      btns[j].setAttribute('aria-pressed',
        btns[j].getAttribute('data-layout-choice') === choice ? 'true' : 'false');
    }
  }

  document.addEventListener('click', function (e) {
    var btn = e.target && e.target.closest ? e.target.closest('[data-layout-choice]') : null;
    if (!btn) return;
    try { localStorage.setItem(LAYOUT_KEY, btn.getAttribute('data-layout-choice')); }
    catch (err) { /* private mode — layout still applies for this page view */ }
    applyLayout();
  });

  // --- Slice B: protect relay paste textarea during mixed provider+relay poll
  // When a provider seat is still running alongside an awaiting_relay seat,
  // #session-body polls GET .../live every 2s. Defer those polls while the
  // supervisor is focused in or has pasted text into any relay textarea.
  // Both htmx:beforeRequest and htmx:beforeOnLoad fire on the originating
  // element (e.target === #session-body for the 2s poll, <form> for form
  // submits) — unlike htmx:beforeSwap which fires on the swap target
  // (#session-body for every form). Requiring BOTH #session-body origin AND
  // GET .../live guarantees form POSTs (Submit Relay Take, Skip, Cancel,
  // Summarize, Wrap, Toggle anonymity) always swap cleanly (SB-05).
  // Slice C adds the chair relay textarea. The selectors stay separate exact
  // strings, one query each, so a probe that fakes only the round selector
  // still sees the round guard.
  var RELAY_SELECTORS = [
    '#session-body textarea[name="relay_content"]',
    '#session-body textarea[name="chair_relay_content"]',
  ];

  function relayInputBusy() {
    for (var s = 0; s < RELAY_SELECTORS.length; s++) {
      var areas = document.querySelectorAll(RELAY_SELECTORS[s]);
      for (var i = 0; i < areas.length; i++) {
        if (document.activeElement === areas[i]) return true;
        if (areas[i].value && areas[i].value.trim().length > 0) return true;
      }
    }
    return false;
  }

  function isLivePollEvent(e) {
    var detail = e && e.detail;
    if (!detail) return false;
    var cfg = detail.requestConfig;
    if (!cfg || String(cfg.verb || '').toLowerCase() !== 'get') return false;
    var path = (detail.pathInfo && detail.pathInfo.requestPath) || cfg.path || '';
    return /\/live(?:\?|$)/.test(path);
  }

  document.addEventListener('htmx:beforeRequest', function (e) {
    if (e.target && e.target.id === 'session-body' && isLivePollEvent(e) && relayInputBusy()) {
      e.preventDefault();
    }
  });

  document.addEventListener('htmx:beforeOnLoad', function (e) {
    if (e.target && e.target.id === 'session-body' && isLivePollEvent(e) && relayInputBusy()) {
      e.preventDefault();
    }
  });

  // htmx replaces #session-body wholesale; the new nodes need measuring and
  // observing. afterSwap fires on the target and bubbles to document.
  document.addEventListener('htmx:afterSwap', function () { refresh(); observe(); });
  window.addEventListener('resize', refresh);

  refresh();
  observe();
})();
