// Apply the saved appearance before first paint (no flash of the wrong scheme,
// no layout jump when a theme changes the layout). Classic script on purpose:
// modules are deferred, and this has to run before the body is parsed.
//
// Two device keys, both written by appearance.js:
//   yom-appearance           the four controls (theme, scheme, font, density)
//   yom-appearance-resolved  what the chosen theme resolved to last time:
//                            root attributes, typed tokens, stylesheet href
// The resolved copy is what makes the boot instant — no fetch, no JSON from the
// bundle, no waiting for the module. If it is missing or unreadable, the markup
// defaults (all Classic) paint instead, and appearance.js corrects it.
//
// localStorage is not a trusted source: any page on the origin, an extension or
// a synced profile can write it (GRK finding 6 poisoned it with an onclick
// handler and an external stylesheet). So the cache is treated as input and
// validated before a single value reaches the document:
//   - only the four keys the loader writes (id, attrs, tokens, href);
//   - attributes only as data-ui-theme / data-scheme / data-density /
//     data-v-<slot>, with values from the catalogue allow-lists;
//   - tokens only as the names schema/theme-tokens.json publishes, with a value
//     of the right type and inside the right range;
//   - the stylesheet only as this bundle's own themes/<key>/theme.css, with a
//     key the bundled themes-index.json lists;
//   - written through DOM APIs only; no parsed markup, ever.
// Anything off drops the whole cache and boots Classic; appearance.js rewrites
// the cache from the validated bundle on the next apply. The same rules live in
// appearance.js for the YOM Gateway-synced prefs, and the validator is published as
// window.YOMThemeCache so the module and this script share one implementation.
//
// A tool makes the bundle ids known one of two ways, before this script runs:
// window.__YOM_THEMES__ (the index itself, as the specimen's themes.js does) or
// data-yom-theme-ids="classic,…" on this script tag. Without either the cache
// cannot be checked against the bundle, so it is dropped.
(function () {
  'use strict';

  var KEY = 'yom-appearance';
  var RESOLVED_KEY = 'yom-appearance-resolved';
  var LAST_MACHINE = 'yom-last-machine';
  var THEME_LINK_ID = 'yom-theme';

  // ---- allow-lists -------------------------------------------------------
  // Mirrors of schema/catalogue.json and schema/theme-tokens.json. boot.js is
  // copied into the bundle verbatim, so it carries its own copy; tests/
  // test_boot_cache.py fails the suite the day they drift.
  var SCHEMES = ['dark', 'light', 'dracula', 'nord', 'solarized', 'phosphor', 'amber',
                 'xt', 'gruvbox', 'catppuccin', 'tokyo-night', 'monokai', 'one-dark',
                 'rose-pine'];
  var DENSITIES = ['compact', 'default', 'comfortable'];
  var SLOTS = {
    bubble: ['classic', 'tail', 'flat', 'terminal'],
    button: ['filled', 'tonal', 'outline', 'pill'],
    chip: ['soft', 'outline', 'solid'],
    composer: ['bar', 'floating', 'terminal'],
    header: ['solid', 'translucent', 'large-title', 'minimal'],
    icons: ['glyph', 'outline', 'filled', 'theme'],
    list: ['rows', 'inset-grouped', 'cards', 'dense-table'],
    nav: ['top-bar', 'bottom-tabs', 'side-rail'],
    sheet: ['center', 'bottom', 'side'],
    status: ['label', 'dot', 'ring'],
  };
  var FONT = { min: 14, max: 22, def: 16 };
  var CLASSIC = 'classic';
  var ID_RE = /^[a-z0-9][a-z0-9-]{1,38}[a-z0-9]$/;
  var VALUE_RE = /^[a-z0-9][a-z0-9-]{0,63}$/;

  // css custom property -> [type, min, max]. The derived names come from the
  // "derived" table of schema/theme-tokens.json.
  var TOKENS = {
    '--radius-sm': ['px', 0, 24],
    '--radius': ['px', 0, 32],
    '--radius-lg': ['px', 0, 48],
    '--radius-bubble': ['px', 0, 48],
    '--border-width': ['px', 0, 4],
    '--elevation': ['int', 0, 3],
    '--surface-alpha': ['num', 0.6, 1],
    '--backdrop-blur': ['px', 0, 30],
    '--font-ui': ['stack', 0, 0],
    '--font-mono': ['stack', 0, 0],
    '--weight-normal': ['weight', 100, 900],
    '--weight-strong': ['weight', 100, 900],
    '--heading-scale': ['num', 1, 1.4],
    '--letter-spacing': ['em', -0.02, 0.05],
    '--motion': ['motion', 0, 0],
    '--scanlines': ['num', 0, 0.008],
    '--grain': ['num', 0, 0.001],
    '--motion-fast': ['time', 0, 0],
    '--motion-base': ['time', 0, 0],
    '--motion-slow': ['time', 0, 0],
    '--ease': ['ease', 0, 0],
    '--backdrop-blur-filter': ['filter', 0, 30],
    '--glass-underlay': ['underlay', 0, 0],
  };
  var MOTION = {
    none: { '--motion-fast': '0ms', '--motion-base': '0ms', '--motion-slow': '0ms',
            '--ease': 'linear' },
    subtle: { '--motion-fast': '80ms', '--motion-base': '120ms', '--motion-slow': '180ms',
              '--ease': 'cubic-bezier(0.2, 0, 0, 1)' },
    standard: { '--motion-fast': '120ms', '--motion-base': '200ms', '--motion-slow': '320ms',
                '--ease': 'cubic-bezier(0.2, 0, 0, 1)' },
    expressive: { '--motion-fast': '180ms', '--motion-base': '320ms', '--motion-slow': '520ms',
                  '--ease': 'cubic-bezier(0.34, 1.2, 0.64, 1)' },
  };

  // ---- value shapes (same rules as tools/py/yomtheme/manifest.py) --------
  var NUMBER = /^-?\d+(?:\.\d+)?$/;
  var PX = /^(-?\d+(?:\.\d+)?)px$/;
  var EM = /^(-?\d+(?:\.\d+)?)em$/;
  var BUNDLED = /^bundled:([A-Za-z0-9][A-Za-z0-9_-]{0,31})$/;
  var STACK_BANNED = /url\(|expression\(|behaviou?r|-moz-binding|javascript:|;|\{|\}|\/\*|@import|<\//i;

  function num(value) {
    if (typeof value !== 'string') return null;
    var m = PX.exec(value) || EM.exec(value);
    if (m) return parseFloat(m[1]);
    return NUMBER.test(value) ? parseFloat(value) : null;
  }

  function motionValues(prop) {
    var out = [];
    for (var preset in MOTION) {
      if (Object.prototype.hasOwnProperty.call(MOTION, preset)) out.push(MOTION[preset][prop]);
    }
    return out;
  }

  function tokenOk(name, value) {
    var spec = TOKENS[name];
    if (!spec || typeof value !== 'string') return false;
    var kind = spec[0];
    var n;
    if (kind === 'motion') return Object.prototype.hasOwnProperty.call(MOTION, value);
    if (kind === 'stack') {
      if (BUNDLED.test(value)) return true;
      return !!value && value.length <= 240 && !STACK_BANNED.test(value);
    }
    if (kind === 'time') return motionValues('--motion-fast').concat(
      motionValues('--motion-base'), motionValues('--motion-slow')).indexOf(value) >= 0;
    if (kind === 'ease') return motionValues('--ease').indexOf(value) >= 0;
    if (kind === 'underlay') {
      return value === 'none' || value === 'linear-gradient(var(--bg), var(--bg))';
    }
    if (kind === 'filter') {
      if (value === 'none') return true;
      var blur = /^blur\((\d+(?:\.\d+)?)px\)$/.exec(value);
      return !!blur && parseFloat(blur[1]) >= spec[1] && parseFloat(blur[1]) <= spec[2];
    }
    n = num(value);
    if (n === null) return false;
    if (kind === 'px' && !PX.test(value)) return false;
    if (kind === 'em' && !EM.test(value)) return false;
    if (kind === 'int' && n !== Math.floor(n)) return false;
    if (kind === 'weight' && n % 100 !== 0) return false;
    return n >= spec[1] && n <= spec[2];
  }

  function plain(value) {
    return !!value && typeof value === 'object' && !Array.isArray(value);
  }

  function attrOk(name, value, ids) {
    if (typeof value !== 'string' || !VALUE_RE.test(value)) return false;
    if (name === 'data-ui-theme') return (!ids || ids.indexOf(value) >= 0);
    if (name === 'data-scheme') return SCHEMES.indexOf(value) >= 0;
    if (name === 'data-density') return DENSITIES.indexOf(value) >= 0;
    var slot = /^data-v-([a-z0-9-]+)$/.exec(name);
    if (slot && SLOTS[slot[1]]) return SLOTS[slot[1]].indexOf(value) >= 0;
    return false;
  }

  // ---- the four controls --------------------------------------------------
  function appearance(saved, ids) {
    var src = plain(saved) ? saved : {};
    var theme = typeof src.theme === 'string' && (!ids || ids.indexOf(src.theme) >= 0)
      ? src.theme : CLASSIC;
    var scheme = SCHEMES.indexOf(src.scheme) >= 0 ? src.scheme : 'dark';
    var density = DENSITIES.indexOf(src.density) >= 0 ? src.density : 'default';
    var font = parseInt(src.font, 10);
    if (!isFinite(font)) font = FONT.def;
    font = Math.min(FONT.max, Math.max(FONT.min, font));
    return { theme: theme, scheme: scheme, density: density, font: font };
  }

  // ---- the bundle the cache may point at ---------------------------------
  function bootScript() {
    var el = document.currentScript;
    if (!el || !el.src) {
      var all = document.getElementsByTagName('script');
      for (var i = all.length - 1; i >= 0; i--) {
        if (/\/kit\/boot\.js(\?|$)/.test(all[i].src || '')) { el = all[i]; break; }
      }
    }
    return el || null;
  }

  // The bundle directory is wherever this script was served from: kit/ and
  // themes/ are siblings inside it, so the only stylesheet a cache may name is
  // this bundle's own.
  function themesDir(script) {
    try {
      return new URL('../themes/', script.src).href;
    } catch (e) {
      return null;
    }
  }

  // The bundle has two faces: theme ids (what data-ui-theme and the cache id
  // carry) and bundle keys (the path under themes/, which is what a stylesheet
  // href carries — the _fixtures/ group adds a prefix). A package id equals its
  // folder name, so a key's last segment is its id.
  function bundle(script) {
    var index = null;
    try { index = window.__YOM_THEMES__; } catch (e) { index = null; }
    if (plain(index) && Array.isArray(index.themes)) {
      var out = { ids: [], keys: [] };
      for (var i = 0; i < index.themes.length; i++) {
        var entry = index.themes[i];
        if (plain(entry) && typeof entry.path === 'string') {
          var key = entry.path.replace(/^themes\//, '');
          out.keys.push(key);
          out.ids.push(typeof entry.id === 'string' ? entry.id : key.split('/').pop());
        }
      }
      if (out.keys.length) return out;
    }
    var attr = script && script.getAttribute('data-yom-theme-ids');
    if (attr) {
      var keys = attr.split(',').map(function (s) { return s.trim(); })
        .filter(function (s) { return !!s; });
      return { ids: keys.map(function (k) { return k.split('/').pop(); }), keys: keys };
    }
    return null;
  }

  function hrefOk(href, script, keys) {
    if (href === '') return true;
    if (typeof href !== 'string' || !keys) return false;
    var dir = themesDir(script);
    if (!dir) return false;
    var url;
    try {
      url = new URL(href, document.baseURI);
    } catch (e) {
      return false;
    }
    if (url.href.indexOf(dir) !== 0) return false;
    var rest = url.href.slice(dir.length);
    if (!/\/theme\.css$/.test(rest) || url.search || url.hash) return false;
    var key = rest.slice(0, -'/theme.css'.length);
    // No dot in the class, so "." and ".." can never be a segment; the leading
    // underscore is for the bundle's _fixtures/ group.
    var segments = key.split('/');
    for (var i = 0; i < segments.length; i++) {
      if (!/^[a-z0-9_][a-z0-9_-]{0,63}$/.test(segments[i])) return false;
    }
    return keys.indexOf(key) >= 0;
  }

  // ---- the resolved cache -------------------------------------------------
  function resolved(raw, opts) {
    opts = opts || {};
    var script = opts.script === undefined ? bootScript() : opts.script;
    var b = opts.bundle || { ids: opts.ids || null, keys: opts.keys || null };
    if (!plain(raw)) return null;
    var keys = Object.keys(raw);
    for (var i = 0; i < keys.length; i++) {
      if (['id', 'attrs', 'tokens', 'href'].indexOf(keys[i]) < 0) return null;
    }
    if (typeof raw.id !== 'string' || !raw.attrs) return null;
    if (opts.theme && raw.id !== opts.theme) return null;
    if (b.ids && b.ids.indexOf(raw.id) < 0) return null;
    if (!plain(raw.attrs) || !plain(raw.tokens || {})) return null;
    if (raw.attrs['data-ui-theme'] !== raw.id) return null;
    var name;
    for (name in raw.attrs) {
      if (Object.prototype.hasOwnProperty.call(raw.attrs, name)
          && !attrOk(name, raw.attrs[name], b.ids)) return null;
    }
    for (name in raw.tokens) {
      if (Object.prototype.hasOwnProperty.call(raw.tokens, name)
          && !tokenOk(name, raw.tokens[name])) return null;
    }
    if (!opts.skipHref
        && !hrefOk(raw.href === undefined ? '' : raw.href, script, b.keys)) return null;
    return { id: raw.id, attrs: raw.attrs, tokens: raw.tokens || {},
             href: raw.href === undefined ? '' : raw.href };
  }

  var script = bootScript();
  var theBundle = bundle(script);

  window.YOMThemeCache = {
    KEY: KEY,
    RESOLVED_KEY: RESOLVED_KEY,
    SCHEMES: SCHEMES,
    DENSITIES: DENSITIES,
    SLOTS: SLOTS,
    TOKENS: TOKENS,
    MOTION: MOTION,
    FONT: FONT,
    CLASSIC: CLASSIC,
    appearance: appearance,
    tokenOk: tokenOk,
    attrOk: attrOk,
    resolved: resolved,
  };

  // ---- apply --------------------------------------------------------------
  try {
    var saved = null;
    try { saved = JSON.parse(localStorage.getItem(KEY) || 'null'); } catch (e) { saved = null; }
    var machine = '';
    try { machine = localStorage.getItem(LAST_MACHINE) || ''; } catch (e) { machine = ''; }
    var doc = plain(saved) ? saved : {};
    var machines = plain(doc.machines) ? doc.machines : {};
    var a = appearance(Object.assign({}, plain(doc.default) ? doc.default : {},
                                     plain(machines[machine]) ? machines[machine] : {}),
                       theBundle && theBundle.ids);
    var root = document.documentElement;
    root.dataset.scheme = a.scheme;
    root.dataset.density = a.density;
    // yom-guard clamps the root size through --font-root; the inline font-size
    // stays for tools that have not picked the guard layer up yet.
    root.style.setProperty('--font-root', a.font + 'px');
    root.style.fontSize = a.font + 'px';

    var raw = null;
    try { raw = JSON.parse(localStorage.getItem(RESOLVED_KEY) || 'null'); } catch (e) { raw = null; }
    var cached = resolved(raw, { bundle: theBundle, theme: a.theme, script: script });
    if (cached) {
      var name;
      for (name in cached.attrs) {
        if (Object.prototype.hasOwnProperty.call(cached.attrs, name)) {
          root.setAttribute(name, cached.attrs[name]);
        }
      }
      for (name in cached.tokens) {
        if (Object.prototype.hasOwnProperty.call(cached.tokens, name)) {
          root.style.setProperty(name, cached.tokens[name]);
        }
      }
      // Same derivation appearance.js makes when it settles: a theme with the
      // decorative overlay on paints it between the canvas and the content,
      // which needs body to step aside (yom-ds.css).
      if (parseFloat(cached.tokens['--scanlines']) > 0
          || parseFloat(cached.tokens['--grain']) > 0) {
        root.dataset.yomFx = '1';
      }
      if (cached.href) {
        var link = document.getElementById(THEME_LINK_ID);
        if (!link) {
          link = document.createElement('link');
          link.rel = 'stylesheet';
          link.id = THEME_LINK_ID;
          link.setAttribute('data-yom-theme', '');
          var kit = document.querySelector('link[href*="catalogue.css"], link[href*="app.css"]');
          if (kit && kit.parentNode) kit.parentNode.insertBefore(link, kit.nextSibling);
          else (document.head || root).appendChild(link);
        }
        link.href = cached.href;
      }
    } else {
      // A cache this boot cannot vouch for is gone, not half-applied: the next
      // applyTheme() writes a fresh one from the validated bundle.
      try { localStorage.removeItem(RESOLVED_KEY); } catch (e) { /* private mode */ }
      root.dataset.uiTheme = a.theme;
      delete root.dataset.yomFx;
    }
  } catch (e) { /* defaults from the markup */ }
})();
