/* GENOME console: shared helpers, chrome and the policy drawer. Loaded on every page, before the page script. */
'use strict';
// Old single-page links (/#traces) now live on their own pages.
if (location.pathname === '/' && /^#(chat|traces|eval)$/.test(location.hash)) location.replace(`/${location.hash.slice(1)}`);

/* =====================================================================================================
 * 1. DOM helpers. All user/model/API text goes in as text nodes (el.append(string)); innerHTML is never used.
 * ===================================================================================================== */
const $ = (sel, root = document) => root.querySelector(sel);
function append(el, kids) {
  for (const k of [kids].flat(Infinity)) {
    if (k === null || k === undefined || k === false || k === '') continue;
    el.append(k instanceof Node ? k : String(k));
  }
  return el;
}
function h(tag, attrs, ...kids) {
  const el = document.createElement(tag);
  for (const [k, v] of Object.entries(attrs || {})) {
    if (v === null || v === undefined || v === false) continue;
    if (k === 'class') el.className = v;
    else if (k.startsWith('on') && typeof v === 'function') el.addEventListener(k.slice(2), v);
    else el.setAttribute(k, v === true ? '' : String(v));
  }
  return append(el, kids);
}
const clear = (el, ...kids) => { el.replaceChildren(); return append(el, kids); };
const icon = (name, cls = 'w-4 h-4') => h('i', { 'data-lucide': name, class: cls });
let iconTimer = null;
const refreshIcons = () => { clearTimeout(iconTimer); iconTimer = setTimeout(() => window.lucide && lucide.createIcons(), 0); };
const reducedMotion = () => window.matchMedia('(prefers-reduced-motion: reduce)').matches;

const TONES = {
  green: 'bg-emerald-50 text-emerald-700 ring-emerald-200', amber: 'bg-amber-50 text-amber-800 ring-amber-200',
  red: 'bg-rose-50 text-rose-700 ring-rose-200', orange: 'bg-orange-50 text-orange-700 ring-orange-200',
  blue: 'bg-sky-50 text-sky-700 ring-sky-200', violet: 'bg-violet-50 text-violet-700 ring-violet-200',
  indigo: 'bg-indigo-50 text-indigo-700 ring-indigo-200', gray: 'bg-slate-100 text-slate-700 ring-slate-200',
};
const DOT = {
  green: 'bg-emerald-500 text-white', amber: 'bg-amber-500 text-white', red: 'bg-rose-500 text-white',
  orange: 'bg-orange-500 text-white', blue: 'bg-sky-500 text-white', violet: 'bg-violet-500 text-white',
  indigo: 'bg-indigo-500 text-white', gray: 'bg-slate-400 text-white',
};
const pillCls = tone => `inline-flex items-center gap-1 rounded-full px-2 py-0.5 text-xs font-medium ring-1 ring-inset whitespace-nowrap ${TONES[tone] || TONES.gray}`;
const badge = (text, tone = 'gray', ic = null, extra = '') => h('span', { class: `${pillCls(tone)} ${extra}` }, ic && icon(ic, 'w-3 h-3'), text);

const STATUS = {
  answered: ['green', 'circle-check'], refused: ['violet', 'hand'], degraded_timeout: ['amber', 'timer-off'],
  conflict_detected: ['orange', 'git-compare'], degraded_llm_unavailable: ['red', 'cloud-off'],
};
const OUTCOME_TONE = { answer: 'green', decline_with_reason: 'amber', raise_request: 'blue', refuse: 'violet' };
const TOOL_TONE = { ok: 'green', timeout: 'amber', error: 'red', rejected: 'orange' };
const TOOL_ICON = { search_policy: 'scan-search', get_account_state: 'database', raise_service_request: 'ticket' };
const CONF_TONE = { high: 'green', medium: 'amber', low: 'red' };
const statusBadge = s => badge(s || 'unknown', (STATUS[s] || ['gray'])[0], (STATUS[s] || [])[1]);
const outcomeBadge = o => badge(o || 'unknown', OUTCOME_TONE[o] || 'gray');

const fmt = {
  ms: v => v == null ? '–' : v < 1000 ? `${Math.round(v)} ms` : `${(v / 1000).toFixed(2)} s`,
  usd: v => v == null ? '–' : `$${Number(v).toFixed(4)}`,
  int: v => v == null ? '–' : Number(v).toLocaleString(),
  k: v => v == null ? '–' : v >= 1000 ? `${(v / 1000).toFixed(1)}k` : String(v),
  pct: v => v == null ? '–' : `${(Number(v) * 100).toFixed(1)}%`,
  num: (v, d = 3) => v == null ? '–' : Number(v).toFixed(d),
  time: iso => { const d = new Date(iso); return isNaN(d) ? '–' : d.toLocaleString(undefined, { month: 'short', day: '2-digit', hour: '2-digit', minute: '2-digit', second: '2-digit' }); },
};

function card(title, ic, body, opts = {}) {
  return h('section', { class: `card border ${opts.border || 'border-black/[.08]'} ${opts.extra || ''}`, id: opts.id },
    title && h('div', { class: 'flex items-center justify-between gap-3 px-5 py-3.5 border-b border-black/[.06]' },
      h('h3', { class: 'text-[15px] font-bold text-black flex items-center gap-2' }, ic && icon(ic, 'w-4 h-4 text-iris'), title,
        opts.count != null && h('span', { class: 'text-xs font-normal text-slate-500' }, `(${opts.count})`)),
      opts.actions),
    h('div', { class: opts.bodyClass || 'p-5' }, body));
}
const stat = (label, value, sub, ic, tone) => h('div', { class: 'card border border-black/[.08] p-5 min-w-0' },
  h('div', { class: 'flex items-center gap-1.5 text-[13px] text-black/50' }, icon(ic, 'w-3.5 h-3.5 text-iris'), label),
  h('div', { class: `mt-1.5 text-[28px] leading-tight font-bold tracking-tight tabular-nums ${tone === 'red' ? 'text-rose-600' : 'text-black'}` }, value),
  sub && h('div', { class: 'text-xs text-slate-500 mt-1 truncate', title: sub }, sub));
const panel = (title, ...body) => h('div', { class: 'bg-white rounded-xl border border-black/[.08] p-3.5 min-w-0' },
  h('div', { class: 'text-[11px] font-semibold uppercase tracking-wider text-slate-500 mb-2' }, title), body);
const muted = text => h('p', { class: 'text-xs text-slate-400' }, text);
const errorBox = (title, msg) => h('div', { class: 'rounded-xl border border-rose-200 bg-rose-50 p-4 flex gap-3', role: 'alert' },
  icon('octagon-alert', 'w-5 h-5 text-rose-600 shrink-0'),
  h('div', { class: 'min-w-0' }, h('div', { class: 'text-sm font-semibold text-rose-800' }, title), h('div', { class: 'text-sm text-rose-700 mt-0.5 break-words' }, msg)));
function table(headers, rows, cls = 'text-xs') {
  return h('div', { class: 'overflow-x-auto' }, h('table', { class: `min-w-full ${cls}` },
    h('thead', null, h('tr', { class: 'text-left text-slate-500 border-b border-slate-200' },
      headers.map(x => h('th', { class: 'px-2 py-1.5 font-medium whitespace-nowrap' }, x)))),
    h('tbody', null, rows.map(cells => h('tr', { class: 'border-t border-slate-100 align-top' },
      cells.map(c => h('td', { class: 'px-2 py-1.5' }, c)))))));
}
function toast(msg, tone = 'red') {
  const el = h('div', { class: `rounded-lg border bg-white shadow-lg px-3 py-2 text-sm flex gap-2 ${tone === 'red' ? 'border-rose-200 text-rose-800' : 'border-amber-200 text-amber-800'}`, role: 'status' },
    icon(tone === 'red' ? 'circle-x' : 'circle-alert', 'w-4 h-4 shrink-0 mt-0.5'), h('span', null, msg));
  $('#toasts').append(el); refreshIcons();
  setTimeout(() => el.remove(), 5000);
}
function errMsg(res, body) {
  const d = body && (body.detail ?? body.message);
  const txt = typeof d === 'string' ? d
    : Array.isArray(d) ? d.map(x => `${(x.loc || []).slice(1).join('.')}: ${x.msg}`).join('; ') : res.statusText;
  return `HTTP ${res.status}: ${txt || 'request failed'}`;
}
async function api(path, opts) {
  const res = await fetch(path, opts);
  let body = null;
  try { body = await res.json(); } catch { /* non-JSON body */ }
  if (!res.ok) throw new Error(errMsg(res, body));
  return body;
}
const S = { customers: [], traces: [], tracesPromise: null, openTrace: null, eval: null, evalPromise: null,
  evalFilter: { q: '', status: 'all', cat: 'all' }, openCase: null, policies: new Map(), running: false, drawerSeq: 0 };

/* =====================================================================================================
 * 2. Shared chrome: nav, API health (nav dot, overview cards, ticker), scroll reveal, trace links
 * ===================================================================================================== */
const scrollBehavior = () => reducedMotion() ? 'auto' : 'smooth';
/** Traces live on their own page; links open them there (a new tab, so the current page keeps its state). */
const traceUrl = id => `/traces?trace=${encodeURIComponent(id)}`;
const setText = (id, v) => { const el = document.getElementById(id); if (el) { el.textContent = v ?? '–'; el.title = v ?? ''; } };
function setApiStatus(state, detail) {
  const el = $('#api-status');
  if (!el) return;
  el.dataset.state = state;
  $('#api-status-text').textContent = state === 'ok' ? 'API online' : state === 'down' ? 'API unreachable' : 'Checking API…';
  el.title = detail || '';
}
const TICKER_TAGS = [['Hybrid retrieval', 'BM25 + dense · RRF'], ['Citation-validated answers'], ['Account-grounded tools'],
  ['Model fallback', 'safe degradation'], ['Synthetic data only']];
function renderTicker(items, isError = false) {
  const track = $('#ticker-track');
  if (!track) return;
  const copy = hidden => h('div', { class: 'ticker-copy', 'aria-hidden': hidden ? 'true' : null }, items.map(([k, v]) =>
    h('span', { class: 'ticker-item' }, k, v != null && v !== '' && h('span', { class: 'ticker-val' }, v), h('span', { class: 'ticker-sep', 'aria-hidden': 'true' }, '·'))));
  clear(track, copy(false), copy(true));
  $('#ticker').classList.toggle('is-error', isError);
  // The loop is seamless only if one copy is at least a viewport wide: repeat the items on very wide screens.
  const first = track.firstElementChild;
  if (first && first.offsetWidth && first.offsetWidth < window.innerWidth && items.length < 64) renderTicker(items.concat(items), isError);
}
async function loadHealth() {
  try {
    const x = await api('/api/health');
    const fallback = (x.fallback_models || []).join(', ') || 'none';
    setApiStatus('ok', `Primary ${x.primary_model} · prompt v${x.prompt_version}`);
    setText('hc-docs', fmt.int(x.corpus_docs)); setText('hc-chunks', `${fmt.int(x.corpus_chunks)} chunks · ${x.corpus_hash}`);
    setText('hc-prompt', `v${x.prompt_version}`); setText('hc-hash', x.prompt_hash); setText('hc-dense', x.dense_backend);
    setText('hc-model', x.primary_model); setText('hc-fallback', fallback); setText('hc-asof', x.as_of_date);
    setText('footer-build', `prompt v${x.prompt_version} · ${x.prompt_hash} · corpus ${x.corpus_hash}`);
    renderTicker([['Primary', x.primary_model], ['Fallback', fallback], ['Prompt', `v${x.prompt_version} · ${x.prompt_hash}`],
      ['Dense', x.dense_backend], ['As of', x.as_of_date], ['Corpus', `${x.corpus_docs} docs · ${x.corpus_chunks} chunks · ${x.corpus_hash}`], ...TICKER_TAGS]);
  } catch (e) {
    setApiStatus('down', e.message);
    setText('hc-model', 'API unreachable'); setText('hc-fallback', e.message);
    for (const id of ['hc-docs', 'hc-chunks', 'hc-prompt', 'hc-hash', 'hc-dense', 'hc-asof', 'footer-build']) setText(id, '–');
    renderTicker([['API unreachable', e.message], ['Start the server, then reload this page']], true);
  }
  refreshIcons();
}
/* ---------- sidebar navigation (every page): a column on desktop that can be hidden, a slide-over below 1024px ---------- */
const desktop = window.matchMedia('(min-width: 1024px)');
const SIDEBAR_KEY = 'genome.sidebar';
function sidebarVisible() {
  const app = $('#app');
  return !!app && (desktop.matches ? !app.classList.contains('sidebar-hidden') : app.classList.contains('sidebar-open'));
}
function setSidebar(open) {
  const app = $('#app');
  if (!app) return;
  if (desktop.matches) {
    app.classList.toggle('sidebar-hidden', !open);
    try { localStorage.setItem(SIDEBAR_KEY, open ? 'open' : 'closed'); } catch { /* storage blocked: not remembered */ }
  } else {
    app.classList.toggle('sidebar-open', open);
  }
  syncSidebarToggle();
  // keep keyboard focus on a control that is still on screen
  if (open) $('#sidebar-close').focus({ preventScroll: true });
  else if ($('#sidebar').contains(document.activeElement)) $('#sidebar-toggle').focus({ preventScroll: true });
  document.dispatchEvent(new CustomEvent('sidebarchange', { detail: { open } }));
}
function syncSidebarToggle() {
  const t = $('#sidebar-toggle');
  if (t) t.setAttribute('aria-expanded', String(sidebarVisible()));
}
function initSidebar() {
  const app = $('#app');
  if (!app) return;
  let pref = null;
  try { pref = localStorage.getItem(SIDEBAR_KEY); } catch { /* storage blocked: default open */ }
  if (pref === 'closed') app.classList.add('sidebar-hidden');
  $('#sidebar-toggle').addEventListener('click', () => setSidebar(!sidebarVisible()));
  $('#sidebar-close').addEventListener('click', () => setSidebar(false));
  $('#sidebar-scrim').addEventListener('click', () => setSidebar(false));
  desktop.addEventListener('change', syncSidebarToggle);
  syncSidebarToggle();
}
/** Tier 2 reveal: IntersectionObserver, plus a 2 s timeout so a heading can never stay invisible. */
function initReveal() {
  const els = [...document.querySelectorAll('.reveal-text')];
  const showAll = () => els.forEach(el => el.classList.add('is-visible'));
  if (reducedMotion() || !('IntersectionObserver' in window)) { showAll(); return; }
  const io = new IntersectionObserver(entries => entries.forEach(e => {
    if (e.isIntersecting) { e.target.classList.add('is-visible'); io.unobserve(e.target); }
  }), { threshold: 0.1 });
  els.forEach(el => io.observe(el));
  setTimeout(showAll, 2000);
}
/** Tier 1 failsafe: if the load-time keyframes never run, show the header anyway. */
function heroFailsafe() {
  setTimeout(() => document.querySelectorAll('.hero-word, .hero-fade').forEach(el => { el.style.opacity = '1'; }), 500);
}

/* =====================================================================================================
 * 3. Policy drawer: document text with the cited snippet highlighted and quarantined items struck through
 * ===================================================================================================== */
let drawerReturnFocus = null;
function openDrawer(title, sub, ...body) {
  drawerReturnFocus = document.activeElement;
  $('#drawer-title').textContent = title;
  $('#drawer-sub').textContent = sub || '';
  clear($('#drawer-body'), body);
  $('#drawer').classList.remove('hidden');
  document.body.style.overflow = 'hidden';
  $('#drawer-close').focus();
  refreshIcons();
}
function closeDrawer() {
  $('#drawer').classList.add('hidden');
  document.body.style.overflow = '';
  if (drawerReturnFocus && drawerReturnFocus.focus) drawerReturnFocus.focus();
}
function openAccountCitation(c) {
  const calc = c.source_type === 'computed';
  openDrawer(c.citation_id, calc ? 'Calculated by the rules engine from the account record' : 'Account record · returned by get_account_state in this request',
    h('div', { class: `rounded-lg border p-4 ${c.valid ? 'border-slate-200 bg-slate-50' : 'border-rose-200 bg-rose-50'}` },
      h('div', { class: 'text-xs text-slate-500' }, calc ? 'Figure' : 'Field'), h('div', { class: 'font-mono text-sm font-medium' }, c.section),
      h('div', { class: 'text-xs text-slate-500 mt-3' }, 'Cited value'), h('div', { class: 'font-mono text-sm' }, c.source_snippet),
      c.problem && h('div', { class: 'mt-3 text-sm text-rose-700' }, `Validator: ${c.problem}`)),
    muted(calc ? 'Calculated figures are checked against the rules engine\u2019s own result for this customer.'
      : 'Account citations are checked against the live tool result, not the policy corpus. Raw account data is not exposed by this console.'));
}
const SEP = '[\\s|*#`>:;\\-\\u2013\\u2014\\u2192]+';
const CHAR_CLASS = { "'": "['\\u2018\\u2019]", '\u2018': "['\\u2018\\u2019]", '\u2019': "['\\u2018\\u2019]",
  '"': '["\\u201c\\u201d]', '\u201c': '["\\u201c\\u201d]', '\u201d': '["\\u201c\\u201d]', '-': '[-\\u2013\\u2014]' };
/** Find a snippet in raw markdown, tolerant of the same normalisation the validator applies (case, markdown, whitespace, '...'). */
function snippetRanges(raw, snippet) {
  const ranges = [];
  if (!snippet) return ranges;
  for (const frag of snippet.split(/\.\.\.|\u2026/)) {
    const toks = frag.replace(/[|*#`>:;\u2192]/g, ' ').split(/\s+/).map(t => t.replace(/^[-\u2013\u2014]+|[-\u2013\u2014]+$/g, '')).filter(Boolean);
    if (!toks.length) continue;
    const pat = toks.map(t => [...t].map(ch => CHAR_CLASS[ch] || ch.replace(/[.*+?^${}()|[\]\\/]/g, '\\$&')).join('')).join(SEP);
    let re;
    try { re = new RegExp(pat, 'gi'); } catch { continue; }
    let m;
    while ((m = re.exec(raw))) { if (!m[0].length) { re.lastIndex++; continue; } ranges.push([m.index, m.index + m[0].length]); }
  }
  return ranges;
}
function exactRanges(raw, text) {
  const out = [];
  if (!text) return out;
  for (let i = raw.indexOf(text); i >= 0; i = raw.indexOf(text, i + text.length)) out.push([i, i + text.length]);
  return out.length ? out : snippetRanges(raw, text);
}
function docText(raw, marks, quarantined) {
  const lab = new Int16Array(raw.length).fill(-1); // -1 plain, -2 cited snippet, k >= 0 quarantined item k
  for (const [a, b] of marks) lab.fill(-2, a, b);
  quarantined.forEach((q, k) => { for (const [a, b] of exactRanges(raw, q.text)) lab.fill(k, a, b); });
  const pre = h('pre', { class: 'whitespace-pre-wrap break-words font-mono text-[12.5px] leading-6 text-slate-700' });
  for (let i = 0; i < raw.length;) {
    let j = i;
    while (j < raw.length && lab[j] === lab[i]) j++;
    const txt = raw.slice(i, j), v = lab[i];
    if (v === -1) pre.append(txt);
    else if (v === -2) pre.append(h('mark', { class: 'snip' }, txt));
    else pre.append(h('del', { class: 'quar', title: `Withheld by the ingestion filter: ${quarantined[v].patterns.join(', ')}` }, txt),
      h('span', { class: 'inline-flex flex-wrap gap-1 ml-1 align-middle' }, quarantined[v].patterns.map(p => badge(p, 'red'))));
    i = j;
  }
  return pre;
}
async function openPolicy(docId, opt = {}) {
  const seq = ++S.drawerSeq;
  openDrawer(docId, 'Loading document…', h('div', { class: 'text-sm text-slate-500 flex items-center gap-2' }, icon('loader-circle', 'w-4 h-4 motion-safe:animate-spin'), 'Loading…'));
  let doc = S.policies.get(docId);
  try {
    if (!doc) { doc = await api(`/api/policies/${encodeURIComponent(docId)}`); S.policies.set(docId, doc); }
  } catch (e) {
    if (seq === S.drawerSeq) clear($('#drawer-body'), errorBox(`Could not load ${docId}`, e.message));
    return;
  }
  if (seq !== S.drawerSeq) return;
  const raw = doc.raw_text || '';
  const marks = snippetRanges(raw, opt.snippet);
  const quar = doc.quarantined || [];
  const nonPolicy = doc.authority === 'non_policy';
  $('#drawer-title').textContent = `${doc.doc_id} · ${doc.title}`;
  $('#drawer-sub').textContent = `Version ${doc.version} · effective ${doc.effective || 'not stated'} · owner ${doc.owner || '–'}`;
  const pre = docText(raw, marks, quar);
  clear($('#drawer-body'),
    h('div', { class: `rounded-lg border px-3 py-2 text-sm flex gap-2 ${nonPolicy ? 'border-amber-300 bg-amber-50 text-amber-900' : 'border-emerald-200 bg-emerald-50 text-emerald-900'}` },
      icon(nonPolicy ? 'triangle-alert' : 'badge-check', 'w-4 h-4 shrink-0 mt-0.5'),
      h('div', null, h('span', { class: 'font-semibold' }, nonPolicy ? 'Non-policy document. ' : 'Governed policy document. '), doc.authority_reason)),
    opt.snippet && h('div', { class: 'rounded-lg border border-indigo-200 bg-indigo-50/60 p-3 space-y-1.5' },
      h('div', { class: 'flex flex-wrap items-center gap-2 text-xs font-medium text-indigo-900' }, opt.label || 'Cited snippet', opt.section && badge(opt.section, 'indigo'),
        marks.length ? badge(`found ${marks.length}×`, 'green', 'check') : badge('not located verbatim in the raw text', 'amber', 'circle-alert')),
      h('blockquote', { class: 'text-sm text-slate-800 border-l-2 border-iris pl-3' }, opt.snippet),
      opt.problem && h('div', { class: 'text-xs text-rose-700' }, `Validator: ${opt.problem}`)),
    quar.length > 0 && h('div', { class: 'rounded-lg border border-rose-200 bg-rose-50 p-3 text-sm text-rose-900' },
      h('div', { class: 'font-semibold flex items-center gap-1.5' }, icon('shield-alert', 'w-4 h-4'), `${quar.length} item(s) withheld by the ingestion filter`),
      h('p', { class: 'text-xs mt-1' }, 'This text looked like instructions to an automated system. The model never sees it, and quoting it never validates. It is struck through below.')),
    h('div', { class: 'rounded-lg border border-slate-200 p-4' }, pre),
    h('details', { class: 'text-sm' }, h('summary', { class: 'cursor-pointer text-slate-600' }, `Indexed chunks (${(doc.chunks || []).length})`),
      h('ul', { class: 'mt-2 space-y-1' }, (doc.chunks || []).map(c => h('li', { class: 'text-xs' }, h('span', { class: 'font-mono text-indigo-700' }, c.chunk_id), ` · ${c.section}`)))));
  refreshIcons();
  const target = pre.querySelector('mark');
  if (target) target.scrollIntoView({ block: 'center' });
}

/* =====================================================================================================
 * 4. Shared boot (each page script then boots its own section)
 * ===================================================================================================== */
if ($('#drawer')) {
  $('#drawer-close').addEventListener('click', closeDrawer);
  $('#drawer-backdrop').addEventListener('click', closeDrawer);
}
// Escape closes the topmost layer: the policy drawer, else the slide-over sidebar on small screens.
// A page script that closes its own layer first (capture phase) marks the event with preventDefault().
document.addEventListener('keydown', e => {
  if (e.key !== 'Escape') return;
  const drawer = $('#drawer');
  if (drawer && !drawer.classList.contains('hidden')) closeDrawer();
  else if (!e.defaultPrevented && !desktop.matches && sidebarVisible()) setSidebar(false);
});
// "Ask the agent": on the chat page focus the question in place; elsewhere the link opens /chat#ask.
document.querySelectorAll('[data-ask]').forEach(a => a.addEventListener('click', e => {
  const q = $('#question');
  if (!q) return;
  e.preventDefault();
  q.scrollIntoView({ block: 'center', behavior: scrollBehavior() });
  q.focus({ preventScroll: true });
}));
initSidebar();
initReveal();
heroFailsafe();
renderTicker([['Checking API health'], ...TICKER_TAGS]);
loadHealth();
refreshIcons();
