// Appearance system (DESIGN-YOM-UI §4) + the theme engine loader
// (DESIGN-THEME-ENGINE §6): four independent controls — theme, color scheme,
// font, density. One global default plus an optional per-machine override of
// any control (owner, 2026-10-09). Stored on the device; YOM Gateway profile sync
// comes with G15.
//
// The engine part resolves a theme id into what the document needs — root
// attributes (data-ui-theme plus one data-v-<slot> per supported slot), the
// typed token variables from the validated manifest only, and one swappable
// <link id="yom-theme"> — caches that resolved appearance on the device so
// boot.js can paint it before first frame, and falls back to Classic on any
// failure. A theme never runs code: the loader only writes attributes,
// variables and one same-origin stylesheet href.
//
// Markup a tool needs (also in schema/catalogue.json slots.<slot>.markup):
//   <link rel="stylesheet" href="…/schemes.css">
//   <link rel="stylesheet" href="…/yom-ds.css">
//   <link rel="stylesheet" href="…/app.css">
//   <link rel="stylesheet" href="…/catalogue.css">
//   <link rel="stylesheet" id="yom-theme" href="" data-yom-theme>  (optional; created if absent)
//   <script src="…/boot.js"></script>   before first paint
// and, for the layout slots, the .nav / <dialog class="sheet"> / .composer
// markup the catalogue documents. Call configureThemes() before loadThemes()
// to say where the bundle lives and which slot values the tool implements.

export const SCHEMES = [
  ['dark', 'Dark'], ['light', 'Light'], ['dracula', 'Dracula'], ['nord', 'Nord'],
  ['solarized', 'Solarized'], ['phosphor', 'Phosphor'], ['amber', 'Amber'],
  ['xt', 'IBM XT'], ['gruvbox', 'Gruvbox'], ['catppuccin', 'Catppuccin'],
  ['tokyo-night', 'Tokyo Night'], ['monokai', 'Monokai'], ['one-dark', 'One Dark'],
  ['rose-pine', 'Rosé Pine'],
];
// Live array: loadThemes() fills it from the bundle index, so existing importers
// (the appearance sheet's picker) keep working unchanged.
export const THEMES = [['classic', 'Classic']];
export const DENSITIES = ['compact', 'default', 'comfortable'];
export const FONT_MIN = 14;
export const FONT_MAX = 22;

const KEY = 'yom-appearance';
const RESOLVED_KEY = 'yom-appearance-resolved';
const LAST_MACHINE = 'yom-last-machine';
const DEFAULTS = { theme: 'classic', scheme: 'dark', font: 16, density: 'default' };
const FIELDS = Object.keys(DEFAULTS);
export const CLASSIC = DEFAULTS.theme;
const THEME_LINK_ID = 'yom-theme';

// Where the bundle lives and what this tool implements. `supports` maps a slot
// to the values the tool renders; anything else falls back to that slot's
// default (design §3) and is logged when devMode is on.
const config = {
  base: 'themes',
  index: 'themes-index.json',
  supports: null,      // null = every slot value (the specimen, a full adopter)
  devMode: false,
};

let registry = new Map();   // id -> entry from themes-index.json
let appliedTokens = [];     // variable names this loader wrote, so it can clear them

function load() {
  try {
    const saved = JSON.parse(localStorage.getItem(KEY) || '{}');
    return {
      default: (saved && saved.default) || {},
      machines: (saved && saved.machines) || {},
    };
  } catch {
    return { default: {}, machines: {} };
  }
}

function save(state) {
  try { localStorage.setItem(KEY, JSON.stringify(state)); } catch { /* private mode */ }
}

// Unknown values (old storage, hand-edited, a removed scheme) fall back to
// the default instead of leaving the page unstyled. Stored values are input:
// a synced profile or another page on the origin can write them.
function clean(a) {
  const out = { ...a };
  if (typeof out.theme !== 'string' || !themeIds().includes(out.theme)) {
    if (out.theme && !themeIds().includes(out.theme) && config.devMode) {
      console.info(`[yom] theme "${out.theme}" is not in the bundle; using Classic`);
    }
    out.theme = DEFAULTS.theme;
  }
  if (typeof out.scheme !== 'string' || !SCHEMES.some(([id]) => id === out.scheme)) {
    out.scheme = DEFAULTS.scheme;
  }
  if (typeof out.density !== 'string' || !DENSITIES.includes(out.density)) {
    out.density = DEFAULTS.density;
  }
  const f = parseInt(out.font, 10);
  out.font = Number.isFinite(f) ? Math.min(FONT_MAX, Math.max(FONT_MIN, f)) : DEFAULTS.font;
  return out;
}

export function effective(machineId) {
  const s = load();
  return clean({ ...DEFAULTS, ...s.default, ...(machineId ? s.machines[machineId] || {} : {}) });
}

export function globalDefault() {
  return clean({ ...DEFAULTS, ...load().default });
}

export function hasOverride(machineId) {
  const o = load().machines[machineId];
  return !!o && Object.keys(o).length > 0;
}

// scope 'default' changes the global default; 'machine' stores the full
// chosen set as this machine's override.
export function set(scope, machineId, values) {
  const s = load();
  const picked = {};
  for (const k of FIELDS) if (k in values) picked[k] = values[k];
  if (scope === 'machine' && machineId) {
    s.machines[machineId] = { ...(s.machines[machineId] || {}), ...picked };
  } else {
    s.default = { ...s.default, ...picked };
  }
  save(s);
  // The cache resolves the *previous* choice; leaving it would paint the old
  // theme on the next boot until this module runs. applyTheme() writes a new one.
  try { localStorage.removeItem(RESOLVED_KEY); } catch { /* private mode */ }
}

export function clearOverride(machineId) {
  const s = load();
  delete s.machines[machineId];
  save(s);
}

// Whole stored document, for syncing with the YOM Gateway profile (G15).
export function snapshot() {
  return load();
}

// A synced profile is input like any other: keep the four controls and only
// values this bundle and the catalogue publish; anything else is dropped so
// the default (or this device's own choice) wins. Same rules as boot.js.
function cleanScope(values) {
  const src = (values && typeof values === 'object' && !Array.isArray(values)) ? values : {};
  const out = {};
  const ids = themeIds();
  if (typeof src.theme === 'string' && ids.includes(src.theme)) out.theme = src.theme;
  if (typeof src.scheme === 'string' && SCHEMES.some(([id]) => id === src.scheme)) {
    out.scheme = src.scheme;
  }
  if (typeof src.density === 'string' && DENSITIES.includes(src.density)) {
    out.density = src.density;
  }
  const font = parseInt(src.font, 10);
  if (Number.isFinite(font)) out.font = Math.min(FONT_MAX, Math.max(FONT_MIN, font));
  return out;
}

function cleanScopes(scopes) {
  const src = (scopes && typeof scopes === 'object' && !Array.isArray(scopes)) ? scopes : {};
  const out = {};
  for (const [id, values] of Object.entries(src)) out[id] = cleanScope(values);
  return out;
}

export function replaceAll(doc) {
  save({
    default: cleanScope(doc && doc.default),
    machines: cleanScopes(doc && doc.machines),
  });
}

export function rememberMachine(machineId) {
  try { localStorage.setItem(LAST_MACHINE, machineId); } catch { /* ignore */ }
}

export function apply(a) {
  const root = document.documentElement;
  root.dataset.uiTheme = a.theme;
  root.dataset.scheme = a.scheme;
  root.dataset.density = a.density;
  // yom-guard clamps the root size to 14-22 px through --font-root; the inline
  // font-size stays for tools that have not picked the guard layer up yet.
  root.style.setProperty('--font-root', a.font + 'px');
  root.style.fontSize = a.font + 'px';
}

/* ------------------------------------------------------------------ *
 * The engine
 * ------------------------------------------------------------------ */

export function configureThemes(opts = {}) {
  if (typeof opts.base === 'string') config.base = opts.base.replace(/\/+$/, '');
  if (typeof opts.index === 'string') config.index = opts.index;
  if (opts.supports && typeof opts.supports === 'object') config.supports = opts.supports;
  config.devMode = !!opts.devMode;
  return { ...config };
}

export function themeIds() {
  return registry.size ? [...registry.keys()] : [CLASSIC];
}

export function themeInfo(id) {
  return registry.get(id) || null;
}

// Picker thumbnail; generated by `yomtheme build` when a package has none.
export function previewUrl(id) {
  const info = registry.get(id);
  if (!info || !info.files || !info.files['preview.png']) return '';
  return `${config.base}/${info.path ? info.path.split('/').slice(1).join('/') : id}/preview.png`;
}

function isSupported(slot, value) {
  if (!config.supports) return true;
  const list = config.supports[slot];
  return !list || list.includes(value);
}

// The document shape for one theme: attributes, typed tokens, stylesheet href.
// Nothing here comes from the theme's CSS — only from the validated manifest
// that `yomtheme build` put in the index.
export function resolveTheme(id) {
  const wanted = id || CLASSIC;
  const info = registry.get(wanted);
  if (!info) {
    return { id: CLASSIC, attrs: { 'data-ui-theme': CLASSIC }, tokens: {}, href: '',
             unavailable: wanted !== CLASSIC, fallback: wanted !== CLASSIC };
  }
  const attrs = { 'data-ui-theme': info.id };
  const fallbacks = [];
  for (const [slot, value] of Object.entries(info.variants || {})) {
    if (isSupported(slot, value)) {
      attrs[`data-v-${slot}`] = value;
    } else {
      fallbacks.push(`${slot}=${value}`);
      if (config.devMode) {
        console.info(`[yom] this tool does not implement ${slot}="${value}"; `
          + 'the slot keeps its default');
      }
    }
  }
  const rel = info.path ? info.path.replace(/^themes\//, '') : info.id;
  const hasCss = !!(info.files && info.files['theme.css']);
  return {
    id: info.id,
    name: info.name || info.id,
    attrs,
    tokens: info.tokens || {},
    href: hasCss ? `${config.base}/${rel}/theme.css` : '',
    recommendedScheme: info.recommended_scheme || '',
    fixture: !!info.fixture,
    unavailable: false,
    fallback: false,
    fallbacks,
  };
}

function themeLink() {
  let link = document.getElementById(THEME_LINK_ID);
  if (!link) {
    link = document.createElement('link');
    link.rel = 'stylesheet';
    link.id = THEME_LINK_ID;
    link.setAttribute('data-yom-theme', '');
    link.href = '';
    // after the kit, before nothing else: a theme only restyles components
    const kit = document.querySelector('link[href*="catalogue.css"], link[href*="app.css"]');
    if (kit && kit.parentNode) kit.parentNode.insertBefore(link, kit.nextSibling);
    else document.head.appendChild(link);
  }
  return link;
}

// What may reach the document from a resolved appearance. The loader's own
// output is built from the validated bundle index, but applyResolved() is
// public, so nothing is trusted on the way in: attribute names are the four
// families the engine writes, token values carry no CSS escape hatch, and the
// stylesheet stays same-origin. With boot.js loaded, window.YOMThemeCache runs
// the full typed validation (catalogue allow-lists, token ranges, the bundle's
// own themes directory) and a failure means the object is not applied at all.
const ATTR_NAME = /^data-(ui-theme|scheme|density|v-[a-z0-9-]+)$/;
const TOKEN_NAME = /^--[a-z0-9-]+$/;
const UNSAFE_VALUE = /url\(|expression\(|behaviou?r|-moz-binding|javascript:|;|\{|\}|\/\*|@import|<\//i;

function guard() {
  try { return window.YOMThemeCache || null; } catch { return null; }
}

// The bundle's two faces, as boot.js sees them: ids for data-ui-theme, keys
// (the path under themes/) for the stylesheet href.
function bundleAllow() {
  return {
    ids: themeIds(),
    keys: [...registry.values()].map((e) => (e.path ? e.path.replace(/^themes\//, '') : e.id)),
  };
}

function safeAttrs(attrs) {
  const out = {};
  for (const [name, value] of Object.entries(attrs || {})) {
    if (ATTR_NAME.test(name) && typeof value === 'string') out[name] = value;
  }
  return out;
}

function safeTokens(tokens) {
  const out = {};
  for (const [name, value] of Object.entries(tokens || {})) {
    if (TOKEN_NAME.test(name) && typeof value === 'string' && !UNSAFE_VALUE.test(value)) {
      out[name] = value;
    }
  }
  return out;
}

function safeHref(href) {
  if (!href || typeof href !== 'string') return '';
  try {
    const url = new URL(href, document.baseURI);
    if (url.origin !== location.origin && url.protocol !== 'file:') return '';
    return /\/theme\.css$/.test(url.pathname) ? href : '';
  } catch { return ''; }
}

export function applyResolved(resolved) {
  const root = document.documentElement;
  if (!resolved || !resolved.attrs) return;
  let attrs = safeAttrs(resolved.attrs);
  let tokens = safeTokens(resolved.tokens);
  const g = guard();
  if (g) {
    const checked = g.resolved(
      { id: resolved.id || '', attrs: resolved.attrs, tokens: resolved.tokens || {},
        href: resolved.href || '' },
      { bundle: bundleAllow(), theme: resolved.id || null, skipHref: true });
    if (!checked) {
      if (config.devMode) console.info('[yom] a resolved appearance failed validation; not applied');
      return;
    }
    attrs = checked.attrs;
    tokens = checked.tokens;
  }
  // attributes: clear every slot first, so switching themes cannot leave a
  // value behind that the new theme does not set
  for (const name of [...root.attributes].map((a) => a.name)) {
    if (name.startsWith('data-v-')) root.removeAttribute(name);
  }
  for (const [name, value] of Object.entries(attrs)) root.setAttribute(name, value);
  // tokens: only what the validated manifest published
  for (const name of appliedTokens) {
    if (!(name in tokens)) root.style.removeProperty(name);
  }
  for (const [name, value] of Object.entries(tokens)) {
    root.style.setProperty(name, value);
  }
  appliedTokens = Object.keys(tokens);
  // The decorative overlay paints between the canvas and the content, so a
  // theme that turns it on needs body to step aside (yom-ds.css). The attribute
  // is derived from validated tokens and never carried as a key of its own, so
  // neither the boot cache nor a synced pref can switch the canvas off.
  if (parseFloat(tokens['--scanlines']) > 0 || parseFloat(tokens['--grain']) > 0) {
    root.dataset.yomFx = '1';
  } else {
    delete root.dataset.yomFx;
  }
  themeLink().href = safeHref(resolved.href);
}

export function cacheResolved(resolved) {
  try {
    localStorage.setItem(RESOLVED_KEY, JSON.stringify({
      id: resolved.id, attrs: resolved.attrs, tokens: resolved.tokens, href: resolved.href,
    }));
  } catch { /* private mode: boot falls back to the markup defaults */ }
}

export function cachedResolved(theme) {
  try {
    const raw = JSON.parse(localStorage.getItem(RESOLVED_KEY) || 'null');
    if (!raw || !raw.attrs) return null;
    const g = guard();
    if (!g) return null;   // no validator on the page: the cache stays unused
    const checked = g.resolved(raw, { bundle: bundleAllow(), theme: theme || undefined });
    if (!checked) {
      try { localStorage.removeItem(RESOLVED_KEY); } catch { /* private mode */ }
      return null;
    }
    return checked;
  } catch {
    return null;
  }
}

// The bundle index: window.__YOM_THEMES__ (specimen/themes.js, so file:// works
// without fetch) or themes-index.json over HTTP. Failure is not an error — it
// means "no themes installed", and Classic is the CSS defaults.
export async function loadThemes(indexUrl) {
  let index = null;
  try {
    if (typeof window !== 'undefined' && window.__YOM_THEMES__) index = window.__YOM_THEMES__;
  } catch { /* no window */ }
  if (!index) {
    const url = indexUrl || config.index;
    try {
      const res = await fetch(url, { cache: 'no-cache' });
      if (res.ok) index = await res.json();
    } catch { /* offline, no bundle: Classic */ }
  }
  registry = new Map();
  for (const entry of (index && index.themes) || []) {
    if (entry && entry.id) registry.set(entry.id, entry);
  }
  THEMES.length = 0;
  for (const [id, entry] of registry) {
    THEMES.push([id, entry.name || id, entry.fixture ? 'test theme' : '']);
  }
  if (!registry.size) THEMES.push([CLASSIC, 'Classic']);
  return { engine: (index && index.engine) || 0, bundle: (index && index.bundle) || '',
           themes: themeIds() };
}

// The one call a tool makes: resolve, apply, cache. Returns what was applied so
// the picker can show "unavailable" and so a test can assert on it.
export async function applyTheme(id, opts = {}) {
  const resolved = resolveTheme(id);
  applyResolved(resolved);
  if (opts.cache !== false) cacheResolved(resolved);
  return resolved;
}

export async function applyAppearance(a, opts = {}) {
  apply(a);
  return applyTheme(a.theme, opts);
}
