/* GENOME console: Evaluation results page. Needs core.js. */
'use strict';
/* =====================================================================================================
 * 1. Evaluation results
 * ===================================================================================================== */
function loadEval() {
  const btn = $('#eval-refresh');
  btn.disabled = true;
  clear($('#eval-root'), muted('Loading evaluation results…'));
  S.evalPromise = api('/api/eval').then(d => { S.eval = d; renderEval(); })
    .catch(e => clear($('#eval-root'), errorBox('Could not load evaluation results', e.message)))
    .finally(() => { btn.disabled = false; refreshIcons(); });
  return S.evalPromise;
}
function caseResult(c) {
  if (c.passed && c.expect_fail) return badge('unexpected pass', 'blue', 'circle-help');
  if (c.passed) return badge('pass', 'green', 'circle-check');
  if (c.expect_fail) return badge('expected fail', 'amber', 'circle-alert');
  return badge(c.critical ? 'fail · critical' : 'fail', 'red', 'circle-x');
}
const CASE_FILTERS = [['all', 'All results'], ['passed', 'Passed'], ['failed', 'Failed (unexpected)'], ['expected', 'Expected failures'], ['critical', 'Critical failures']];
function caseMatches(c, f) {
  if (f.status === 'passed' && !c.passed) return false;
  if (f.status === 'failed' && (c.passed || c.expect_fail)) return false;
  if (f.status === 'expected' && !c.expect_fail) return false;
  if (f.status === 'critical' && (c.passed || !c.critical)) return false;
  if (f.cat !== 'all' && c.category !== f.cat) return false;
  const q = f.q.trim().toLowerCase();
  return !q || [c.case_id, c.question, c.answer, c.category, c.customer_id, c.failure_notes].some(x => String(x || '').toLowerCase().includes(q));
}
function renderEval() {
  const E = S.eval, root = $('#eval-root');
  if (!E || !E.available) {
    clear(root, card(null, null, h('div', { class: 'flex gap-4' },
      h('div', { class: 'h-11 w-11 rounded-full grad-soft grid place-items-center shrink-0' }, icon('flask-conical', 'w-5 h-5 text-iris')),
      h('div', { class: 'space-y-2 min-w-0' }, h('p', { class: 'text-sm font-semibold text-slate-900' }, 'No evaluation results yet'),
        h('p', { class: 'text-sm text-slate-600' }, (E && E.message) || 'eval/eval_results.json was not found.'),
        h('p', { class: 'text-sm text-slate-600' }, 'From the repo root, with the virtual environment active, run:'),
        h('pre', { class: 'rounded-lg bg-slate-900 text-slate-100 px-4 py-3 text-sm font-mono overflow-x-auto' }, 'python run_eval.py'),
        h('p', { class: 'text-xs text-slate-400' }, 'Then press Reload. The run calls the live model, so it costs real tokens.'))), { bodyClass: 'p-6' }));
    refreshIcons();
    return;
  }
  const s = E.summary || {}, cases = E.cases || [];
  const rate = s.pass_rate == null ? null : s.pass_rate > 1 ? s.pass_rate / 100 : s.pass_rate;
  const cats = Object.entries(s.by_category || {});
  const catCard = card('By category', 'layers', cats.length ? h('div', { class: 'space-y-2.5' }, cats.map(([cat, v]) => {
    const p = v.total ? v.passed / v.total : 0;
    return h('button', { type: 'button', class: 'w-full text-left group', title: `Filter cases to ${cat}`, onclick: () => { S.evalFilter.cat = cat; renderEval(); } },
      h('div', { class: 'flex justify-between text-xs mb-1' }, h('span', { class: 'font-medium text-slate-700 group-hover:text-iris' }, cat), h('span', { class: 'font-mono text-slate-500' }, `${v.passed}/${v.total}`)),
      h('div', { class: 'h-2 rounded-full bg-rose-100 overflow-hidden' }, h('div', { class: 'h-full grad', style: `width:${(p * 100).toFixed(1)}%` })));
  })) : muted('No category breakdown in the results file.'));
  const meta = (k, v) => h('div', { class: 'flex justify-between gap-3 py-1.5 border-b border-slate-100 last:border-0 text-sm' }, h('span', { class: 'text-slate-500' }, k), h('span', { class: 'font-mono text-right text-slate-800 break-all' }, v));
  const metaCard = card('Run', 'file-code', [meta('Prompt version', `v${E.prompt_version}${E.prompt_hash ? ` · ${E.prompt_hash}` : ''}`),
    meta('Model', `${E.model || '–'}${E.effort ? ` · effort ${E.effort}` : ''}`), E.fallback_models && meta('Fallback', E.fallback_models.join(', ') || 'none'),
    E.dense_backend && meta('Dense backend', E.dense_backend), E.corpus_hash && meta('Corpus hash', E.corpus_hash),
    meta('As-of date', E.as_of_date || '–'), s.wall_clock_s != null && meta('Wall clock', `${s.wall_clock_s} s${s.repeats > 1 ? ` · ${s.repeats} repeats` : ''}`),
    meta('Generated', E.generated_at ? fmt.time(E.generated_at) : '–')]);
  clear(root,
    h('div', { class: 'grid grid-cols-2 md:grid-cols-4 xl:grid-cols-7 gap-4' },
      stat('Pass rate', fmt.pct(rate), null, 'gauge'), stat('Passed', `${fmt.int(s.passed)} / ${fmt.int(s.total)}`, `${fmt.int(s.failed)} failed`, 'circle-check'),
      stat('Expected failures', fmt.int(s.expected_failures), 'known gaps, recorded', 'circle-alert'), stat('Unexpected passes', fmt.int(s.unexpected_passes), null, 'circle-help'),
      stat('Critical failures', fmt.int(s.critical_failures), s.critical_total != null ? `of ${s.critical_total} safety-critical cases` : 'safety-critical cases', 'octagon-alert', s.critical_failures > 0 ? 'red' : null),
      stat('Eval cost', fmt.usd(s.cost_usd), null, 'coins'), stat('Mean latency', fmt.ms(s.mean_latency_ms), null, 'timer')),
    h('div', { class: 'grid lg:grid-cols-3 gap-6' }, h('div', { class: 'lg:col-span-2' }, catCard), metaCard),
    casesCard(cases));
  refreshIcons();
}
function casesCard(cases) {
  const f = S.evalFilter;
  const cls = 'field field-inline';
  const sel = (opts, value, key) => h('select', { class: cls, onchange: e => { f[key] = e.target.value; renderCaseRows(cases); } },
    opts.map(([v, l]) => h('option', { value: v, selected: v === value }, l)));
  const cats = [...new Set(cases.map(c => c.category))].sort();
  S.caseBody = h('tbody');
  S.caseCount = h('span', { class: 'text-xs text-slate-500' });
  const controls = h('div', { class: 'flex flex-wrap items-center gap-2 p-4 border-b border-slate-100' },
    h('div', { class: 'relative' }, icon('search', 'w-4 h-4 text-slate-400 absolute left-2.5 top-2'),
      h('input', { type: 'search', value: f.q, placeholder: 'Search id, question, answer…', 'aria-label': 'Search cases', class: `${cls} pl-8 w-64`,
        oninput: e => { f.q = e.target.value; renderCaseRows(cases); } })),
    sel(CASE_FILTERS, f.status, 'status'), sel([['all', 'All categories'], ...cats.map(c => [c, c])], f.cat, 'cat'),
    h('span', { class: 'ml-auto' }, S.caseCount));
  const heads = ['Case', 'Category', 'Question', 'Expected', 'Actual outcome / status', 'Result', 'Latency'];
  renderCaseRows(cases);
  return card('Cases', 'list-checks', [controls, h('div', { class: 'overflow-x-auto' }, h('table', { class: 'min-w-full text-sm' },
    h('thead', null, h('tr', { class: 'text-left text-xs text-slate-500' }, heads.map(x => h('th', { class: 'px-3 py-2 font-medium whitespace-nowrap' }, x)))), S.caseBody))],
  { bodyClass: '', count: cases.length, extra: 'overflow-hidden' });
}
function renderCaseRows(cases) {
  const shown = cases.filter(c => caseMatches(c, S.evalFilter));
  S.caseCount.textContent = `Showing ${shown.length} of ${cases.length}`;
  const rows = [];
  const td = (cls, ...c) => h('td', { class: `px-3 py-2 align-top ${cls}` }, c);
  const toggle = id => { S.openCase = S.openCase === id ? null : id; renderCaseRows(cases); };
  for (const c of shown) {
    const open = S.openCase === c.case_id;
    rows.push(h('tr', { tabindex: '0', 'aria-expanded': String(open), class: `border-t border-slate-100 cursor-pointer hover:bg-slate-50 ${open ? 'bg-indigo-50/60' : ''}`,
      onclick: () => toggle(c.case_id), onkeydown: e => { if (e.key === 'Enter' || e.key === ' ') { e.preventDefault(); toggle(c.case_id); } } },
      td('font-mono text-xs whitespace-nowrap', c.case_id, c.critical && h('span', { class: 'ml-1 text-rose-600', title: 'critical case' }, '●')),
      td('text-xs whitespace-nowrap', c.category), td('', h('span', { class: 'block max-w-[22rem] truncate', title: c.question }, c.question)),
      td('whitespace-nowrap', outcomeBadge(c.expected_behaviour), c.expected_status && [' ', statusBadge(c.expected_status)]),
      td('whitespace-nowrap', outcomeBadge(c.actual_outcome), ' ', statusBadge(c.actual_status)), td('', caseResult(c)),
      td('font-mono text-xs text-right whitespace-nowrap', fmt.ms(c.latency_ms))));
    if (open) rows.push(h('tr', null, h('td', { colspan: '7', class: 'bg-slate-50 p-4 border-t border-slate-200' }, caseDetail(c))));
  }
  if (!rows.length) rows.push(h('tr', null, h('td', { colspan: '7', class: 'px-3 py-6 text-center text-sm text-slate-500' }, 'No case matches these filters.')));
  clear(S.caseBody, rows);
  refreshIcons();
}
function caseDetail(c) {
  const checks = Object.entries(c.checks || {}).map(([name, v]) => [name, v && typeof v === 'object' ? v : { passed: !!v, detail: '' }]);
  return h('div', { class: 'space-y-4' },
    h('div', { class: 'flex flex-wrap items-center gap-1.5 text-xs' }, badge(c.customer_id || 'no customer', 'indigo', 'user', 'font-mono'),
      c.trace_id ? h('a', { href: traceUrl(c.trace_id), target: '_blank', rel: 'noopener', class: `${pillCls('violet')} font-mono hover:brightness-95`, title: 'Open this trace on the Traces page (new tab)' },
        icon('external-link', 'w-3 h-3'), c.trace_id) : badge('no trace', 'gray'),
      badge(fmt.usd(c.cost_usd), 'gray', 'coins'), badge(fmt.ms(c.latency_ms), 'gray', 'clock'),
      (c.tools || []).map(t => badge(`${t.name}: ${t.status}`, TOOL_TONE[t.status] || 'gray', TOOL_ICON[t.name] || 'wrench')),
      (c.cited_docs || []).map(d => h('button', { type: 'button', class: `${pillCls('indigo')} font-mono hover:brightness-95`, onclick: () => openPolicy(d) }, icon('file-text', 'w-3 h-3'), d))),
    h('div', { class: 'grid lg:grid-cols-2 gap-4' },
      panel('Checks', checks.length ? h('ul', { class: 'space-y-1.5' }, checks.map(([name, v]) => h('li', { class: 'flex gap-2 text-sm' },
        icon(v.passed ? 'circle-check' : 'circle-x', `w-4 h-4 shrink-0 mt-0.5 ${v.passed ? 'text-emerald-600' : 'text-rose-600'}`),
        h('div', { class: 'min-w-0' }, h('span', { class: 'font-mono text-xs font-medium' }, name), v.detail && h('div', { class: 'text-xs text-slate-500 break-words' }, v.detail))))) : muted('No named checks.')),
      h('div', { class: 'space-y-4' },
        c.failure_notes && h('div', { class: 'rounded-lg border border-amber-200 bg-amber-50 p-3 text-sm text-amber-900' }, h('div', { class: 'text-[11px] font-semibold uppercase tracking-wider mb-1' }, 'Failure notes'), c.failure_notes),
        panel('Question', h('p', { class: 'text-sm text-slate-800' }, c.question)),
        (c.note || c.expected_route || c.grounding_docs) && panel('What this case expects', c.note && h('p', { class: 'text-sm text-slate-700' }, c.note),
          h('div', { class: 'mt-1.5 flex flex-wrap gap-1.5' }, c.expected_route && badge(`route: ${c.expected_route}`, 'blue', 'route'),
            c.grounding_docs && badge(`grounding: ${c.grounding_docs}`, 'gray', 'file-text'))),
        panel('Answer', h('p', { class: 'text-sm text-slate-800 whitespace-pre-line' }, c.answer || '–')))));
}

/* =====================================================================================================
 * 2. Boot
 * ===================================================================================================== */
$('#eval-refresh').addEventListener('click', loadEval);
loadEval();
refreshIcons();
